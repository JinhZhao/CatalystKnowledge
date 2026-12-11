"""FU003 单篇文献轻量规范化 —— P01 实体 / P02 事实与认知 / P03 关系 / P04 档案与 HTML

离线运行，0 次 LLM 调用；所有产物写入独立目录（默认 output_s027/normalized_fu003/，
可由环境变量 P5_NORM_OUT_DIR 重定向到本篇工作区），
历史目录（P03.1 stage、p03_fu003_fulltext、p032_fu003_quality、p033_fu003_final、
entities、output_s026、P4、S01）一律只读。

合并口径不另起炉灶：直接复用 pilot_entity_fusion 的身份维度表（ENTITY_CLASS /
ENTITY_LAYERS / specificity / detect_state / surf_key / never_auto_merge），
本模块只在其"身份维度全一致才合并"之上追加"禁止合并轴"与"别名规范化层"。
"""
from __future__ import annotations

import argparse
import collections
import copy
import csv
import hashlib
import json
import os
import pathlib
import re
import sys
import time
from datetime import datetime, timezone

TOOLS = pathlib.Path(__file__).resolve().parent
PILOT = TOOLS.parents[0]


def _env_path(name: str, default: pathlib.Path) -> pathlib.Path:
    raw = os.environ.get(name)
    return pathlib.Path(raw) if raw else default


DOC = os.environ.get("P5_NORM_DOC") or "FU003"
SI_DOC = os.environ.get("P5_NORM_SI_DOC", "FU003-SI1")
PREFIX = os.environ.get("P5_NORM_PREFIX") or "FU003"
# 单篇通用批次里不要求把 FU003 专用的变异对照、固定分母、历史台账对账全部搬过来：
# AUDIT=off 只关这三类批内判据，数据守恒 / 误并 / 端点解析等与文献无关的闸门照跑。
AUDIT = (os.environ.get("P5_NORM_AUDIT") or "on").strip().lower() != "off"

S027 = _env_path("P5_NORM_ROOT", PILOT / "output_s027")
STAGE_DIR = _env_path("P5_NORM_STAGE_DIR", S027 / "_work" / "p03_fu003_stage")   # P03.1 严格层六件
FULLTEXT = _env_path("P5_NORM_FULLTEXT_DIR", S027 / "p03_fu003_fulltext")        # P03.1 全文档案
FINAL_P033 = _env_path("P5_NORM_P033_DIR", S027 / "p033_fu003_final")            # P03.3 合并出口
QUALITY = _env_path("P5_NORM_P032_DIR", S027 / "p032_fu003_quality")             # P03.2 评价六表
LEGACY_ENT = _env_path("P5_NORM_LEGACY_ENT_DIR", S027 / "entities")              # T03 实体面
LEGACY_FK = _env_path("P5_NORM_LEGACY_FK_DIR", S027 / "final_knowledge")          # T03 严格层本体
SEVEN = _env_path("P5_NORM_SEVEN_DIR", S027 / "epistemic_seven")                 # 七类认知
IR_DIR = _env_path("P5_NORM_IR_DIR", PILOT / "output" / "document_ir")
OUT = _env_path("P5_NORM_OUT_DIR", S027 / "normalized_fu003")
# P03.2 未接入通用入口、T03 历史实体面只覆盖 FU003：缺件时相应交叉对照记为不适用，不补造
OPTIONAL_INPUTS = {"p032_cognition_audit", "p032_relation_audit",
                   "p033_final_relations", "legacy_unified_entities", "ir_si"}
# 文档无关的字面量都从这里取，避免报告把 FU003 的数字写成别的文献的结论
DOC_PAIR = [(d, f"{d}_document_ir.json") for d in ([DOC] + ([SI_DOC] if SI_DOC else []))]
HTML_NAME = f"{PREFIX}_final_review_v2.html"
SRC_TAG = "REAL_" + DOC


def rel_p(p: pathlib.Path) -> str:
    return p.relative_to(PILOT).as_posix() if str(p).startswith(str(PILOT)) else p.as_posix()


OUT_REL = rel_p(OUT) + "/"


def prev_hash_clause(ut: list) -> str:
    """首轮在空 OUT 里跑时 same_as_previous_run 全是 None：说成「0 项一致」会被读成输入被改过。"""
    if not ut or all(x.get("same_as_previous_run") is None for x in ut):
        return "本次为该输出目录的首轮运行，盘上无上一轮哈希可比（不据此声称逐字节一致）"
    n_same = sum(1 for x in ut if x.get("same_as_previous_run"))
    n_diff = sum(1 for x in ut if x.get("same_as_previous_run") is False)
    return (f"{n_same} 项与上一轮逐字节一致"
            + (f"、{n_diff} 项不一致（见 entity_registry.json.inputs_untouched）" if n_diff else "、无一改变"))


sys.path.insert(0, str(TOOLS))
import pilot_entity_fusion as EF  # noqa: E402  复用身份维度契约，不改其源码

# ------------------------------------------------------------------ 输入冻结面

INPUTS = [
    ("stage_records", STAGE_DIR / "records.jsonl"),
    ("stage_relations", STAGE_DIR / "relations.jsonl"),
    ("stage_candidate_relations", STAGE_DIR / "candidate_relations.jsonl"),
    ("stage_unresolved", STAGE_DIR / "unresolved.jsonl"),
    ("stage_evidence", STAGE_DIR / "evidence.jsonl"),
    ("stage_judgements", STAGE_DIR / "judgements.jsonl"),
    ("p031_complete_knowledge", FULLTEXT / f"{PREFIX}_complete_knowledge.json"),
    ("p033_final_knowledge", FINAL_P033 / "final_knowledge.json"),
    ("p033_final_relations", FINAL_P033 / "final_relations.csv"),
    ("legacy_unified_entities", LEGACY_ENT / "unified_entities.jsonl"),
    ("epistemic_seven_items", SEVEN / "epistemic_seven_items.jsonl"),
    ("p032_cognition_audit", QUALITY / "cognition_audit.csv"),
    ("p032_relation_audit", QUALITY / "relation_audit.csv"),
] + [(("ir_si" if d == SI_DOC else "ir_fu003"), IR_DIR / fn) for d, fn in DOC_PAIR]

RULES = {
    "R-S1": "同一 document_id + 同一样品名 + 同一状态 → 同一规范化样品（继承 never_auto_merge 全轴一致才合并）",
    "R-S2": "作者原文显式等记（also denoted as）→ 显式别名合并，必须带原文证据",
    "R-S3": "组分层的化学命名别名（ceria ≡ CeO2）→ 组分规范化，不涉及样品身份合并",
    "R-S4": "样品状态不同（fresh/used/spent/passivated/pre-reduced/calcined）→ 禁止合并，只记 base_identity",
    "R-S5": "Pd 负载量不同（0.05/0.1/0.2/0.5/1.0 wt%）→ 禁止合并",
    "R-S6": "制备路线不同（-IMP 浸渍 vs 共沉淀基样）→ 禁止合并",
    "R-S7": "主文与 SI 同名样品 → 不自动合并，建候选映射并进入专家裁定表",
    "R-S8": "标签集合（一条标签里列出多个样品）→ 不是单一样品身份，只做提及展开并转待确认",
    "R-S9": "通用称谓（catalysts / spent catalyst / Ni-xPd/CeO2 / reference samples）→ 身份未定，保留并转待确认",
    "R-M1": "表征方法别名规范化（Raman/Raman spectra/Raman spectroscopy → 同一方法实体）→ 允许合并，逐条保留来源记录",
    "R-M2": "仪器型号 / 图注短语 / 方法句 → 不作为可合并的方法身份，独立保留并标注 method_ref",
    "R-P1": "制备路线别名规范化 → 允许合并；工艺长句独立保留并标注 route_ref",
    "R-T1": "性能测试身份 = 反应条件签名；签名一致仅建候选组，不自动合并（样品/条件不同不得归并）",
}

# ------------------------------------------------------------------ 小工具


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def load_jsonl(p: pathlib.Path) -> list[dict]:
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def dump(p: pathlib.Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def dump_jsonl(p: pathlib.Path, rows: list[dict]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def dump_csv(p: pathlib.Path, rows: list[dict], cols: list[str]) -> None:
    import csv
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: cell(r.get(c)) for c in cols})


def cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        return ";".join(str(x) for x in v)
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def evidence_id(row_uid: str, element_id: str, locator: str | None) -> str:
    key = f"{row_uid}|{element_id}|{locator or ''}"
    return "EV-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


# ------------------------------------------------------------------ 样品名解析

STATE_TOKENS = [
    ("passivated", "PASSIVATED"),
    ("pre-reduced", "PRE_REDUCED"),
    ("in situ pre-reduced", "PRE_REDUCED"),
    ("reduced", "REDUCED"),
    ("calcined", "CALCINED"),
    ("used", "USED"),
    ("spent", "SPENT"),
    ("fresh", "FRESH"),
]
SUPPORT_RE = re.compile(r"(ceo2|ceria|tio2|al2o3|sio2)", re.I)
METAL_RE = re.compile(r"\b(Ni|Cu|Co|Pd|M)\b|(?<=[\-/])(ni|cu|co|pd)(?=[-\d/])", re.I)
LOADING_RE = re.compile(r"ni[\s\-]*(\d+(?:\.\d+)?)\s*\-?\s*pd", re.I)
PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:wt\s*%|wt\s*percent|wt%)", re.I)
SET_SEP_RE = re.compile(r"\s*[,;]\s*|\s+vs\.?\s+|\s+and\s+")
TEMPLATE_RE = re.compile(r"\(\s*M\s*=|\bx\b|-xpd", re.I)
GENERIC_RE = re.compile(
    r"^(?:the\s+)?(?:catalysts?|samples?|both\s+catalysts?|reference\s+samples?.*|"
    r"ni[\s\-]*pd\s+on\s+various\s+supports|ni[\s\-]*xpd/ceo2|.*\bx\s*=\s*\d+\b)$", re.I)
SUPPORT_ONLY = {"ceo2", "ceria", "tio2", "al2o3", "sio2"}


def flat(text) -> str:
    return EF.norm_ws(str(text or "")).replace("\n", " ")


def mdc(value) -> str:
    """表格单元：动态值（如含 "|" 的 row_uid）不能拆坏 Markdown 行。"""
    return flat(value).replace("|", "\\|")


def parse_sample_name(text: str) -> dict:
    """把样品标签拆成身份维度：支持相 / 金属集合 / Pd 负载量 / 状态 / 路线后缀。
    解析不出的维度写 None，不猜。"""
    t = flat(text)
    low = t.lower()
    supports = sorted({m.group(1).lower() for m in SUPPORT_RE.finditer(t)})
    metals = sorted({m.group(1).title() for m in
                     re.finditer(r"(?<![A-Za-z])(Ni|Cu|Co|Pd)(?![a-z])", t)})
    loading = None
    m = LOADING_RE.search(t)
    if m:
        loading = float(m.group(1))
    state = None
    for tok, canon in STATE_TOKENS:
        if re.search(rf"(?<![a-z]){tok}(?![a-z])", low):
            state = canon
            break
    route = None
    if "-imp" in low or low.endswith("imp"):
        route = "IMPREGNATION"
    base = SET_SEP_RE.split(t)[0]
    return {
        "raw_label": t,
        "surf_key": EF.surf_key(t),
        "supports": supports,
        "metals": metals,
        "pd_loading_wt": loading,
        "sample_state": state,
        "route": route,
        "base_key": EF.surf_key(base) if base else None,
        "is_template": bool(TEMPLATE_RE.search(t)),
        "is_generic": bool(GENERIC_RE.match(low.strip())),
        "atoms": [x.strip() for x in SET_SEP_RE.split(t) if x.strip()],
    }


def label_scope(text: str) -> str:
    """标签的指代范围：单样品 / 多样品集合 / 家族模板 / 通用称谓 / 非样品。"""
    low = flat(text).lower()
    p = parse_sample_name(text)
    if not text:
        return "EMPTY"
    if low.startswith("physical mixture") or "physically mixed" in low:
        return "CONTROL_MIXTURE"
    if p["is_template"]:
        return "FAMILY_TEMPLATE"
    if p["is_generic"]:
        return "GENERIC"
    atoms = [a for a in p["atoms"] if a]
    if len(atoms) > 1 and all(SUPPORT_RE.search(a) or a.lower() in SUPPORT_ONLY for a in atoms):
        return "LABEL_SET"
    return "SINGLE_SAMPLE"


def material_system(parsed: dict) -> str:
    sup = parsed["supports"]
    if not sup:
        return "UNSTATED"
    main = "CeO2" if any(s in ("ceo2", "ceria") for s in sup) else max(sup, key=sup.count).upper()
    metals = [m for m in parsed["metals"] if m != "M"]
    if not metals:
        return f"bare {main}"
    return "-".join(metals) + f"/{main}"


# ------------------------------------------------------------------ 方法/路线别名

TECH_CANON = [
    ("XRD", r"\bxrd\b|x-?ray diffraction|diffractometer"),
    ("XPS", r"\bxps\b|x-?ray photoelectron"),
    ("TEM", r"\btem\b|transmission electron|hr-tem|jeol"),
    ("EDS", r"\beds\b|\bedx\b|energy.dispersive"),
    ("ICP-OES", r"\bicp[\s\-]*(?:oes|ms|aes)?\b|inductively coupled plasma"),
    ("Raman", r"\braman\b"),
    ("H2-TPR", r"h2[\s\-]*tpr|temperature.programmed reduction"),
    ("H2-TPD", r"h2[\s\-]*tpd|temperature.programmed desorption"),
    ("H-D exchange", r"h[\s\-–—]d exchange|hd exchange"),
    ("BET", r"\bbet\b|surface area"),
]
INSTRUMENT_RE = re.compile(r"micromeritics|jeol|perkinelmer|thermo fisher|pan analytical|mks|equipped with", re.I)
CAPTION_WORDS = re.compile(r"spectra|patterns|mapping|comparison|study|analysis|survey|"
                           r"\bvs\.?\b|\bcycle tests?\b", re.I)
SPECTRAL_REGION = re.compile(r"\b(?:[A-Z][a-z]?\s*(?:1s|2p|3d|4d|4f|2p3/2))\b|\(figure|\(fig", re.I)
SENTENCE_RE = re.compile(r"\b(was|were|is|are)\b.{0,40}\b(conducted|examined|performed|measured|recorded|collected|carried)|\busing a\b|\bfollowed by\b", re.I)


# 方法名的合法写法白名单（只有这些才允许并入"表征方法"规范化实体）
METHOD_NAME_KEYS = {
    "xrd", "powderxrd", "xraydiffraction", "xrdpatterns", "additionalxrd",
    "xps", "xpsanalysis", "xrayphotoelectronspectroscopyxps",
    "tem", "hrtem", "temspectrumimages",
    "eds", "edx", "edsanalysis",
    "icpoes", "inductivelycoupledplasmaopticalemissionspectrometry", "icp",
    "raman", "ramanspectra", "ramanspectroscopy",
    "h2tpr", "h2tpd", "hdxchange", "hdexchangexperiments", "bet",
}
FIGURE_SPECIFIC = re.compile(r"\(figure|\(fig|\bof\b|\band\b|\bvs\.?\b|\bon\b|spectra of|patterns of", re.I)


def classify_measurement(surface: str) -> str:
    t = flat(surface)
    if not t:
        return "UNKNOWN"
    if INSTRUMENT_RE.search(t):
        return "INSTRUMENT_MODEL"
    if EF.surf_key(t) in METHOD_NAME_KEYS:
        return "TECHNIQUE"
    if SENTENCE_RE.search(t) and len(t) > 60:
        return "METHOD_SENTENCE"
    if FIGURE_SPECIFIC.search(t.lower()) or CAPTION_WORDS.search(t) or SPECTRAL_REGION.search(t):
        return "FIGURE_CAPTION_LABEL"
    return "TECHNIQUE" if tech_of(t) else "METHOD_LABEL_UNRECOGNIZED"


def tech_of(surface: str) -> str | None:
    for name, pat in TECH_CANON:
        if re.search(pat, flat(surface), re.I):
            return name
    return None


ROUTE_CANON = [
    ("co-precipitation", r"co[\s\-]?precipit"),
    ("hydrothermal", r"hydrothermal"),
    ("impregnation", r"impregnat|\bimp\b"),
    ("calcination", r"calcine"),
    ("H2-reduction", r"reduc"),
    ("passivation", r"passivat"),
    ("physical-mixing", r"physical mixture|physically mixed"),
    ("reactivation", r"reactivat"),
    ("drying", r"\bdry|\bdrying"),
    (" Pd-loading", r"nh4\)2pdcl4|pd loading"),
]


def routes_of(surface: str) -> list[str]:
    t = flat(surface).lower()
    return [name.strip() for name, pat in ROUTE_CANON if re.search(pat, t)]


# ------------------------------------------------------------------ 输入装载

class Inputs:
    def __init__(self):
        self.records = load_jsonl(STAGE_DIR / "records.jsonl")
        self.relations = load_jsonl(STAGE_DIR / "relations.jsonl")
        self.candidates = load_jsonl(STAGE_DIR / "candidate_relations.jsonl")
        self.unresolved = load_jsonl(STAGE_DIR / "unresolved.jsonl")
        self.evidence = load_jsonl(STAGE_DIR / "evidence.jsonl")
        self.judgements = load_jsonl(STAGE_DIR / "judgements.jsonl")
        self.knowledge = json.loads(
            (FULLTEXT / f"{PREFIX}_complete_knowledge.json").read_text(encoding="utf-8"))
        self.items = [x for m in self.knowledge.get("modules") or []
                      for f in (m.get("fields") or []) for x in (f.get("p03_items") or [])]
        legacy = LEGACY_ENT / "unified_entities.jsonl"
        self.legacy_entities = ([e for e in load_jsonl(legacy) if e.get("document_id") == DOC]
                                if legacy.exists() else [])
        lk = LEGACY_FK / "records.jsonl"
        self.legacy_records = ([r for r in load_jsonl(lk) if r.get("document_id") == DOC]
                               if lk.exists() else [])
        self.legacy_desc = (
            f"历史面源自 {rel_p(lk)}（{len(self.legacy_records)} 条 {DOC} 记录）"
            if lk.exists() else
            f"本批无历史 T03 严格层（{rel_p(lk)} 缺件），此列只记录映射结果")
        self.seven_items = load_jsonl(SEVEN / "epistemic_seven_items.jsonl")
        self.cognition_audit: dict[str, dict] = {}
        audit = QUALITY / "cognition_audit.csv"
        if audit.exists():
            with audit.open(encoding="utf-8-sig", newline="") as fh:
                self.cognition_audit = {r["item_id"]: r for r in csv.DictReader(fh)}
        p033 = FINAL_P033 / "final_knowledge.json"
        self.sample_register = (json.loads(p033.read_text(encoding="utf-8")).get("sample_identity_register")
                                if p033.exists() else [])
        self.absent_optional = [n for n, p in INPUTS
                                if n in OPTIONAL_INPUTS and not p.exists()]
        self.ir: dict[str, dict[str, dict]] = {}
        for doc, fn in DOC_PAIR:
            path = IR_DIR / fn
            if path.exists():
                ir = json.loads(path.read_text(encoding="utf-8"))
                self.ir[doc] = {e["element_id"]: e for e in (ir.get("elements") or [])}
        self.ev_by_row: dict[str, list[dict]] = collections.defaultdict(list)
        for e in self.evidence:
            self.ev_by_row[e["row_uid"]].append(e)

    def element_text(self, doc: str, element_id: str) -> str:
        el = (self.ir.get(doc) or {}).get(element_id) or {}
        return flat(el.get("text"))

    def anchors_of(self, row_uids: list[str]) -> tuple[list[str], list[str]]:
        eids, elements = [], []
        for uid in row_uids:
            for e in self.ev_by_row.get(uid, []):
                eids.append(evidence_id(uid, e["element_id"], e.get("locator")))
                if e["element_id"] not in elements:
                    elements.append(e["element_id"])
        return eids, elements


# ------------------------------------------------------------------ P01 闸门谓词
# 进程启动时刻：用于「本阶段是否写过输入文件」的 mtime 证据。
RUN_STARTED_AT = time.time()

# 生产路径与「旧形状落红」自测路径共用同一实现，避免自测检验的是另一份逻辑。

def gate_record_not_conserved(ent_rows: set, skipped_uids: set, fact_uids: set,
                              all_uids: list) -> str | None:
    loss = [u for u in all_uids if u not in ent_rows and u not in skipped_uids and u not in fact_uids]
    double = sorted(ent_rows & skipped_uids)
    if len(ent_rows) + len(skipped_uids) + len(fact_uids) != len(all_uids) or loss or double:
        return (f"实体成员 {len(ent_rows)} + 未分类 {len(skipped_uids)} + 事实层 {len(fact_uids)} "
                f"!= {len(all_uids)}；loss={loss[:3]} double={double[:3]}")
    return None


def _slots_with_distinct_values(canonical: list, raw_by_id: dict, keyfn,
                                none_label: str | None = None) -> list:
    bad = []
    for s in canonical:
        if s["canonical_layer"] != "SAMPLE":
            continue
        vals = set()
        for m in s["member_raw_entity_ids"]:
            v = keyfn(raw_by_id[m])
            if v in (None, "UNSTATED"):
                if none_label is None:
                    continue
                v = none_label
            vals.add(v)
        if len(vals) > 1:
            bad.append({"canonical_id": s["canonical_id"], "canonical_name": s.get("canonical_name"),
                        "distinct_values": sorted(str(v) for v in vals),
                        "member_raw_surfaces": [flat(raw_by_id[m]["surface_form"])[:60]
                                                for m in s["member_raw_entity_ids"]]})
    return bad


def gate_loading_mismerge(canonical: list, raw_by_id: dict) -> list:
    return _slots_with_distinct_values(
        canonical, raw_by_id, lambda r: parse_sample_name(r["surface_form"])["pd_loading_wt"])


def gate_state_mismerge(canonical: list, raw_by_id: dict) -> list:
    return _slots_with_distinct_values(canonical, raw_by_id, lambda r: r["sample_state"])


def gate_route_mismerge(canonical: list, raw_by_id: dict) -> list:
    # A 面路线只在样品名里以 -IMP 后缀出现；无标记本身就是一个身份面取值，
    # 否则本闸门对 22/25 条无标记写法恒绿。
    return _slots_with_distinct_values(
        canonical, raw_by_id, lambda r: parse_sample_name(r["surface_form"])["route"],
        none_label="NO_ROUTE_MARKER")


def _fake_slot(members: list) -> dict:
    return {"canonical_id": "SELFTEST", "canonical_name": "(mutated old shape)",
            "canonical_layer": "SAMPLE", "member_raw_entity_ids": list(members)}


def run_gate_selftest(canonical: list, raw_by_id: dict, ent_rows: set, skipped_uids: set,
                      fact_layer_rows: list, all_uids: list) -> list:
    """旧形状落红对照：证明四道闸门不是恒绿。只改内存副本，不写回任何产物。"""
    rows = []

    def record(gate, fn, mutated_slots, mutated_raw, note, source):
        clean = bool(fn(canonical, raw_by_id))
        red = bool(fn(mutated_slots, mutated_raw))
        rows.append({"gate": gate, "clean_shape_fires": clean, "old_shape_fires": red,
                     "mutation": note, "mutation_source": source,
                     "verdict": "PASS（旧形状落红）" if red else "FAIL（闸门恒绿）"})

    s = dict(raw_by_id)
    # 1) LOADING：把不同 Pd 负载量的真实写法并进同一槽（修复前的并槽口径）
    load_ids = [e["entity_id"] for e in s.values() if e["entity_layer"] == "SAMPLE"
                and parse_sample_name(e["surface_form"])["pd_loading_wt"] is not None]
    pair = None
    for i in load_ids:
        for j in load_ids:
            if (parse_sample_name(s[i]["surface_form"])["pd_loading_wt"]
                    != parse_sample_name(s[j]["surface_form"])["pd_loading_wt"]):
                pair = (i, j)
                break
        if pair:
            break
    if pair:
        record("LOADING_MISMERGE", gate_loading_mismerge, [_fake_slot(list(pair))], s,
               f"把 `{flat(s[pair[0]]['surface_form'])[:40]}` 与 `{flat(s[pair[1]]['surface_form'])[:40]}` "
               "并进同一规范化样品槽", f"{SRC_TAG}_ENTITIES")
    else:
        rows.append({"gate": "LOADING_MISMERGE", "old_shape_fires": None,
                     "verdict": "NOT_EXERCISABLE（A 面无两种可解析负载量写法）"})

    # 2) STATE：把 fresh 与 used 并进同一槽（修复前把 4 条 spent catalyst 合成 1 条的同类缺陷）
    st = {}
    for e in s.values():
        if e["entity_layer"] == "SAMPLE" and e["sample_state"] not in (None, "UNSTATED"):
            st.setdefault(e["sample_state"], e["entity_id"])
    if len(st) >= 2:
        a, b = list(st.items())[:2]
        record("STATE_MISMERGE", gate_state_mismerge, [_fake_slot([a[1], b[1]])], s,
               f"把状态 `{a[0]}` 与 `{b[0]}` 的样品并进同一规范化样品槽", f"{SRC_TAG}_ENTITIES")
    else:
        rows.append({"gate": "STATE_MISMERGE", "old_shape_fires": None,
                     "verdict": "NOT_EXERCISABLE（A 面样品状态种类 <2）"})

    # 3) ROUTE：把带 -IMP 路线标记的样品与名中无路线标记的样品并进同一槽
    imp = [e["entity_id"] for e in s.values() if e["entity_layer"] == "SAMPLE"
           and parse_sample_name(e["surface_form"])["route"]]
    plain = [e["entity_id"] for e in s.values() if e["entity_layer"] == "SAMPLE"
             and not parse_sample_name(e["surface_form"])["route"]]
    if imp and plain:
        record("ROUTE_MISMERGE", gate_route_mismerge, [_fake_slot([imp[0], plain[0]])], s,
               f"把带 -IMP 路线标记的 `{flat(s[imp[0]]['surface_form'])[:40]}` 与名中无路线标记的 "
               f"`{flat(s[plain[0]]['surface_form'])[:40]}` 并进同一规范化样品槽",
               f"{SRC_TAG}_ENTITIES")
    else:
        rows.append({"gate": "ROUTE_MISMERGE", "old_shape_fires": None,
                     "verdict": "NOT_EXERCISABLE（A 面无同时具备带/不带路线标记的样品写法）"})

    # 4) RECORD_NOT_CONSERVED：从实体成员面删掉一条真实记录行
    if not ent_rows:
        rows.append({"gate": "RECORD_NOT_CONSERVED", "old_shape_fires": None,
                     "verdict": "NOT_EXERCISABLE（本批实体成员面无真实记录行可删）"})
        return rows
    drop = sorted(ent_rows)[0]
    record_no = gate_record_not_conserved(ent_rows - {drop}, skipped_uids,
                                          {r["row_uid"] for r in fact_layer_rows}, all_uids)
    rows.append({"gate": "RECORD_NOT_CONSERVED",
                 "clean_shape_fires": bool(gate_record_not_conserved(
                     ent_rows, skipped_uids, {r["row_uid"] for r in fact_layer_rows}, all_uids)),
                 "old_shape_fires": bool(record_no),
                 "mutation": f"从实体成员面删除 1 条记录行（{drop}）",
                 "mutation_source": f"{SRC_TAG}_ROWS",
                 "verdict": "PASS（旧形状落红）" if record_no else "FAIL（闸门恒绿）"})
    return rows


# ------------------------------------------------------------------ P01 主流程

def run_p01(c: Inputs) -> dict:
    raw_entities, gaudit = EF.build_entities(c.records)
    raw_by_id = {e["entity_id"]: e for e in raw_entities}

    # 作者显式等记表（只用原文能直接读到的语句，不猜）
    alias_stmts = []
    for doc, _fn in DOC_PAIR:
        for eid, el in (c.ir.get(doc) or {}).items():
            t = flat(el.get("text"))
            for m in re.finditer(r"([A-Za-z0-9][A-Za-z0-9\-\.]*(?:/[A-Za-z0-9\-\.]+)?)\s*,?\s*"
                                 r"(?:which\s+was\s+)?also\s+denoted\s+as\s+"
                                 r"([A-Za-z0-9][A-Za-z0-9\-\.]*(?:/[A-Za-z0-9\-\.]+)?)", t):
                alias_stmts.append({"document_id": doc, "element_id": eid, "page": el.get("page"),
                                    "left": m.group(1).strip().rstrip(".,;"),
                                    "right": m.group(2).strip().rstrip(".,;"),
                                    "quote": t[max(0, m.start() - 60):m.end() + 20]})

    explicit_alias: dict[str, str] = {}
    for s in alias_stmts:
        explicit_alias[EF.surf_key(s["right"])] = EF.surf_key(s["left"])

    canonical: list[dict] = []
    mapping: list[dict] = []
    review: list[dict] = []
    seq = collections.Counter()
    PREFIX = {"SAMPLE": "NRM-S", "COMPONENT": "NRM-C", "PROCESS": "NRM-P",
              "MEASUREMENT_EVENT": "NRM-M", "PERFORMANCE_TEST": "NRM-T"}

    def new_id(layer: str) -> str:
        seq[layer] += 1
        return f"{PREFIX[layer]}-{seq[layer]:04d}"

    def base_row(e: dict, kind: str, rule: str, **kw) -> dict:
        eids, elements = c.anchors_of(e["member_record_row_uids"])
        return {
            "raw_face": "A:P03.1严格层记录实体",
            "raw_id": e["entity_id"],
            "raw_surface": flat(e["surface_form"]),
            "entity_layer": e["entity_layer"],
            "mapping_kind": kind,
            "rule_id": rule,
            "merge_basis": kw.pop("merge_basis", None),
            "distinct_reason": kw.pop("distinct_reason", None),
            "source_documents": [e["document_id"]],
            "original_record_ids": e["member_record_ids"],
            "original_row_uids": e["member_record_row_uids"],
            "evidence_ids": eids,
            "evidence_element_ids": elements,
            "profile_ids": e["profile_ids"],
            "note": kw.pop("note", None),
            **kw,
        }

    # ---- 1) SAMPLE 层：先解析名字（作者显式等记 / 标签集合 / 通用称谓），再建规范化槽位
    sample_by_key: dict[str, str] = {}
    sample_rows: list[tuple[dict, dict, dict]] = []
    for e in raw_entities:
        if e["entity_layer"] != "SAMPLE":
            continue
        p = parse_sample_name(e["surface_form"])
        scope = label_scope(e["surface_form"])
        name, aliases, name_basis = flat(e["surface_form"]), [], None
        am = re.search(r"([A-Za-z0-9][A-Za-z0-9\-\.]*(?:/[A-Za-z0-9\-\.]+)?)\s*,?\s*"
                       r"(?:which\s+was\s+)?also\s+denoted\s+as\s+"
                       r"([A-Za-z0-9][A-Za-z0-9\-\.]*(?:/[A-Za-z0-9\-\.]+)?)",
                       flat(e["surface_form"]))
        if am:
            name = am.group(1).rstrip(".,;")
            aliases = [am.group(2).rstrip(".,;")]
            name_basis = "AUTHOR_EXPLICIT_ALIAS"
            scope = "SINGLE_SAMPLE"
            p = parse_sample_name(name)
            right = parse_sample_name(aliases[0])
            if p["pd_loading_wt"] is None and right["pd_loading_wt"] is not None:
                p["pd_loading_wt"] = right["pd_loading_wt"]
                p["pd_loading_from"] = "ALIAS_TOKEN"
        p["scope"] = scope
        # 只有真正指代单一样品的标签才成为"规范化样品身份"
        is_identity = (scope in ("SINGLE_SAMPLE", "CONTROL_MIXTURE")
                       and not e["mapping_status"].startswith("KEPT_SEPARATE_GENERIC_LABEL"))
        sample_rows.append((e, p, {"name": name, "aliases": aliases, "name_basis": name_basis,
                                   "scope": scope, "is_identity": is_identity, "parsed": p}))

    slots: dict[tuple, dict] = {}
    for e, p, nr in sample_rows:
        # 上游 never_auto_merge 判为"通用称谓各自保留"的行，本层同样不得并槽
        forced = (e["mapping_status"].startswith("KEPT_SEPARATE")
                  or nr["scope"] != "SINGLE_SAMPLE")
        key = (e["document_id"], p["surf_key"], p["sample_state"], p["route"],
               e["entity_id"] if forced else "")
        slot = slots.get(key)
        if slot is None:
            cid = new_id("SAMPLE")
            slot = {
                "canonical_id": cid, "canonical_layer": "SAMPLE",
                "canonical_name": nr["name"],
                "alias_names": list(nr["aliases"]),
                "naming_basis": nr["name_basis"] or "VERBATIM_AUTHOR_NAME",
                "document_scope": e["document_id"],
                "surf_key": p["surf_key"], "base_key": p["base_key"],
                "support": p["supports"] or None,
                "metal_set": p["metals"], "pd_loading_wt": p["pd_loading_wt"],
                "pd_loading_basis": (None if p["pd_loading_wt"] is None else
                                     ("AUTHOR_EXPLICIT_ALIAS_TOKEN"
                                      if p.get("pd_loading_from") == "ALIAS_TOKEN" else "NAME_TOKEN")),
                "sample_state": p["sample_state"], "preparation_route": p["route"],
                "identity_scope": nr["scope"], "is_sample_identity": nr["is_identity"],
                "specificity": e["specificity"], "origin_class": e["origin_class"],
                "role_class": e["role_class"],
                "material_system": material_system(p),
                "member_raw_entity_ids": [], "member_record_ids": [],
                "member_row_uids": [], "member_surface_forms": [],
                "merge_rules_applied": [], "evidence_ids": [], "evidence_element_ids": [],
                "upstream_mapping_status": e["mapping_status"],
                "upstream_merge_basis": (e["merge_basis"] or {}).get("dedup_key")
                if e.get("merge_basis") else None,
                "upstream_attribute_conflict": e["mapping_status"] == "KEPT_SEPARATE_ATTRIBUTE_CONFLICT",
                "expert_review_needed": not nr["is_identity"],
            }
            slots[key] = slot
            canonical.append(slot)
            if nr["is_identity"]:
                sample_by_key.setdefault(p["surf_key"], cid)
        slot["member_raw_entity_ids"].append(e["entity_id"])
        slot["member_record_ids"] += e["member_record_ids"]
        slot["member_row_uids"] += e["member_record_row_uids"]
        if flat(e["surface_form"]) not in slot["member_surface_forms"]:
            slot["member_surface_forms"].append(flat(e["surface_form"]))
        if nr["aliases"]:
            for a in nr["aliases"]:
                if a not in slot["alias_names"]:
                    slot["alias_names"].append(a)
        if nr["name_basis"] == "AUTHOR_EXPLICIT_ALIAS":
            slot["naming_basis"] = "AUTHOR_EXPLICIT_ALIAS"
        if p["pd_loading_wt"] is not None and slot["pd_loading_wt"] is None:
            slot["pd_loading_wt"] = p["pd_loading_wt"]
            slot["pd_loading_basis"] = ("AUTHOR_EXPLICIT_ALIAS_TOKEN"
                                        if p.get("pd_loading_from") == "ALIAS_TOKEN" else "NAME_TOKEN")

    # 标签集合 / 家族模板 / 通用称谓 → 展开成候选身份，不建样品、不合并
    label_expansions: dict[str, list[str]] = {}
    for e, p, nr in sample_rows:
        if nr["is_identity"]:
            continue
        atoms = [a for a in p["atoms"] if SUPPORT_RE.search(a)] if nr["scope"] == "LABEL_SET" else []
        hits = []
        for a in atoms:
            cid = sample_by_key.get(EF.surf_key(a))
            hits.append(f"{flat(a)}→{cid}" if cid else f"{flat(a)}→UNRESOLVED")
        label_expansions[e["entity_id"]] = hits
        slot = next(s for s in canonical if e["entity_id"] in s["member_raw_entity_ids"])
        slot["candidate_identity_expansion"] = hits
        review.append({
            "issue_class": "NON_ATOMIC_OR_GENERIC_SAMPLE_LABEL",
            "subject_raw_ids": e["entity_id"],
            "subject_surfaces": flat(e["surface_form"]),
            "candidate_canonical_ids": "|".join(x.split("→")[1] for x in hits) or "UNRESOLVED",
            "why_not_merged": {"LABEL_SET": "一条标签列出多个样品，按不猜原则不并成单一样品身份",
                               "FAMILY_TEMPLATE": "家族/变量模板写法无法确定具体样品",
                               "GENERIC": "通用称谓不指代某一个具体样品"}.get(nr["scope"], nr["scope"]),
            "question_for_expert": f"标签「{flat(e['surface_form'])}」覆盖 "
                                   f"{len(e['member_record_ids'])} 条原始记录，应绑定到哪些规范化样品？",
            "default_handling": "记录与证据原样保留在该非身份槽位，不参与 P02 事实归并",
            "severity": "P1",
            "evidence_element_ids": [a.get("element_id") for a in e["evidence_anchors_distinct"]],
        })

    # R-S2 作者显式别名（原文独立语句给出的等记，且存在两个同名槽位时并入左名）
    alias_merges = []
    for right_key, left_key in explicit_alias.items():
        r_slots = [s for s in canonical if s["canonical_layer"] == "SAMPLE" and s["surf_key"] == right_key]
        l_slots = [s for s in canonical if s["canonical_layer"] == "SAMPLE" and s["surf_key"] == left_key]
        for rs in r_slots:
            tgt = next((ls for ls in l_slots if ls["sample_state"] == rs["sample_state"]
                        and ls is not rs), None)
            if tgt is None:
                continue
            src_id = rs["canonical_id"]
            tgt["member_raw_entity_ids"] += rs["member_raw_entity_ids"]
            tgt["member_record_ids"] += rs["member_record_ids"]
            tgt["member_row_uids"] += rs["member_row_uids"]
            for s in rs["member_surface_forms"]:
                if s not in tgt["member_surface_forms"]:
                    tgt["member_surface_forms"].append(s)
            tgt["alias_surface_forms"] = sorted(set(tgt.get("alias_surface_forms") or [])
                                                | {rs["canonical_name"]} | set(rs["alias_names"]))
            tgt["merge_rules_applied"].append("R-S2")
            tgt["document_scope"] = "+".join(sorted({tgt["document_scope"], rs["document_scope"]}))
            canonical.remove(rs)
            alias_merges.append({"canonical_id": tgt["canonical_id"], "absorbed": src_id,
                                 "left": tgt["canonical_name"], "right": rs["canonical_name"],
                                 "rule": "R-S2",
                                 "evidence": [x for x in alias_stmts
                                              if EF.surf_key(x["right"]) == right_key]})
    for e, p, nr in sample_rows:
        slot = next(s for s in canonical if e["entity_id"] in s["member_raw_entity_ids"])
        if nr["name_basis"] == "AUTHOR_EXPLICIT_ALIAS":
            kind, basis, rule = "AUTHOR_EXPLICIT_ALIAS", "作者原文 also denoted as 显式等记，取左名为规范名", "R-S2"
        elif len(slot["member_raw_entity_ids"]) > 1:
            kind, basis, rule = ("RAW_ENTITIES_NORMALIZED_TOGETHER",
                                 "同一 document + 同名 + 同状态 + 同路线（never_auto_merge 全轴一致）", "R-S1")
        elif not nr["is_identity"]:
            kind, basis, rule = ("NON_IDENTITY_LABEL_KEPT", "标签不指代单一样品，独立保留",
                                 "R-S8" if nr["scope"] in ("LABEL_SET", "CONTROL_MIXTURE") else "R-S9")
        else:
            kind, basis, rule = "EXACT_KEY_SINGLETON", "身份维度全一致（never_auto_merge）", "R-S1"
        mapping.append(base_row(e, kind, rule,
                                canonical_id=slot["canonical_id"],
                                canonical_name=slot["canonical_name"],
                                merge_basis=basis,
                                distinct_reason=(slot.get("candidate_identity_expansion") and
                                                 "候选展开: " + "; ".join(slot["candidate_identity_expansion"])) or None))

    # 负载量系列是否只在非身份标签里出现（提取层缺口，不是合并问题）
    raw_load_tokens = sorted({float(v) for e, p, nr in sample_rows
                              for v in LOADING_RE.findall(flat(e["surface_form"]))})
    identity_with_load = [s for s in canonical if s["canonical_layer"] == "SAMPLE"
                          and s["is_sample_identity"] and s.get("pd_loading_wt") is not None]
    if raw_load_tokens and len(identity_with_load) < len(raw_load_tokens):
        review.append({
            "issue_class": "PD_LOADING_SERIES_NOT_EXTRACTED_AS_SAMPLES",
            "subject_raw_ids": ",".join(e["entity_id"] for e, p, nr in sample_rows
                                         if LOADING_RE.search(flat(e["surface_form"]))),
            "subject_surfaces": "Pd 负载量系列 " + ", ".join(f"{v:g} wt%" for v in raw_load_tokens),
            "candidate_canonical_ids": "|".join(s["canonical_id"] for s in canonical
                                                if s["canonical_layer"] == "SAMPLE"
                                                and s.get("pd_loading_wt") is not None) or "无",
            "why_not_merged": "负载量样品名只出现在标签集合/图注里，A 面没有对应的独立样品记录；"
                              "按不猜原则不新建样品实体",
            "question_for_expert": "Ni-xPd/CeO2（x=" + ", ".join(f"{v:g}" for v in raw_load_tokens) +
                                   "）系列样品是否需要补抽取才能进入严格层？",
            "default_handling": "保留在标签集合槽位并登记缺口，不新建实体",
            "severity": "P1",
            "evidence_element_ids": sorted({a.get("element_id") for e, p, nr in sample_rows
                                            if LOADING_RE.search(flat(e["surface_form"]))
                                            for a in e["evidence_anchors_distinct"]}),
        })

    # 禁止合并轴的显式登记：状态 / 负载量 / 路线 / 跨文档同名
    for s in canonical:
        peers = [x for x in canonical if x is not s and (
            x["surf_key"] == s["surf_key"] or x.get("base_key") == s["surf_key"]
            or s.get("base_key") == x["surf_key"])]
        for pe in peers:
            if pe["document_scope"] != s["document_scope"] and pe["surf_key"] == s["surf_key"]:
                s["cross_face_candidate"] = pe["canonical_id"]
                pe["cross_face_candidate"] = s["canonical_id"]
                s["expert_review_needed"] = pe["expert_review_needed"] = True
                if s["canonical_id"] > pe["canonical_id"]:
                    continue  # 一对只登记一次
                review.append({
                    "issue_class": "CROSS_MAIN_SI_SAME_SAMPLE_NAME",
                    "subject_raw_ids": ",".join(s["member_raw_entity_ids"] + pe["member_raw_entity_ids"]),
                    "subject_surfaces": f"{s['canonical_name']} ↔ {pe['canonical_name']}",
                    "candidate_canonical_ids": f"{s['canonical_id']}|{pe['canonical_id']}",
                    "why_not_merged": "主文与 SI 分别建实体，是否同一批次需作者 SI 制备段直接对应，系统不猜",
                    "question_for_expert": "主文与 SI 中的同名样品是否为同一批次制备？",
                    "default_handling": "两条规范化实体各自保留，关系与事实不跨文档合并",
                    "severity": "P2",
                    "evidence_element_ids": sorted(set(s["evidence_element_ids"] + pe["evidence_element_ids"])),
                })

    # 状态轴 / 负载量轴 / 路线轴 → 记 base_identity 并转待确认（不合并）
    state_family = collections.defaultdict(list)
    for s in canonical:
        base = re.sub(r"[\-\s]*(fresh|used|spent|passivated|pre[\-\s]?reduced|reduced|calcined)$", "",
                      s["canonical_name"], flags=re.I).strip()
        state_family[EF.surf_key(base)].append(s)
    for base, members in state_family.items():
        if len(members) < 2:
            continue
        for s in members:
            s["base_identity_name"] = flat(base)
            s["state_family_canonical_ids"] = [x["canonical_id"] for x in members]
        states = {m["sample_state"] for m in members} - {None}
        if len(states) < 2:
            continue  # 同名跨文档由 CROSS_MAIN_SI 登记；同名同状态由上游 never_auto_merge 处理
        review.append({
            "issue_class": "STATE_VARIANT_KEPT_SEPARATE",
            "subject_raw_ids": ",".join(x for m in members for x in m["member_raw_entity_ids"]),
            "subject_surfaces": " | ".join(m["canonical_name"] for m in members),
            "candidate_canonical_ids": "|".join(m["canonical_id"] for m in members),
            "why_not_merged": "R-S4 样品状态是身份维度：fresh/used/spent/passivated 不可归并",
            "question_for_expert": "同一基样的不同状态是否需要在审查界面折叠成一组展示？",
            "default_handling": "各自独立成条，仅记 base_identity 关联",
            "severity": "P3",
            "evidence_element_ids": sorted({e for m in members for e in m["evidence_element_ids"]}),
        })
    load_family = collections.defaultdict(list)
    for s in canonical:
        base = EF.surf_key(re.sub(r"ni[\s\-]*\d+(?:\.\d+)?[\s\-]*pd", "Ni-Pd", s["canonical_name"], flags=re.I))
        load_family[base].append(s)
    for base, members in load_family.items():
        loads = sorted({m["pd_loading_wt"] for m in members if m["pd_loading_wt"] is not None})
        if len(members) < 2 or len(loads) < 2:
            continue
        for m in members:
            m["loading_family_canonical_ids"] = [x["canonical_id"] for x in members]
            m["loading_family_values_wt_pct"] = loads
        review.append({
            "issue_class": "PD_LOADING_SERIES_KEPT_SEPARATE",
            "subject_raw_ids": ",".join(x for m in members for x in m["member_raw_entity_ids"]),
            "subject_surfaces": " | ".join(f"{m['canonical_name']}(Pd {m['pd_loading_wt']} wt%)" for m in members),
            "candidate_canonical_ids": "|".join(m["canonical_id"] for m in members),
            "why_not_merged": "R-S5 不同 Pd 负载量属不同样品，禁止按名称相似合并",
            "question_for_expert": "Ni-xPd/CeO2 负载量系列是否作为一组系列样品统一编号？",
            "default_handling": "每条独立保留，仅记录系列关系",
            "severity": "P1",
            "evidence_element_ids": sorted({e for m in members for e in m["evidence_element_ids"]}),
        })

    # ---- 2) COMPONENT / PROCESS / MEASUREMENT_EVENT / PERFORMANCE_TEST
    for e in raw_entities:
        layer = e["entity_layer"]
        surf = flat(e["surface_form"])
        if layer == "SAMPLE":
            continue
        if layer == "MEASUREMENT_EVENT":
            kind = classify_measurement(surf)
            tech = tech_of(surf)
            if kind == "TECHNIQUE" and tech:
                slot = next((x for x in canonical if x["canonical_layer"] == "MEASUREMENT_METHOD"
                             and x["canonical_name"] == tech), None)
                if slot is None:
                    slot = {"canonical_id": new_id("MEASUREMENT_EVENT"), "canonical_layer": "MEASUREMENT_METHOD",
                            "canonical_name": tech, "document_scope": e["document_id"],
                            "member_raw_entity_ids": [], "member_record_ids": [], "member_row_uids": [],
                            "member_surface_forms": [], "merge_rules_applied": ["R-M1"],
                            "evidence_ids": [], "evidence_element_ids": [],
                            "identity_scope": "METHOD", "expert_review_needed": False}
                    canonical.append(slot)
                slot["member_raw_entity_ids"].append(e["entity_id"])
                slot["member_record_ids"] += e["member_record_ids"]
                slot["member_row_uids"] += e["member_record_row_uids"]
                if surf not in slot["member_surface_forms"]:
                    slot["member_surface_forms"].append(surf)
                slot["document_scope"] = "+".join(sorted({slot["document_scope"], e["document_id"]}))
                mk, rule, basis = "TECHNIQUE_ALIAS_NORMALIZED", "R-M1", "同一表征方法的别名/写法归一"
            else:
                cid = new_id("MEASUREMENT_EVENT")
                canonical.append({
                    "canonical_id": cid, "canonical_layer": layer, "canonical_name": surf,
                    "document_scope": e["document_id"], "member_raw_entity_ids": [e["entity_id"]],
                    "member_record_ids": e["member_record_ids"], "member_row_uids": e["member_record_row_uids"],
                    "member_surface_forms": [surf], "merge_rules_applied": ["R-M2"],
                    "evidence_ids": [], "evidence_element_ids": [],
                    "identity_scope": kind, "method_ref": tech,
                    "expert_review_needed": kind in ("FIGURE_CAPTION_LABEL", "METHOD_SENTENCE"),
                })
                mk, rule, basis = "NON_MERGIBLE_" + kind, "R-M2", "图注/仪器/方法句不是可合并身份，独立保留"
            mapping.append(base_row(e, mk, rule, merge_basis=basis,
                                   canonical_id=(next((x["canonical_id"] for x in canonical
                                                       if e["entity_id"] in x["member_raw_entity_ids"]), None)),
                                   canonical_name=next((x["canonical_name"] for x in canonical
                                                        if e["entity_id"] in x["member_raw_entity_ids"]), None)))
            continue

        if layer == "PROCESS":
            routes = routes_of(surf)
            single = routes[0] if len(routes) == 1 and len(surf) <= 40 else None
            if single:
                slot = next((x for x in canonical if x["canonical_layer"] == "PREPARATION_ROUTE"
                             and x["canonical_name"] == single), None)
                if slot is None:
                    slot = {"canonical_id": new_id("PROCESS"), "canonical_layer": "PREPARATION_ROUTE",
                            "canonical_name": single, "document_scope": e["document_id"],
                            "member_raw_entity_ids": [], "member_record_ids": [], "member_row_uids": [],
                            "member_surface_forms": [], "merge_rules_applied": ["R-P1"],
                            "evidence_ids": [], "evidence_element_ids": [],
                            "identity_scope": "ROUTE", "expert_review_needed": False}
                    canonical.append(slot)
                slot["member_raw_entity_ids"].append(e["entity_id"])
                slot["member_record_ids"] += e["member_record_ids"]
                slot["member_row_uids"] += e["member_record_row_uids"]
                if surf not in slot["member_surface_forms"]:
                    slot["member_surface_forms"].append(surf)
                mk, rule = "ROUTE_ALIAS_NORMALIZED", "R-P1"
            else:
                cid = new_id("PROCESS")
                canonical.append({
                    "canonical_id": cid, "canonical_layer": "PROCEDURE_DESCRIPTION", "canonical_name": surf,
                    "document_scope": e["document_id"], "member_raw_entity_ids": [e["entity_id"]],
                    "member_record_ids": e["member_record_ids"], "member_row_uids": e["member_record_row_uids"],
                    "member_surface_forms": [surf], "merge_rules_applied": ["R-P1"],
                    "evidence_ids": [], "evidence_element_ids": [],
                    "identity_scope": "PROCEDURE_NARRATIVE", "routes_mentioned": routes,
                    "expert_review_needed": False,
                })
                mk, rule = "PROCEDURE_NARRATIVE", "R-P1"
            mapping.append(base_row(e, mk, rule, merge_basis="制备路线别名归一" if single else "工艺叙述整段保留",
                                   canonical_id=next((x["canonical_id"] for x in canonical
                                                      if e["entity_id"] in x["member_raw_entity_ids"]), None),
                                   canonical_name=next((x["canonical_name"] for x in canonical
                                                        if e["entity_id"] in x["member_raw_entity_ids"]), None)))
            continue

        if layer == "PERFORMANCE_TEST":
            sub = "FFA" if re.search(r"\bfffa\b|furfural(?!.*tetra)", surf, re.I) else \
                ("FA" if re.search(r"\bfa\b|furoic|furfuryl", surf, re.I) else None)
            temp = re.findall(r"(\d+(?:\.\d+)?)\s*(?:°\s*C|deg\s*c|c\b)", surf, re.I)
            pres = re.findall(r"(\d+(?:\.\d+)?)\s*(mpa|bar)", surf, re.I)
            sig = "|".join([x for x in [
                f"substrate={sub}" if sub else None,
                f"T={temp[0]}C" if temp else None,
                f"P={pres[0][0]}{pres[0][1].lower()}" if pres else None] if x])
            cid = new_id("PERFORMANCE_TEST")
            canonical.append({
                "canonical_id": cid, "canonical_layer": "PERFORMANCE_TEST", "canonical_name": surf,
                "document_scope": e["document_id"], "member_raw_entity_ids": [e["entity_id"]],
                "member_record_ids": e["member_record_ids"], "member_row_uids": e["member_record_row_uids"],
                "member_surface_forms": [surf], "merge_rules_applied": ["R-T1"],
                "evidence_ids": [], "evidence_element_ids": [],
                "identity_scope": "TEST_EVENT", "substrate": sub,
                "temperature_c": temp[0] if temp else None,
                "pressure": f"{pres[0][0]} {pres[0][1]}" if pres else None,
                "condition_signature": sig or None, "expert_review_needed": False,
            })
            mapping.append(base_row(e, "TEST_EVENT_KEPT_SEPARATE", "R-T1",
                                    merge_basis="R-T1 签名一致只建候选组，不自动合并",
                                    canonical_id=cid, canonical_name=surf))
            continue

        # COMPONENT
        p = parse_sample_name(surf)
        is_statement = bool(re.search(r"\b(?:acts as|loaded onto|is attributed|plays a|contributes)\b",
                                      surf, re.I))
        is_header = bool(re.search(r"loading\s*[(%]", surf, re.I))
        is_external = e["origin_class"] == "EXTERNAL_REFERENCE"
        if is_statement or is_header or is_external:
            kind_name = ("COLUMN_HEADER" if is_header else
                         "EXTERNAL_CONCEPT" if is_external else "SURFACE_IS_STATEMENT")
            cid = new_id("COMPONENT")
            canonical.append({
                "canonical_id": cid, "canonical_layer": kind_name + "_NOT_COMPONENT",
                "canonical_name": surf,
                "document_scope": e["document_id"], "member_raw_entity_ids": [e["entity_id"]],
                "member_record_ids": e["member_record_ids"], "member_row_uids": e["member_record_row_uids"],
                "member_surface_forms": [surf], "merge_rules_applied": ["R-S9"],
                "evidence_ids": [], "evidence_element_ids": [],
                "identity_scope": kind_name, "is_component_identity": False,
                "role_class": e["role_class"], "origin_class": e["origin_class"],
                "upstream_role_note": ("上游 role_class 把该写法判为 " + "/".join(e["role_class"])
                                       + "，与组分身份不符" if e["role_class"] != ["UNRESOLVED_COMPONENT_ROLE"] else None),
                "expert_review_needed": True,
            })
            mapping.append(base_row(e, kind_name + "_NOT_COMPONENT", "R-S9",
                                    canonical_id=cid, canonical_name=surf,
                                    note="surface_form 不是具体组分名（表格表头/论断句/文献概念），身份维度不适用，不并入组分实体"))
            review.append({
                "issue_class": "COMPONENT_LAYER_NON_COMPONENT_" + kind_name,
                "subject_raw_ids": e["entity_id"], "subject_surfaces": surf,
                "candidate_canonical_ids": cid,
                "why_not_merged": "表格表头/论断句/外部文献概念都不是本文的组分实体，按不猜原则不并入组分",
                "question_for_expert": f"'{surf}' 应归入组分、表征条件，还是机理概念？",
                "default_handling": "独立保留并标注，不影响原始记录",
                "severity": "P3",
                "evidence_element_ids": mapping[-1]["evidence_element_ids"],
            })
            continue
        name = surf
        basis = "R-S1"
        if p["surf_key"] == "ceriasupport" or p["surf_key"] == "ceria":
            name = "CeO2"
            basis = "R-S3"
        slot = next((x for x in canonical if x["canonical_layer"] == "COMPONENT"
                     and x["surf_key"] == EF.surf_key(name)), None)
        if slot is None:
            slot = {"canonical_id": new_id("COMPONENT"), "canonical_layer": "COMPONENT",
                    "canonical_name": name, "surf_key": EF.surf_key(name),
                    "document_scope": e["document_id"],
                    "role_class": e["role_class"], "member_raw_entity_ids": [],
                    "member_record_ids": [], "member_row_uids": [], "member_surface_forms": [],
                    "merge_rules_applied": [basis], "evidence_ids": [], "evidence_element_ids": [],
                    "identity_scope": "COMPONENT", "is_component_identity": True,
                    "expert_review_needed": False}
            canonical.append(slot)
        slot["member_raw_entity_ids"].append(e["entity_id"])
        slot["member_record_ids"] += e["member_record_ids"]
        slot["member_row_uids"] += e["member_record_row_uids"]
        if surf not in slot["member_surface_forms"]:
            slot["member_surface_forms"].append(surf)
        for r in e["role_class"]:
            if r not in slot["role_class"]:
                slot["role_class"].append(r)
        mk = "COMPONENT_ALIAS_NORMALIZED" if basis == "R-S3" else "EXACT_KEY_COMPONENT"
        mapping.append(base_row(e, mk, basis,
                                merge_basis=("ceria ≡ CeO2（化学命名别名，非样品身份合并）"
                                             if basis == "R-S3" else "同组分层同名同轴"),
                                canonical_id=slot["canonical_id"], canonical_name=slot["canonical_name"]))
        if p["surf_key"] in ("ce", "ni", "cu", "co", "pd") or surf.lower().startswith("trace"):
            review.append({
                "issue_class": "ELEMENT_TOKEN_VS_OXIDE_COMPONENT",
                "subject_raw_ids": e["entity_id"], "subject_surfaces": surf,
                "candidate_canonical_ids": slot["canonical_id"],
                "why_not_merged": "元素符号（Ce/Ni/…）与氧化物组分是否同指需作者原文支撑，本层不推断",
                "question_for_expert": f"'{surf}' 是否即指 {name} 组分？",
                "default_handling": "按同组分槽位保留但标 expert_review，不参与事实归并",
                "severity": "P3",
                "evidence_element_ids": mapping[-1]["evidence_element_ids"],
            })

    # 非身份槽位不携带负载量身份维度（那只是标签文本里的数字，不是样品身份）
    for s in canonical:
        if s["canonical_layer"] == "SAMPLE" and not s["is_sample_identity"] and s["pd_loading_wt"] is not None:
            s["pd_loading_in_label_only"] = s["pd_loading_wt"]
            s["pd_loading_wt"] = None
            s["pd_loading_basis"] = "LABEL_TEXT_ONLY"

    # 证据回填
    for s in canonical:
        eids, elements = c.anchors_of(s["member_row_uids"])
        s["evidence_ids"] = eids
        s["evidence_element_ids"] = elements
        s["evidence_anchor_count"] = len(eids)
        s["record_count"] = len(s["member_record_ids"])

    # 通用称谓 / 标签集合 / 家族模板 → 从条目面（B 面）建待确认，不动 A 面
    label_stat = collections.defaultdict(lambda: {"items": [], "anchors": set(), "verdicts": collections.Counter()})
    for it in c.items:
        lab = it.get("sample_label")
        if not lab:
            continue
        st = label_stat[flat(lab)]
        st["items"].append(it["item_id"])
        st["verdicts"][it.get("verdict") or "NONE"] += 1
        for a in it.get("anchors") or []:
            st["anchors"].add((a.get("document_id") or DOC, a.get("element_id")))

    for lab, st in sorted(label_stat.items(), key=lambda kv: -len(kv[1]["items"])):
        scope = label_scope(lab)
        p = parse_sample_name(lab)
        hit = sample_by_key.get(p["surf_key"])
        if scope == "SINGLE_SAMPLE" and hit:
            tgt = next(s for s in canonical if s["canonical_id"] == hit)
            tgt["mentioned_by_item_ids"] = sorted(set(tgt.get("mentioned_by_item_ids") or []) | set(st["items"]))
            mapping.append({
                "raw_face": "B:P03.1条目sample_label", "raw_id": ",".join(st["items"][:6]) +
                ("…" if len(st["items"]) > 6 else ""),
                "raw_surface": lab, "entity_layer": "SAMPLE", "mapping_kind": "ITEM_LABEL_TO_CANONICAL",
                "rule_id": "R-S1", "merge_basis": "条目样品标签与规范化样品名一致",
                "distinct_reason": None, "source_documents": sorted({d for d, _ in st["anchors"]}),
                "original_record_ids": [], "original_row_uids": [],
                "evidence_ids": [], "evidence_element_ids": sorted({e for _, e in st["anchors"] if e}),
                "profile_ids": [], "canonical_id": hit, "canonical_name": tgt["canonical_name"], "note": None})
            continue
        atoms = p["atoms"] if scope == "LABEL_SET" else []
        atom_ids = []
        for a in atoms:
            cid = sample_by_key.get(EF.surf_key(a))
            if cid:
                atom_ids.append(f"{a}→{cid}")
        cid = "UNRESOLVED-" + hashlib.sha1(EF.surf_key(lab).encode()).hexdigest()[:8]
        mapping.append({
            "raw_face": "B:P03.1条目sample_label", "raw_id": ",".join(st["items"][:6]) +
            ("…" if len(st["items"]) > 6 else ""),
            "raw_surface": lab, "entity_layer": "SAMPLE", "mapping_kind": "ITEM_LABEL_" + scope,
            "rule_id": "R-S8" if scope == "LABEL_SET" else "R-S9",
            "merge_basis": None,
            "distinct_reason": {"LABEL_SET": "一条标签列出多个样品，不是单一样品身份",
                                "FAMILY_TEMPLATE": "家族/变量模板写法（M = Cu, Co / Ni-xPd）",
                                "GENERIC": "通用称谓，不指代某一个具体样品",
                                "CONTROL_MIXTURE": "物理混合物对照，是独立对照样品",
                                "EMPTY": "无标签"}.get(scope, scope),
            "source_documents": sorted({d for d, _ in st["anchors"]}),
            "original_record_ids": [], "original_row_uids": [],
            "evidence_ids": [], "evidence_element_ids": sorted({e for _, e in st["anchors"] if e}),
            "profile_ids": [], "canonical_id": cid, "canonical_name": None,
            "note": "候选展开: " + "; ".join(atom_ids) if atom_ids else None})
        review.append({
            "issue_class": "ITEM_SAMPLE_LABEL_" + scope,
            "subject_raw_ids": ",".join(st["items"][:8]) + ("…" if len(st["items"]) > 8 else ""),
            "subject_surfaces": lab,
            "candidate_canonical_ids": "|".join(x.split("→")[1] for x in atom_ids) or cid,
            "why_not_merged": {"LABEL_SET": "按不猜原则不拆成单样品身份",
                               "FAMILY_TEMPLATE": "模板写法无法确定具体样品",
                               "GENERIC": "通用称谓无法定位具体样品",
                               "CONTROL_MIXTURE": "对照混合物未给批次标签"}.get(scope, scope),
            "question_for_expert": f"条目标签「{lab}」覆盖 {len(st['items'])} 条知识条目，应绑定到哪些规范化样品？",
            "default_handling": "条目保持 UNTIED/原标签不变，仅登记候选映射",
            "severity": "P1" if scope in ("LABEL_SET", "GENERIC") else "P2",
            "evidence_element_ids": sorted({e for _, e in st["anchors"] if e}),
        })

    # ---- 3) legacy T03 实体面（C 面）对照
    legacy_hit = legacy_miss = 0
    stage_record_ids = {r["record_id"] for r in c.records}
    for e in c.legacy_entities:
        cid = sample_by_key.get(e["normalized_surface_form"]) or next(
            (x["canonical_id"] for x in canonical
             if EF.surf_key(x["canonical_name"]) == e["normalized_surface_form"]), None)
        in_stage = len([m for m in e["member_record_ids"] if m in stage_record_ids])
        if cid:
            legacy_hit += 1
        else:
            legacy_miss += 1
        mapping.append({
            "raw_face": "C:T03历史实体面", "raw_id": e["entity_id"],
            "raw_surface": flat(e["surface_form"]), "entity_layer": e["entity_layer"],
            "mapping_kind": "LEGACY_ENTITY_RECONCILED" if cid else "LEGACY_ENTITY_UNMATCHED",
            "rule_id": "对照", "merge_basis": None,
            "distinct_reason": (f"{c.legacy_desc}，"
                                f"其中 {in_stage} 条记录号出现在本次 P03.1 严格层 {len(c.records)} 条内"),
            "source_documents": [e["document_id"]],
            "original_record_ids": e["member_record_ids"], "original_row_uids": e["member_record_row_uids"],
            "evidence_ids": [], "evidence_element_ids": [a.get("element_id")
                                                         for a in e["evidence_anchors_distinct"]],
            "profile_ids": e["profile_ids"], "canonical_id": cid, "canonical_name": None, "note": None})
    legacy_member_ids = {m for e in c.legacy_entities for m in e["member_record_ids"]}
    legacy_in_stage = len(legacy_member_ids & stage_record_ids)

    # ---- 4) 记录面守恒（不丢记录）
    ent_rows = {u for e in raw_entities for u in e["member_record_row_uids"]}
    skipped = gaudit["unclassified_rows"]
    skipped_uids = {x["row_uid"] for x in skipped}
    fact_layer_rows = [r for r in c.records
                       if r["row_uid"] not in ent_rows and r["row_uid"] not in skipped_uids]
    all_uids = [r["row_uid"] for r in c.records]

    # ---- 5) 闸门
    gates = []
    gate_details = {}
    rc = gate_record_not_conserved(ent_rows, skipped_uids, {r["row_uid"] for r in fact_layer_rows},
                                   all_uids)
    if rc:
        gates.append(f"RECORD_NOT_CONSERVED: {rc}")
    for name, fn in (("LOADING_MISMERGE", gate_loading_mismerge),
                     ("STATE_MISMERGE", gate_state_mismerge),
                     ("ROUTE_MISMERGE", gate_route_mismerge)):
        bad = fn(canonical, raw_by_id)
        gate_details[name] = bad
        if bad:
            gates.append(f"{name}: {[(x['canonical_id'], x['distinct_values']) for x in bad]}")
    no_anchor = [s["canonical_id"] for s in canonical if not s["evidence_element_ids"]]
    # 无锚点不判红（部分记录 anchors 为空是继承事实），但必须计数并落盘
    selftest = run_gate_selftest(canonical, raw_by_id, ent_rows, skipped_uids,
                                 fact_layer_rows, all_uids)
    selftest_red = sum(1 for x in selftest if x.get("old_shape_fires") is True)
    selftest_pass = sum(1 for x in selftest if str(x["verdict"]).startswith("PASS"))

    counts = {
        "stage_records": len(c.records),
        "raw_entities_face_A": len(raw_entities),
        "raw_entity_member_rows": len(ent_rows),
        "fact_layer_rows": len(fact_layer_rows),
        "unclassified_rows": len(skipped),
        "canonical_entities": len(canonical),
        "canonical_by_layer": dict(collections.Counter(s["canonical_layer"] for s in canonical)),
        "canonical_samples": sum(1 for s in canonical if s["canonical_layer"] == "SAMPLE"),
        "canonical_sample_identities": sum(1 for s in canonical
                                           if s["canonical_layer"] == "SAMPLE" and s["is_sample_identity"]),
        "canonical_non_identity_label_slots": sum(1 for s in canonical
                                                  if s["canonical_layer"] == "SAMPLE"
                                                  and not s["is_sample_identity"]),
        "raw_sample_entities": len(sample_rows),
        "explicit_alias_merges": len(alias_merges),
        "multi_raw_canonicals": sum(1 for s in canonical if len(s["member_raw_entity_ids"]) > 1),
        "multi_raw_members": sum(len(s["member_raw_entity_ids"]) for s in canonical
                                 if len(s["member_raw_entity_ids"]) > 1),
        "single_raw_canonicals": sum(1 for s in canonical if len(s["member_raw_entity_ids"]) == 1),
        "alias_normalized_slots": sum(1 for s in canonical
                                      if s["canonical_layer"] == "SAMPLE"
                                      and s["naming_basis"] == "AUTHOR_EXPLICIT_ALIAS"),
        "technique_alias_groups": sum(1 for s in canonical if s["canonical_layer"] == "MEASUREMENT_METHOD"),
        "route_alias_groups": sum(1 for s in canonical if s["canonical_layer"] == "PREPARATION_ROUTE"),
        "mapping_rows": len(mapping),
        "review_rows": len(review),
        "item_labels": len(label_stat),
        "item_labels_single_resolved": sum(1 for m in mapping if m["mapping_kind"] == "ITEM_LABEL_TO_CANONICAL"),
        "item_labels_unresolved": sum(1 for m in mapping if str(m["mapping_kind"]).startswith("ITEM_LABEL_")
                                      and m["mapping_kind"] != "ITEM_LABEL_TO_CANONICAL"),
        "legacy_entities": len(c.legacy_entities),
        "legacy_entities_reconciled": legacy_hit,
        "legacy_entities_unmatched": legacy_miss,
        "legacy_member_records_in_stage": legacy_in_stage,
        "canonical_without_evidence_anchor": len(no_anchor),
        "unclassified_record_types": dict(collections.Counter(x["record_type"] for x in skipped)),
        "gate_rows_red": len(gates),
        "gate_selftest_rows": len(selftest),
        "gate_selftest_red": selftest_red,
        "gate_selftest_pass": selftest_pass,
    }

    prev_inputs = {}
    if (OUT / "entity_registry.json").exists():
        prev = json.loads((OUT / "entity_registry.json").read_text(encoding="utf-8")) or {}
        prev_inputs = {x["name"]: x["sha256"] for x in prev.get("inputs", [])}
    t_run = RUN_STARTED_AT
    inputs_untouched = []
    for n, p in INPUTS:
        if not p.exists():
            continue
        h = sha256(p)
        inputs_untouched.append({
            "name": n, "path": rel_p(p), "sha256": h,
            "previous_run_sha256": prev_inputs.get(n),
            "same_as_previous_run": (None if not prev_inputs else prev_inputs.get(n) == h),
            "written_during_this_run": p.stat().st_mtime > t_run,
        })
    registry = {
        "profile": f"{DOC}-normalization-v1 / P01 entity registry",
        "generated_at": now(),
        "unit": "FAST-NORM-P01（离线，0 次 LLM 调用）",
        "method": {
            "identity_contract": "pilot_entity_fusion.build_entities（never_auto_merge，身份维度全一致才合并）",
            "rules": RULES,
            "alias_statements_found_in_ir": alias_stmts,
        },
        "inputs": [{"name": n, "path": rel_p(p), "sha256": sha256(p)}
                   for n, p in INPUTS if p.exists()],
        "counts": counts,
        "entities": canonical,
        "explicit_alias_merges": alias_merges,
        "alias_slots": [{"canonical_id": s["canonical_id"], "canonical_name": s["canonical_name"],
                         "alias_names": s.get("alias_names") or s.get("alias_surface_forms"),
                         "pd_loading_wt": s.get("pd_loading_wt"),
                         "pd_loading_basis": s.get("pd_loading_basis"),
                         "evidence_element_ids": s["evidence_element_ids"],
                         "member_record_ids": s["member_record_ids"]}
                        for s in canonical if s["canonical_layer"] == "SAMPLE"
                        and s.get("naming_basis") == "AUTHOR_EXPLICIT_ALIAS"],
        "loading_guard_evidence": [{"canonical_id": s["canonical_id"],
                                    "canonical_name": s["canonical_name"],
                                    "pd_loading_wt": s.get("pd_loading_wt"),
                                    "pd_loading_basis": s.get("pd_loading_basis"),
                                    "member_raw_surfaces": [flat(raw_by_id[m]["surface_form"])[:70]
                                                            for m in s["member_raw_entity_ids"]]}
                                   for s in canonical if s["canonical_layer"] == "SAMPLE"
                                   and s.get("is_sample_identity")],
        "gates": {"fail": gates, "canonical_without_evidence_anchor": no_anchor,
                  "detail": gate_details},
        "gate_selftest": selftest,
        "inputs_untouched": inputs_untouched,
    }
    OUT.mkdir(parents=True, exist_ok=True)
    for i, r in enumerate(review, 1):
        r["review_id"] = f"NR-{i:03d}"
    dump_csv(OUT / "entity_mapping.csv", mapping,
             ["raw_face", "raw_id", "raw_surface", "entity_layer", "mapping_kind", "rule_id",
              "canonical_id", "canonical_name", "merge_basis", "distinct_reason", "source_documents",
              "original_record_ids", "original_row_uids", "evidence_ids", "evidence_element_ids",
              "profile_ids", "note"])
    dump_csv(OUT / "sample_identity_review.csv", review,
             ["review_id", "issue_class", "subject_raw_ids", "subject_surfaces",
              "candidate_canonical_ids", "why_not_merged", "question_for_expert",
              "default_handling", "severity", "evidence_element_ids"])
    registry["review_rows"] = review
    registry["mapping_sample_ids"] = {s["canonical_id"]: s["member_record_ids"]
                                      for s in canonical if s["canonical_layer"] == "SAMPLE"}
    dump(OUT / "entity_registry.json", registry)
    return {"counts": counts, "gates": gates, "entities": canonical, "review": review,
            "mapping": mapping, "registry": registry}


def write_p01_report(res: dict, c: Inputs, seconds: float) -> None:
    n = res["counts"]
    lines = ["# P01 实体规范化报告", ""]
    lines.append(f"耗时 {seconds:.1f} 秒；离线运行，LLM 调用 0 次；历史目录只读。")
    lines.append("")
    lines.append("## 1. 做了什么")
    lines.append("")
    lines.append("- 复用 `pilot_entity_fusion.build_entities` 的身份维度契约（never_auto_merge）对 "
                 f"{n['stage_records']} 条 P03.1 严格层记录建原始实体面，再在其上叠加禁止合并轴"
                 "（状态/负载量/制备路线/跨文档同名）与别名规范化层（表征方法、制备路线、ceria≡CeO2、作者显式等记）。")
    lines.append("- 三个身份面全部对账：A=P03.1 严格层记录实体、B=P03.1 全文档案条目的 sample_label、"
                 "C=T03 历史实体面。")
    lines.append("")
    lines.append("## 2. 检查点数字（全部从盘上产物重算）")
    lines.append("")
    lines.append("| 检查点 | 数值 |")
    lines.append("|---|---|")
    lines.append(f"| 原始记录数（输入实体面） | {n['stage_records']} |")
    lines.append(f"| 原始实体数（A 面，身份维度分组后） | {n['raw_entities_face_A']} |")
    lines.append(f"| 原始样品层实体数 | {n['raw_sample_entities']} |")
    lines.append(f"| 原始条目样品标签数（B 面） | {n['item_labels']} |")
    lines.append(f"| 原始实体数（C 面，T03 历史实体） | {n['legacy_entities']} |")
    lines.append(f"| 规范化实体总数 | {n['canonical_entities']} |")
    lines.append(f"| 规范化样品身份数 | {n['canonical_sample_identities']} |")
    lines.append(f"| 非身份样品标签槽位数（标签集合/通用称谓/家族模板） | {n['canonical_non_identity_label_slots']} |")
    lines.append(f"| 明确合并组数（≥2 条原始实体归为一条） | {n['multi_raw_canonicals']} 组，"
                 f"吸收 {n['multi_raw_members']} 条原始实体 |")
    lines.append(f"| 作者显式等记归一（槽位数 / 因等记发生的双槽合并数） | {n['alias_normalized_slots']} / "
                 f"{n['explicit_alias_merges']}（A 面若无「同名实体 + 带负载量实体」并存则为 0，明细见 §4 等记条目） |")
    lines.append(f"| 别名归一组数（表征方法 / 制备路线） | {n['technique_alias_groups']} / {n['route_alias_groups']} |")
    lines.append(f"| 未合并（单条原始实体独立保留）数 | {n['single_raw_canonicals']} |")
    lines.append(f"| 待确认样品标签条目数（B 面） | {n['item_labels_unresolved']} |")
    lines.append(f"| 待确认裁定行数（sample_identity_review.csv） | {n['review_rows']} |")
    lines.append(f"| 是否存在不同 Pd 负载量样品被误合并 | "
                 f"{'是（闸门 LOADING_MISMERGE 落红）' if any(g.startswith('LOADING') for g in res['gates']) else '否 —— 逐条前后确证见 §4.1'} |")
    lines.append(f"| 是否存在不同样品状态（fresh/used/spent）被误合并 | "
                 f"{'是（' + str(res['registry']['gates']['detail']['STATE_MISMERGE']) + '）' if res['registry']['gates']['detail']['STATE_MISMERGE'] else '否'} |")
    lines.append(f"| 是否存在不同制备路线（-IMP 等）被误合并 | "
                 f"{'是（' + str(res['registry']['gates']['detail']['ROUTE_MISMERGE']) + '）' if res['registry']['gates']['detail']['ROUTE_MISMERGE'] else '否'} |")
    lines.append(f"| 记录守恒闸门 | "
                 f"{'落红' if any(g.startswith('RECORD_NOT') for g in res['gates']) else '未触发'} |")
    lines.append(f"| 闸门非恒绿对照（旧形状落红 / 对照行数） | {n['gate_selftest_red']} / "
                 f"{n['gate_selftest_rows']} —— 见 §4.2 |")
    lines.append("")
    lines.append("## 3. 记录守恒")
    lines.append("")
    lines.append(f"- 实体成员记录 {n['raw_entity_member_rows']} + 事实层记录 {n['fact_layer_rows']} + "
                 f"未进入实体层的记录类型 {n['unclassified_rows']} = "
                 f"{n['raw_entity_member_rows'] + n['fact_layer_rows'] + n['unclassified_rows']} 条，"
                 f"与输入 {n['stage_records']} 条一致"
                 f"{'（闸门 RECORD_NOT_CONSERVED 落红，见 §2 闸门行）' if any(g.startswith('RECORD_NOT') for g in res['gates']) else '（闸门 RECORD_NOT_CONSERVED 未触发）'}。")
    lines.append(f"- 未进入实体层的 {n['unclassified_rows']} 条记录类型为 "
                 + "、".join(f"`{k}`×{v}" for k, v in sorted(n["unclassified_record_types"].items()))
                 + "，属 v0.4 概念层而非对象层，保留在事实/认知层，不删不改。")
    lines.append("")
    lines.append("## 4. 实际优化内容")
    lines.append("")
    lines.append("### 4.1 负载量误合并专项检查（逐条前后确证）")
    lines.append("")
    lines.append("对每个规范化样品身份槽位，回看其成员原始实体写法解析出的 Pd 负载量；"
                 "同槽内出现 >1 个负载量即判 LOADING_MISMERGE 落红。本次结果："
                 + (f"落红 {res['registry']['gates']['detail']['LOADING_MISMERGE']}"
                    if res["registry"]["gates"]["detail"]["LOADING_MISMERGE"] else "未触发。"))
    lines.append("")
    lines.append("| 规范化样品 | 成员原始写法 | Pd 负载量 | 依据 |")
    lines.append("|---|---|---|---|")
    for x in res["registry"]["loading_guard_evidence"]:
        lines.append(f"| {mdc(x['canonical_name'])} ({x['canonical_id']}) | "
                     f"{mdc(' / '.join(x['member_raw_surfaces']))} | "
                     f"{('%.2f wt%%' % x['pd_loading_wt']) if x['pd_loading_wt'] is not None else '未申报'} | "
                     f"{x['pd_loading_basis'] or '—'} |")
    lines.append("")
    lines.append("### 4.2 闸门非恒绿对照（旧形状落红）")
    lines.append("")
    lines.append("闸门全部报绿本身不构成证据：把每个闸门谓词喂给一个刻意恢复成修复前形状的输入，"
                 "确认它确实会落红。下表只在内存中构造，不写回任何产物。")
    lines.append("")
    lines.append("| 闸门 | 干净形状报红 | 旧形状报红 | 注入的错误形状 | 证据来源 | 判定 |")
    lines.append("|---|---|---|---|---|---|")
    for x in res["registry"]["gate_selftest"]:
        lines.append(f"| {x['gate']} | {'是' if x.get('clean_shape_fires') else '否'} | "
                     f"{'—' if x.get('old_shape_fires') is None else ('是' if x['old_shape_fires'] else '否')} | "
                     f"{mdc(x.get('mutation', '—'))} | {mdc(x.get('mutation_source', '—'))} | {x['verdict']} |")
    lines.append("")
    for m in res["registry"]["explicit_alias_merges"]:
        ev = (m["evidence"] or [{}])[0]
        lines.append(f"- 作者显式等记合并：`{m['left']}` ≡ `{m['right']}` → 归一到 {m['canonical_id']}"
                     f"（证据元素 {ev.get('element_id')}，page {ev.get('page')}）。")
    for a in res["registry"]["alias_slots"]:
        lines.append(f"- 作者显式等记归一：`{a['canonical_name']}` ≡ `{'; '.join(a['alias_names'] or [])}`"
                     f" → {a['canonical_id']}（成员记录 {'; '.join(a['member_record_ids'])}；"
                     f"证据元素 {'; '.join(a['evidence_element_ids'])}）；"
                     f"Pd 负载量 {a['pd_loading_wt']} wt%（依据 {a['pd_loading_basis']}）。")
    meth = [s for s in res["entities"] if s["canonical_layer"] == "MEASUREMENT_METHOD"]
    lines.append(f"- 表征方法别名归一：{n['technique_alias_groups']} 组（"
                 + "、".join(f"{s['canonical_name']}[{len(s['member_surface_forms'])}写法]" for s in meth)
                 + "），组内每条原始记录与证据 ID 全部保留。")
    lines.append(f"- 图注/仪器/方法句不并入方法实体：{sum(1 for s in res['entities'] if s['canonical_layer'] == 'MEASUREMENT_EVENT')} 条独立保留，"
                 "其中标注 method_ref 的 "
                 f"{sum(1 for s in res['entities'] if s['canonical_layer'] == 'MEASUREMENT_EVENT' and s.get('method_ref'))} 条。")
    routes = [s for s in res["entities"] if s["canonical_layer"] == "PREPARATION_ROUTE"]
    lines.append(f"- 制备路线归一：{n['route_alias_groups']} 组（"
                 + "、".join(s["canonical_name"] for s in routes)
                 + "）；工艺整段叙述 "
                 f"{sum(1 for s in res['entities'] if s['canonical_layer'] == 'PROCEDURE_DESCRIPTION')} 条独立保留并标注 routes_mentioned。")
    lines.append(f"- 组分层归一：{sum(1 for s in res['entities'] if s['canonical_layer'] == 'COMPONENT')} 个组分实体，"
                 "其中 `ceria support` 归一到 `CeO2`（化学命名别名，不涉及样品身份合并）；"
                 f"非组分写法单列 {sum(1 for s in res['entities'] if s['canonical_layer'].endswith('NOT_COMPONENT'))} 条"
                 "（表格表头 / 论断句 / 外部文献概念）。")
    lines.append("")
    lines.append("## 5. 未解决 / 保留的问题")
    lines.append("")
    lines.append(f"- 条目样品标签待确认 {n['item_labels_unresolved']} 项（标签集合/家族模板/通用称谓/物理混合对照），"
                 "已进 `sample_identity_review.csv`，未做任何拆分或合并改写。")
    lines.append(f"- 主文与 SI 同名样品 {sum(1 for r in res['review'] if r['issue_class'] == 'CROSS_MAIN_SI_SAME_SAMPLE_NAME')} "
                 "组：按 R-S7 不自动合并，各自独立成条。")
    if n["legacy_entities"]:
        lines.append(f"- T03 历史实体面 {n['legacy_entities']} 条中 {n['legacy_entities_reconciled']} 条可对齐到本层规范化实体，"
                     f"{n['legacy_entities_unmatched']} 条无对应；历史面 {n['legacy_member_records_in_stage']} 条成员记录号落在本次 "
                     f"{n['stage_records']} 条严格层内，其余来自 `{rel_p(LEGACY_FK)}` 的早期记录命名空间"
                     " —— 属继承的口径差异，如实登记，不改写历史文件。")
    else:
        lines.append(f"- T03 历史实体面对本批不适用：`{rel_p(LEGACY_ENT)}` 里没有 {DOC} 的历史实体，"
                     f"故无历史面可比对，映射表 C 面为 0 行（未补造对照）。")
    lines.append(f"- 规范化实体无原文锚点的 {n['canonical_without_evidence_anchor']} 条"
                 + ("：上游记录 anchors 为空，属继承事实，未补造锚点。"
                    if n["canonical_without_evidence_anchor"] else "（全部规范化实体至少带一条原文元素锚点）。"))
    lines.append("")
    lines.append("## 6. 原始数据是否改变")
    lines.append("")
    ut = res["registry"]["inputs_untouched"]
    same = [x for x in ut if x["same_as_previous_run"] is True]
    diff = [x for x in ut if x["same_as_previous_run"] is False]
    wrote = [x for x in ut if x["written_during_this_run"]]
    lines.append(f"- 未变。本阶段只读输入，写入范围仅 `{OUT_REL}`。"
                 f"证据：{len(ut)} 项输入在本阶段重新计算 SHA256："
                 + (f"其中 {len(same)} 项与上一次 P01 运行登记的哈希逐字节一致"
                    f"{'，%d 项不一致（见 entity_registry.json.inputs_untouched）' % len(diff) if diff else '，无一改变'}"
                    if same or diff else "（本次为首轮运行，无上一轮哈希可比）")
                 + f"；{len(wrote)} 项输入的 mtime 落在本次运行时间窗内"
                 + ("—— 存在写入，见 registry。" if wrote else "（即本阶段未写任何输入文件）。"))
    lines.append("")
    lines.append("## 7. 下一阶段计划")
    lines.append("")
    seven_n = len(load_jsonl(SEVEN / "epistemic_seven_items.jsonl"))
    lines.append(f"- P02A 用本层规范化样品 ID 做科学事实归并（同事实多记录汇总、不同条件不合并、冲突分别保留并标单位换算）；"
                 f"P02B 逐条复核七类科研认知知识 {seven_n} 条的分类依据。")
    lines.append("")
    lines.append("## 8. 输入 / 输出文件")
    lines.append("")
    lines.append("输入（只读，SHA256 见 entity_registry.json）：")
    for x in res["registry"]["inputs"]:
        lines.append(f"- `{x['path']}`")
    lines.append("")
    lines.append("输出：")
    for f in sorted(OUT.glob("*")):
        lines.append(f"- `{f.name}` {f.stat().st_size:,} B")
    (OUT / "P01_REPORT.md").write_text("\n".join(lines), encoding="utf-8")


# ------------------------------------------------------------------ P02A 科学事实归并

FACT_KIND_BY_TYPE = {
    "QuantityRecord": "QUANTITY", "PropertyObservation": "PROPERTY",
    "CharacterizationFeature": "FEATURE", "Observation": "OBSERVATION",
    "Measurement": "MEASUREMENT", "ConditionSet": "CONDITION_CONTEXT",
    "Claim": "COGNITION_DEFERRED", "Evidence": "EVIDENCE_SUPPORT",
}
MERGIBLE_KINDS = {"QUANTITY", "PROPERTY", "FEATURE", "OBSERVATION", "MEASUREMENT"}

# 物种词表：只收原文出现的写法，角色不明时不猜底物/产物
SPECIES_TOKEN = [
    ("FFA", r"fffa|furfuryl alcohol"),
    ("FA", r"\bfa\b|furfural"),
    ("THFA", r"thfa|tetrahydrofurfuryl"),
    ("2-propanol", r"2[\s\-]?propanol|isopropanol"),
    ("H2", r"\bh2\b(?![a-z])|(?<![a-z])hydrogen(?!ation|ase)"),
    ("O2", r"\bo2\b(?![a-z])|oxygen"),
    ("dodecane", r"dodecane"),
    ("NiO", r"\bnio\b(?![a-z])"),
    ("CeO2", r"\bceno2\b"),
    ("H2O", r"\bh2o\b|\bwater\b"),
    ("NaOH", r"\bnaoh\b"),
    ("toluene", r"toluene"),
]

NUM_UNIT_RE = re.compile(
    r"(-?\d+(?:\.\d+)?)\s*"
    r"(wt\s*%|mol\s*%|vol\s*%|°\s*C|kJ/mol|J/mol|mL/min|MPa|kPa|cm[^\dA-Za-z]{0,2}1|"
    r"hours?|minutes?|seconds?|cycles?|μmol|µmol|umol|mmol|mol|mg|bar|atm|Pa|days?|ratio|fold|"
    r"nm|Å|mV|eV|h[^\s\w]{0,2}1|K(?![A-Za-z])|°(?![CF])|%|A\b|h(?![A-Za-z])|s(?![A-Za-z])|V\b|min\b|g(?![A-Za-z])|ml)",
    re.I)

UNIT_CANON = {
    "bar": ("MPa", 0.1), "mpa": ("MPa", 1.0), "kpa": ("MPa", 0.001), "pa": ("MPa", 1e-6),
    "atm": ("MPa", 0.101325),
    "%": ("%", 1.0), "wt %": ("wt%", 1.0), "wt%": ("wt%", 1.0), "mol %": ("mol%", 1.0),
    "mol%": ("mol%", 1.0), "vol %": ("vol%", 1.0),
    "h": ("h", 1.0), "hr": ("h", 1.0), "hour": ("h", 1.0), "hours": ("h", 1.0),
    "min": ("h", 1.0 / 60), "minute": ("h", 1.0 / 60), "minutes": ("h", 1.0 / 60),
    "s": ("h", 1.0 / 3600), "second": ("h", 1.0 / 3600), "seconds": ("h", 1.0 / 3600),
    "mg": ("mg", 1.0), "g": ("mg", 1000.0), "kg": ("mg", 1e6),
    "mmol": ("mmol", 1.0), "μmol": ("mmol", 1e-3), "µmol": ("mmol", 1e-3), "umol": ("mmol", 1e-3),
    "ml": ("mL", 1.0), "ml/min": ("mL/min", 1.0),
    "ev": ("eV", 1.0), "kj/mol": ("kJ/mol", 1.0), "j/mol": ("kJ/mol", 1e-3),
    "nm": ("nm", 1.0), "cycle": ("cycles", 1.0), "cycles": ("cycles", 1.0),
    "h-1": ("h^-1", 1.0), "1/h": ("h^-1", 1.0), "min-1": ("min^-1", 1.0), "cm-1": ("cm^-1", 1.0),
}
# 能量单位等价换算（1 eV = 96.485 kJ/mol）：数值不同但物理量等价的不得记为冲突
ENERGY_EQUIV = {"ev": ("kJ/mol", 96.485), "kj/mol": ("eV", 1.0 / 96.485)}

TEMP_UNITS = {"°c": "C", "°": "C", "k": "K"}


def ukey(unit: str) -> str:
    t = flat(unit).lower().replace("–", "-").replace("—", "-")
    t = t.replace("⁻", "-").replace("¹", "1").replace("²", "2").replace("·", ".")
    return t.strip().rstrip(".")


def canon_value(value, unit):
    """返回 (数值, 单位, 换算规则)。不做安全换算时原样保留并标 NO_CONVERSION。"""
    try:
        v = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None, None, "VALUE_NOT_NUMERIC"
    k = ukey(unit)
    if k in TEMP_UNITS:                       # 温度是偏移换算，单独处理
        return (v, "°C", "R-U1:temperature-as-stated") if k == "°c" else (round(v - 273.15, 2), "°C",
                                                                          "R-U1:K->C")
    if k in UNIT_CANON:
        cu, f = UNIT_CANON[k]
        return (round(v * f, 6), cu, "R-U2:factor-table")
    return (v, ukey(unit) or None, "NO_CONVERSION")


def extract_values(text: str) -> list:
    out = []
    for mo in NUM_UNIT_RE.finditer(flat(text)):
        out.append({"value": mo.group(1), "unit": flat(mo.group(2)), "token": flat(mo.group(0))})
    return out


def species_of(text: str) -> list:
    low = flat(text).lower()
    hits = [name for name, pat in SPECIES_TOKEN if re.search(pat, low)]
    if "fa" in hits and ("ffa" in hits or "thfa" in hits):
        # 子串风险自检：只保留整词命中的写法（SPECIES_TOKEN 已用词边界，此处记录在场集合）
        pass
    return sorted(set(hits))


def roles_of(text: str) -> tuple:
    """只在原文用介词短语点明角色时才落底物/产物，否则返回 (None, None)。"""
    t = flat(text)
    sub = pro = None
    for mo in re.finditer(r"(?:hydrogenation|conversion|reduction|reaction|oxidation|use|using)\s+of\s+"
                          r"([A-Za-z0-9\-]+)", t, re.I):
        tok = mo.group(1)
        for name, pat in SPECIES_TOKEN:
            if re.fullmatch(pat, tok, re.I):
                sub = sub or name
    for mo in re.finditer(r"(?:selectivity|yield|formation|production)\s+(?:to|of)\s+([A-Za-z0-9\-]+)",
                          t, re.I):
        tok = mo.group(1)
        for name, pat in SPECIES_TOKEN:
            if re.fullmatch(pat, tok, re.I):
                pro = pro or name
    for mo in re.finditer(r"\b([A-Za-z0-9\-]+)\s+(conversion|converted|selectivity|selective|yield)\b",
                          t, re.I):
        tok, noun = mo.group(1), mo.group(2).lower()
        for name, pat in SPECIES_TOKEN:
            if re.fullmatch(pat, tok, re.I):
                if noun.startswith("conv"):
                    sub = sub or name
                else:                       # "THFA selectivity" = 对 THFA 的选择性 → THFA 是产物
                    pro = pro or name
    return sub, pro


def parse_conditions(text: str) -> dict:
    t = flat(text)
    dims = {}
    temps, pressures, times = [], [], []
    for mo in NUM_UNIT_RE.finditer(t):
        v, u = mo.group(1), ukey(mo.group(2))
        if u in TEMP_UNITS:
            cv, cu, _ = canon_value(v, u)
            if cu == "°C":
                temps.append(round(cv, 2))
        elif u in ("bar", "mpa", "kpa", "pa", "atm"):
            cv, cu, _ = canon_value(v, u)
            pressures.append(round(cv, 4))
        elif u in ("h", "hr", "hour", "hours", "min", "minute", "minutes", "s", "second", "seconds"):
            cv, cu, _ = canon_value(v, u)
            times.append(round(cv, 4))
    low = t.lower()
    atm = None
    for tok, name in (("h2", "H2"), ("air", "air"), ("n2", "N2"), ("ar", "Ar"), ("o2", "O2"),
                      ("vacuum", "vacuum"), ("static", "static")):
        if re.search(rf"(?<![a-z]){re.escape(tok)}(?![a-z])", low):
            atm = atm or name
    if temps:
        dims["T_C"] = sorted(set(temps))
    if pressures:
        dims["P_MPa"] = sorted(set(pressures))
    if times:
        dims["t_h"] = sorted(set(times))
    if atm:
        dims["atm"] = atm
    sp = species_of(t)
    if sp:
        dims["species"] = sp
    return dims


def cond_signature(dims: dict) -> str:
    if not dims:
        return "NO_PARSED_CONDITION"
    return ";".join(f"{k}={'/'.join(str(x) for x in v) if isinstance(v, list) else v}"
                    for k, v in sorted(dims.items()))


def norm_metric(text: str) -> str:
    t = flat(text).lower()
    # 词边界必须钉住：不锚定时 'ca' 会切进 co-localization / vacancies 这类单词内部
    t = re.sub(r"\bthe\b|\ban?\b|\bapproximately\b|\bapprox\.?\b|\babout\b|\bca\.?\b", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" .,;:")
    return t


METRIC_PATTERNS = [
    ("conversion", r"conversion|converted"),
    ("selectivity", r"selectivity|selective"),
    ("yield", r"\byield"),
    ("TOF", r"\btof\b|turnover[\s\-]frequency"),
    ("TON", r"\bton\b|turnover[\s\-]number"),
    ("activation_energy", r"activation energy"),
    ("loading", r"loading|loaded"),
    ("dispersion", r"dispersion"),
    ("particle_size", r"particle size|crystallite size|grain size|nanoparticle size"),
    ("lattice_constant", r"(?:lattice|cell)\s*(?:constant|parameter)"),
    ("binding_energy_shift", r"shift"),
    ("ratio", r"ratio"),
    ("heating_rate", r"heating rate"),
    ("temperature", r"temperature|calcination temp|reduction temp"),
    ("pressure", r"pressure"),
    ("duration", r"duration|\btime\b"),
    ("mass", r"\bmass\b"),
    ("amount", r"\bamount\b"),
    ("concentration", r"concentration"),
    ("stability", r"stabilit"),
    ("cycles", r"cycle"),
    ("surface_area", r"surface area|\bbet\b"),
    ("band_gap", r"band gap"),
    ("binding_energy", r"binding energy"),
    ("wavenumber", r"cm[^\dA-Za-z]{0,2}1|raman (?:band|peak|mode)"),
    ("diffraction_angle", r"diffraction|reflection|2\s*θ|2theta"),
    ("rate", r"\brate\b"),
]


def metric_canonical(raw: str) -> tuple:
    """指标规范化只按原文出现的说法归类，不同指标不得混为一谈。"""
    t = norm_metric(raw)
    hits = [name for name, pat in METRIC_PATTERNS if re.search(pat, t)]
    if len(set(hits)) == 1:
        return hits[0], "R-F1:single-pattern"
    if len(set(hits)) > 1:
        return "/".join(sorted(set(hits))), "R-F2:multiple-pattern-kept-verbatim"
    return t or "NO_METRIC_PHRASE", "R-F3:no-pattern-verbatim"


def dim_val_txt(dims: dict, key: str) -> str:
    v = (dims or {}).get(key)
    if isinstance(v, (list, tuple, set)):
        return "/".join(str(x) for x in sorted(v, key=str))
    return "" if v is None else str(v)


def dims_conflict(d1: dict, d2: dict) -> list:
    """两边都写明、但取值不同的条件维度 —— 这是「不同实验条件」的可执行定义。"""
    return [k for k in set(d1 or {}) & set(d2 or {}) if dim_val_txt(d1, k) != dim_val_txt(d2, k)]


def fact_values_equal(f1: dict, f2: dict) -> bool:
    """按物理量比较，不按书写单位：换算后相等即视为同一数值（40 bar ≡ 4 MPa）。"""
    v1, u1 = f1["value_norm"], f1["unit_norm"]
    v2, u2 = f2["value_norm"], f2["unit_norm"]
    if ukey(u1) == ukey(u2):
        return round(float(v1), 6) == round(float(v2), 6)
    for a, b in ((f1, f2), (f2, f1)):
        ua = ukey(a["unit_norm"])
        if ua in ENERGY_EQUIV and ukey(b["unit_norm"]) == ENERGY_EQUIV[ua][0]:
            if round(float(a["value_norm"]) * ENERGY_EQUIV[ua][1], 2) == \
                    round(float(b["value_norm"]), 2):
                return True
    return False


def expected_conflict_cliques(facts: list) -> list:
    """同前提下（条件维度互不矛盾）出现 >1 个换算后数值的分组 —— 必须进冲突表。"""
    buckets = collections.defaultdict(list)
    for f in facts:
        if f["value_norm"] is None or not f["sample_id"]:
            continue
        buckets[(f["sample_id"], f["metric_canonical"], f["substrate"], f["product"])].append(f)
    out = []
    for key, fs in sorted(buckets.items(), key=lambda kv: str(kv[0])):
        if len(fs) < 2:
            continue
        cliques = []
        for f in fs:
            for cl in cliques:
                if all(not dims_conflict(g["cond_cmp_union"], f["cond_cmp_union"]) for g in cl):
                    cl.append(f)
                    break
            else:
                cliques.append([f])
        for cl in cliques:
            if len(cl) < 2:
                continue
            if len({(round(float(x["value_norm"]), 6), ukey(x["unit_norm"])) for x in cl}) < 2:
                continue
            if all(fact_values_equal(cl[0], x) for x in cl[1:]):
                continue
            out.append((key, cl))
    return out


def gate_cross_condition_merge(facts: list) -> list:
    """被并成一条事实的多个来源，不得在同一条件维度上写明不同取值。"""
    bad = []
    for f in facts:
        srcs = f["sources"]
        if len(srcs) < 2:
            continue
        for i, x in enumerate(srcs):
            for y in srcs[i + 1:]:
                c = dims_conflict(x["cond_dims"], y["cond_dims"])
                if c:
                    bad.append({"fact_id": f["fact_id"], "pair": [x["row_uid"], y["row_uid"]],
                                "conflicting_dims": c})
    return bad


def gate_conflict_not_registered(facts: list, conflicts: list) -> list:
    """从事实面独立重算应登记的冲突组，与冲突表逐组比对（不信任生产者）。"""
    got = {tuple(sorted(c["fact_ids"].split(","))) for c in conflicts}
    miss = []
    for key, cl in expected_conflict_cliques(facts):
        if tuple(sorted(f["fact_id"] for f in cl)) not in got:
            miss.append({"bucket": str(key), "fact_ids": [f["fact_id"] for f in cl]})
    return miss


def gate_fact_input_not_conserved(fact_rows: list, items: list, atoms: list, facts: list) -> dict:
    """输入面每一行/每一条必须落成一个原子，且每个原子恰好落进一条事实。"""
    atom_uids = {a["row_uid"] for a in atoms}
    fact_row_uids = [x for f in facts for x in f["row_uids"]]
    fact_item_ids = {x for f in facts for x in f["item_ids"]}
    return {
        "missing_fact_rows": [r["row_uid"] for r in fact_rows if r["row_uid"] not in atom_uids],
        "missing_items": [it["item_id"] for it in items
                          if it["item_id"] not in atom_uids
                          and it["item_id"] not in fact_item_ids],
        "orphan_atoms": sorted(atom_uids - set(fact_row_uids)),
        "duplicated_atoms": [u for u, n in collections.Counter(fact_row_uids).items() if n > 1],
    }


def gate_cross_sample_merge(facts: list) -> list:
    """一条规范化事实不得横跨两个样品身份。"""
    return [f["fact_id"] for f in facts if len(f["distinct_sample_ids"]) > 1]


def gate_raw_value_unit_loss(facts: list) -> list:
    """换算后数值必须在同一行携带原始数值写法与候选 token。"""
    return [f["fact_id"] for f in facts if f["value_norm"] is not None
            and not (f["value_raw"] and f["value_candidates"])]


def gate_source_surface_empty(facts: list) -> list:
    """每个来源行必须保留原文写法，否则逐条回溯断链。"""
    return [f["fact_id"] for f in facts if any(not flat(s["surface"]) for s in f["sources"])]


def gate_merge_label_clobbered(facts: list) -> list:
    """merge_status 必须与来源数一致：冲突登记只加 conflict_state，不得覆盖合并标签
    （覆盖会让按 merge_status 统计的归并数少于真实归并组数）。"""
    bad = []
    for f in facts:
        merged = f["source_count"] > 1
        if merged and not f["merge_status"].startswith("MERGED"):
            bad.append({"fact_id": f["fact_id"], "source_count": f["source_count"],
                        "merge_status": f["merge_status"],
                        "conflict_state": f.get("conflict_state", ""),
                        "issue": "多来源事实的合并标签缺失"})
        if not merged and f["merge_status"].startswith("MERGED"):
            bad.append({"fact_id": f["fact_id"], "source_count": f["source_count"],
                        "merge_status": f["merge_status"], "conflict_state": "",
                        "issue": "单来源事实被标成合并"})
    return bad


def run_gate_selftest_p02a(fact_rows: list, items: list, atoms: list,
                           facts: list, conflicts: list) -> list:
    """旧形状落红对照：证明七道 P02A 闸门不是恒绿。只改内存副本，不写回任何产物。"""
    rows = []

    def record(gate, clean, red, note):
        rows.append({"gate": gate, "clean_shape_fires": clean, "old_shape_fires": red,
                     "mutation": note, "mutation_source": f"{SRC_TAG}_FACTS",
                     "verdict": "PASS（旧形状落红）" if (red and not clean) else "FAIL（闸门未落红）"})

    def na(gate, why):
        rows.append({"gate": gate, "old_shape_fires": None,
                     "verdict": f"NOT_EXERCISABLE（{why}）"})

    # 1) FACT_INPUT_NOT_CONSERVED：归并时覆盖掉一条来源行（修复前的替换口径）
    cons_clean = any(gate_fact_input_not_conserved(fact_rows, items, atoms, facts).values())
    merged = [f for f in facts if f["source_count"] > 1]
    if merged:
        keep_id = merged[0]["fact_id"]
        mutated = [f for f in facts if f["fact_id"] != keep_id]
        drop = copy.deepcopy(merged[0])
        drop["row_uids"] = drop["row_uids"][:1]
        drop["sources"] = drop["sources"][:1]
        drop["source_count"] = 1
        mutated.append(drop)
        record("FACT_INPUT_NOT_CONSERVED", cons_clean,
               any(gate_fact_input_not_conserved(fact_rows, items, atoms, mutated).values()),
               f"把事实 `{keep_id}` 的 {merged[0]['source_count']} 条来源行截成 1 条（丢弃 "
               f"`{flat(merged[0]['row_uids'][1])[:48]}`）")
    else:
        na("FACT_INPUT_NOT_CONSERVED", "无多来源事实可截行")

    # 2) CROSS_SAMPLE_MERGE：把两个样品身份的同一指标并成一条事实
    cross_sample = None
    for i, x in enumerate(facts):
        for y in facts[i + 1:]:
            if x["sample_id"] and y["sample_id"] and x["sample_id"] != y["sample_id"] \
                    and x["metric_canonical"] == y["metric_canonical"] \
                    and x["metric_canonical"] != "NO_METRIC_PHRASE":
                cross_sample = (x, y)
                break
        if cross_sample:
            break
    if cross_sample:
        x, y = cross_sample
        m = copy.deepcopy(x)
        m["sources"] = x["sources"] + y["sources"]
        m["distinct_sample_ids"] = sorted({s["sample_id"] for s in m["sources"] if s["sample_id"]})
        record("CROSS_SAMPLE_MERGE", bool(gate_cross_sample_merge(facts)),
               bool(gate_cross_sample_merge(facts + [m])),
               f"把 `{x['sample_name']}` 与 `{y['sample_name']}` 的同名指标 `{x['metric_canonical']}` "
               "并成一条事实")
    else:
        na("CROSS_SAMPLE_MERGE", "找不到跨样品的同名指标事实对")

    # 3) CROSS_CONDITION_MERGE：把写明不同反应条件的两条并成一条
    cross_cond = None
    for i, x in enumerate(facts):
        for y in facts[i + 1:]:
            if x["sample_id"] and x["sample_id"] == y["sample_id"] \
                    and dims_conflict(x["cond_dims"], y["cond_dims"]):
                cross_cond = (x, y)
                break
        if cross_cond:
            break
    if cross_cond:
        x, y = cross_cond
        m = copy.deepcopy(x)
        m["sources"] = x["sources"] + y["sources"]
        dims = dims_conflict(x["cond_dims"], y["cond_dims"])
        record("CROSS_CONDITION_MERGE", bool(gate_cross_condition_merge(facts)),
               bool(gate_cross_condition_merge(facts + [m])),
               f"把 `{x['fact_id']}` 与 `{y['fact_id']}` 并成一条（矛盾维度 {dims}："
               f"{[dim_val_txt(x['cond_dims'], k) for k in dims]} vs "
               f"{[dim_val_txt(y['cond_dims'], k) for k in dims]}）")
    else:
        na("CROSS_CONDITION_MERGE", "找不到写明矛盾条件的同身份事实对")

    # 4) RAW_VALUE_UNIT_LOSS：换算后只留标准化数值，删掉原始写法
    with_val = [f for f in facts if f["value_norm"] is not None]
    if with_val:
        f0 = with_val[0]
        m = copy.deepcopy(f0)
        m["value_raw"] = None
        m["value_candidates"] = []
        record("RAW_VALUE_UNIT_LOSS", bool(gate_raw_value_unit_loss(facts)),
               bool(gate_raw_value_unit_loss([m] + [f for f in facts if f is not m])),
               f"把 `{f0['fact_id']}` 的原始写法 `{flat(f0['value_raw'])}`/候选 token 删掉，只留换算值")
    else:
        na("RAW_VALUE_UNIT_LOSS", "无带数值的事实")

    # 5) CONFLICT_NOT_REGISTERED：同前提分歧漏登记（修复前的冲突表）
    if conflicts:
        dropped = conflicts[1:]
        record("CONFLICT_NOT_REGISTERED", bool(gate_conflict_not_registered(facts, conflicts)),
               bool(gate_conflict_not_registered(facts, dropped)),
               f"从冲突表删掉 `{conflicts[0]['conflict_id']}`（"
               f"`{conflicts[0]['fact_ids']}`）后重算")
    else:
        na("CONFLICT_NOT_REGISTERED", "本轮无同前提冲突组可删")

    # 6) SOURCE_SURFACE_EMPTY：来源行原文写法置空
    if facts and facts[0]["sources"]:
        f0 = facts[0]
        m = copy.deepcopy(f0)
        m["sources"] = [dict(s, surface="") for s in f0["sources"]]
        record("SOURCE_SURFACE_EMPTY", bool(gate_source_surface_empty(facts)),
               bool(gate_source_surface_empty([m] + [f for f in facts if f is not m])),
               f"把 `{f0['fact_id']}` 的来源行原文写法 `{flat(f0['sources'][0]['surface'])[:40]}` 置空")
    else:
        na("SOURCE_SURFACE_EMPTY", "无来源行可置空")

    # 7) MERGE_LABEL_CLOBBERED：冲突登记时覆盖合并标签（修复前的写法）
    tgt = next((f for f in facts if f["source_count"] > 1 and f.get("conflict_group")), None)
    if tgt is None:
        tgt = next((f for f in facts if f["source_count"] > 1), None)
    if tgt:
        m = copy.deepcopy(tgt)
        m["merge_status"] = "CONFLICT_MEMBER_KEPT_SEPARATE"
        record("MERGE_LABEL_CLOBBERED", bool(gate_merge_label_clobbered(facts)),
               bool(gate_merge_label_clobbered([m] + [f for f in facts if f is not m])),
               f"把 `{tgt['fact_id']}`（{tgt['source_count']} 来源合并"
               f"{'，且在冲突组 ' + str(tgt.get('conflict_group')) if tgt.get('conflict_group') else ''}）"
               "的 merge_status 覆盖成冲突标签，使按标签统计的归并数少于真实归并组数")
    else:
        na("MERGE_LABEL_CLOBBERED", "无多来源事实可覆盖标签")
    return rows


def run_p02a(c: Inputs, p01: dict) -> dict:
    raw_entities, gaudit = EF.build_entities(c.records)
    ent_rows = {u for e in raw_entities for u in e["member_record_row_uids"]}
    skipped_uids = {x["row_uid"] for x in gaudit["unclassified_rows"]}
    fact_rows = [r for r in c.records
                 if r["row_uid"] not in ent_rows and r["row_uid"] not in skipped_uids]

    # ---- 样品身份解析：只用 P01 里已经成立的单一样品身份
    label_to_canonical = {}
    for m in p01["mapping"]:
        if m["mapping_kind"] == "ITEM_LABEL_TO_CANONICAL" and m["canonical_id"]:
            label_to_canonical[EF.surf_key(m["raw_surface"])] = m["canonical_id"]
    ent_by_id = {e["canonical_id"]: e for e in p01["entities"]}
    identity_names = []          # (匹配用正则, canonical_id)
    for e in p01["entities"]:
        if e["canonical_layer"] != "SAMPLE" or not e["is_sample_identity"]:
            continue
        names = {e["canonical_name"]} | set(e.get("member_surface_forms") or []) | set(
            e.get("alias_names") or [])
        for n in names:
            n = flat(n)
            if len(n) >= 3:
                pat = re.escape(n).replace(r"\ ", r"\s+")
                identity_names.append((re.compile(rf"(?<![A-Za-z0-9\-]){pat}(?![A-Za-z0-9\-])", re.I),
                                       e["canonical_id"]))
    # 记录行 → 规范化实体（事实挂在实体层记录上时用它回溯）
    uid_to_entity = {u: e["canonical_id"] for e in p01["entities"] for u in e["member_row_uids"]}
    # 条目 → 阶段记录
    rec_by_id = {}
    for r in c.records:
        rec_by_id.setdefault(r["record_id"], r)

    atoms = []

    def add_atom(**kw):
        kw.setdefault("value_candidates", [])
        atoms.append(kw)

    # ---- 1) A 面：235 条严格层事实记录
    for r in fact_rows:
        f = r.get("fields") or {}
        kind = FACT_KIND_BY_TYPE.get(r["record_type"], "OBSERVATION")
        metric_raw = (f.get("quantity_type") or f.get("property_ref") or f.get("feature_label")
                      or f.get("feature_kind") or r.get("canonical_label") or r["surface_form"])
        if isinstance(metric_raw, dict):
            metric_raw = metric_raw.get("term_id") or metric_raw.get("registry_id") or r["surface_form"]
        raw_val = f.get("normalized_value") if f.get("normalized_value") not in (None, "") \
            else f.get("raw_value")
        raw_unit = f.get("normalized_unit") or f.get("raw_unit")
        cand = []
        if raw_val not in (None, ""):
            cand = [{"value": raw_val, "unit": raw_unit or "", "token": f"{raw_val} {raw_unit or ''}".strip(),
                     "where": "explicit_field"}]
        else:
            text = " ; ".join(x for x in [r["surface_form"], f.get("basis"), f.get("raw_condition_text"),
                                          f.get("claim_text"), f.get("raw_text")] if x)
            cand = [dict(x, where="text_regex") for x in extract_values(text)]
        eids, elems = c.anchors_of([r["row_uid"]])
        cond_text = " ; ".join(x for x in [f.get("raw_condition_text"), f.get("basis"),
                                           f.get("temperature"), f.get("pressure"),
                                           f.get("atmosphere"), f.get("flow_or_contact_time"),
                                           f.get("feed_composition"), f.get("solvent"),
                                           f.get("other_conditions"), f.get("concentration"),
                                           r["surface_form"]] if x)
        dims = parse_conditions(cond_text)
        sub, pro = roles_of(" ; ".join(x for x in [r["surface_form"], metric_raw, cond_text] if x))
        add_atom(face="A:严格层事实记录", row_uid=r["row_uid"], record_id=r["record_id"],
                 record_type=r["record_type"], fact_kind=kind, document_id=r["document_id"],
                 profile_id=r.get("profile_id"), surface=flat(r["surface_form"]),
                 metric_raw=flat(metric_raw), origin=r.get("origin"),
                 information_status=r.get("information_status"), lineage=r.get("lineage"),
                 value_candidates=cand, substrate=sub, product=pro,
                 species_mentioned=species_of(cond_text),
                 condition_raw=flat(cond_text)[:300], condition_dims=dims,
                 condition_sig=cond_signature(dims),
                 evidence_ids=eids, element_ids=elems, pages=sorted({
                     a.get("page") for uid in [r["row_uid"]] for a in c.ev_by_row.get(uid, [])}),
                 locators=[a.get("locator") for uid in [r["row_uid"]] for a in c.ev_by_row.get(uid, [])],
                 linked_item_ids=[])

    # ---- 2) B 面：345 条全文档案条目
    uid_by_recid = {r["record_id"]: r["row_uid"] for r in c.records}
    atom_by_uid = {a["row_uid"]: a for a in atoms}
    for it in c.items:
        sr = it.get("strict_record_id")
        target = uid_by_recid.get(sr) if sr else None
        if target and target in atom_by_uid:
            atom_by_uid[target]["linked_item_ids"].append(it["item_id"])
            a = atom_by_uid[target]
            if it.get("condition") and not a["condition_dims"]:
                d = parse_conditions(it["condition"])
                if d:
                    a["condition_dims"] = d
                    a["condition_sig"] = cond_signature(d)
                    a["condition_raw"] = (a["condition_raw"] + " || " + flat(it["condition"]))[:300]
            continue
        if sr and sr in rec_by_id:
            r = rec_by_id[sr]
            if r["row_uid"] in ent_rows:
                ec = uid_to_entity.get(r["row_uid"])
            else:
                ec = None
            if ec:
                add_atom(face="B:全文条目→实体层记录", row_uid=it["item_id"], record_id=sr,
                         record_type="ENTITY_LAYER_LINK", fact_kind="ENTITY_LAYER_LINK",
                         document_id=it.get("document_id") or DOC, profile_id=it.get("profile_id"),
                         surface=flat(it.get("statement") or it.get("surface_form")),
                         metric_raw=flat(it.get("canonical_label") or it.get("surface_form")),
                         origin=it.get("origin"), information_status=it.get("verdict"),
                         lineage=["FULLTEXT_ITEM"], value_candidates=[],
                         substrate=None, product=None, species_mentioned=[],
                         condition_raw=flat(it.get("condition")), condition_dims={},
                         condition_sig="NO_PARSED_CONDITION",
                         evidence_ids=[], element_ids=[a["element_id"] for a in it.get("anchors") or []],
                         pages=sorted({a.get("page") for a in it.get("anchors") or []}),
                         locators=[a.get("locator") for a in it.get("anchors") or []],
                         linked_item_ids=[it["item_id"]], canonical_entity_ref=ec)
                continue
        kind = {"chain": "CHAIN_DEFERRED", "statement": "NARRATIVE_DEFERRED"}.get(
            it.get("kind"), "QUANTITY" if (it.get("value") and it.get("unit")) else "OBSERVATION")
        cand = []
        if it.get("value") not in (None, "") and it.get("unit"):
            cand = [{"value": it["value"], "unit": it["unit"],
                     "token": f"{it['value']} {it['unit']}", "where": "item_field"}]
        elif it.get("value") not in (None, ""):
            cand = [{"value": it["value"], "unit": "", "token": str(it["value"]), "where": "item_field"}]
        else:
            txt = " ; ".join(x for x in [it.get("statement"), it.get("surface_form"), it.get("condition"),
                                         it.get("basis")] if x)
            cand = [dict(x, where="text_regex") for x in extract_values(txt)]
        cond_text = " ; ".join(x for x in [it.get("condition"), it.get("basis")] if x)
        dims = parse_conditions(cond_text)
        lab = it.get("sample_label")
        cid = label_to_canonical.get(EF.surf_key(lab)) if lab else None
        add_atom(face="B:全文条目", row_uid=it["item_id"], record_id=it.get("strict_record_id") or it["item_id"],
                 record_type=f"ITEM:{it.get('kind')}", fact_kind=kind,
                 document_id=DOC, profile_id=it.get("profile_id"),
                 surface=flat(it.get("surface_form") or it.get("statement")),
                 metric_raw=flat(it.get("canonical_label") or it.get("surface_form")),
                 origin=it.get("origin"), information_status=it.get("verdict"),
                 lineage=[f"{PREFIX}_complete_knowledge"], value_candidates=cand,
                 substrate=None, product=None, species_mentioned=species_of(cond_text),
                 condition_raw=flat(cond_text)[:300], condition_dims=dims,
                 condition_sig=cond_signature(dims),
                 evidence_ids=[], element_ids=[a["element_id"] for a in it.get("anchors") or []],
                 pages=sorted({a.get("page") for a in it.get("anchors") or []}),
                 locators=[a.get("locator") for a in it.get("anchors") or []],
                 linked_item_ids=[it["item_id"]], item_sample_label=flat(lab),
                 item_sample_canonical=cid)

    # ---- 3) 数值与单位：多候选不猜，单候选才落值
    for a in atoms:
        mc, mrule = metric_canonical(a["metric_raw"])
        a["metric_canonical"], a["metric_rule"] = mc, mrule
        uniq = {(str(x["value"]), ukey(x["unit"])) for x in a["value_candidates"]}
        if len(uniq) == 1 and a["value_candidates"]:
            x = a["value_candidates"][0]
            vn, un, urule = canon_value(x["value"], x["unit"])
            a["value_raw"], a["unit_raw"] = str(x["value"]), x["unit"] or None
            a["value_norm"], a["unit_norm"], a["unit_rule"] = vn, un, urule
            a["value_status"] = "SINGLE_TOKEN" if x["where"] == "text_regex" else "EXPLICIT_FIELD"
        elif len(uniq) > 1:
            a["value_raw"] = a["unit_raw"] = a["value_norm"] = a["unit_norm"] = None
            a["unit_rule"] = "NO_SINGLE_VALUE"
            a["value_status"] = "MULTI_TOKEN_NOT_PICKED"
        else:
            a["value_raw"] = a["unit_raw"] = a["value_norm"] = a["unit_norm"] = None
            a["unit_rule"] = "NO_NUMERIC_TOKEN"
            a["value_status"] = "QUALITATIVE"

    # ---- 4) 样品身份归属
    for a in atoms:
        basis, note, cid = None, None, a.get("item_sample_canonical")
        if a["face"] == "B:全文条目":
            lab = a.get("item_sample_label")
            if cid:
                basis, note = "R-F4:item.sample_label 唯一命中 P01 规范化样品身份", \
                              f"标签「{lab}」→ {cid}"
            elif lab:
                basis = "R-F5:item.sample_label 非单一样品身份（标签集合/通用称谓）"
                note = f"标签「{lab}」在 P01 未成为样品身份，不猜测归属"
            else:
                basis = "R-F5:条目无 sample_label"
        if not cid:
            text = " ; ".join(x for x in [a["surface"], a["metric_raw"], a["condition_raw"]] if x)
            hits = sorted({i for rx, i in identity_names if rx.search(text)})
            if len(hits) == 1:
                cid, basis = hits[0], (basis or "R-F6:文本中唯一出现规范化样品名")
                note = (note or "") + f"；文本命中 {hits[0]}"
            elif len(hits) > 1:
                cid, basis = None, "R-F7:文本同时出现多个样品名 → 归属不确定，不选"
                note = (note or "") + f"；候选 {'/'.join(hits)}"
        a["sample_id"] = cid
        a["sample_basis"] = basis or "SAMPLE_UNRESOLVED"
        a["sample_note"] = note
        a["sample_name"] = ent_by_id[cid]["canonical_name"] if cid else None

    # ---- 4b) 条件比较面：把底物/产物/气氛从「条件」里摘出去
    #          否则「FA conversion」与「… 2 MPa H2」会被当成矛盾条件而无法汇总
    for a in atoms:
        d = dict(a["condition_dims"] or {})
        drop = {x.lower() for x in (a["substrate"], a["product"], d.get("atm")) if x}
        if "species" in d:
            keep = [s for s in d["species"] if str(s).lower() not in drop]
            if keep:
                d["species"] = sorted(keep)
            else:
                d.pop("species")
        a["cond_dims"] = d
        a["cond_sig"] = cond_signature(d)

    # ---- 5) 归并：按样品身份 / 指标 / 底物产物 / 条件 / 换算后数值匹配
    #         record_type 派生的 fact_kind 只是抽取通道，不进归并键
    groups = collections.defaultdict(list)
    for a in atoms:
        if a["fact_kind"] in MERGIBLE_KINDS and a["sample_id"] and a["value_norm"] is not None:
            groups[(a["sample_id"], a["metric_canonical"], a["substrate"],
                    a["product"], a["cond_sig"], a["value_norm"], a["unit_norm"])].append(a)
    consumed, facts = set(), []

    def new_id():
        return f"NRMF-{len(facts) + 1:04d}"

    def make_fact(members, merge_status, merge_note=None):
        fid = new_id()
        head = members[0]
        sample_ids = sorted({m["sample_id"] for m in members if m["sample_id"]})
        sigs = sorted({m["condition_sig"] for m in members})
        srcs = [{"face": m["face"], "row_uid": m["row_uid"], "record_id": m["record_id"],
                 "record_type": m["record_type"], "surface": m["surface"][:90],
                 "evidence_ids": m["evidence_ids"], "element_ids": m["element_ids"],
                 "linked_item_ids": m.get("linked_item_ids") or [],
                 "value_candidates": m["value_candidates"],
                 "sample_id": m["sample_id"], "condition_sig": m["condition_sig"],
                 "cond_sig": m["cond_sig"], "cond_dims": m["cond_dims"],
                 "condition_dims": m["condition_dims"], "value_norm": m["value_norm"],
                 "unit_norm": m["unit_norm"]} for m in members]
        union = collections.defaultdict(set)
        cmp_union = collections.defaultdict(set)
        for m in members:
            for k, v in (m["condition_dims"] or {}).items():
                union[k].add(dim_val_txt(m["condition_dims"], k))
            for k, v in (m["cond_dims"] or {}).items():
                cmp_union[k].add(dim_val_txt(m["cond_dims"], k))
        ev, elems = [], []
        for m in members:
            for x in m["evidence_ids"]:
                if x not in ev:
                    ev.append(x)
            for x in m["element_ids"]:
                if x not in elems:
                    elems.append(x)
        return {"fact_id": fid, "fact_kind": head["fact_kind"], "merge_status": merge_status,
                "source_fact_kinds": sorted({m["fact_kind"] for m in members}),
                "source_record_types": sorted({m["record_type"] for m in members}),
                "merge_note": merge_note,
                "metric_raw": head["metric_raw"], "metric_canonical": head["metric_canonical"],
                "metric_rule": head["metric_rule"],
                "sample_id": head["sample_id"], "sample_name": head["sample_name"],
                "sample_basis": head["sample_basis"], "sample_note": head["sample_note"],
                "substrate": head["substrate"], "product": head["product"],
                "species_mentioned": head["species_mentioned"],
                "value_raw": head["value_raw"], "unit_raw": head["unit_raw"],
                "value_norm": head["value_norm"], "unit_norm": head["unit_norm"],
                "unit_rule": head["unit_rule"], "value_status": head["value_status"],
                "value_candidates": head["value_candidates"],
                "condition_raw": head["condition_raw"], "condition_dims": head["condition_dims"],
                "condition_sig": head["condition_sig"],
                "cond_dims": head["cond_dims"], "cond_sig": head["cond_sig"],
                "condition_dims_union": {k: sorted(v) for k, v in sorted(union.items())},
                "cond_cmp_union": {k: sorted(v) for k, v in sorted(cmp_union.items())},
                "distinct_sample_ids": sample_ids, "distinct_condition_sigs": sigs,
                "source_count": len(members), "sources": srcs,
                "record_ids": [m["record_id"] for m in members],
                "row_uids": [m["row_uid"] for m in members],
                "item_ids": sorted({x for m in members for x in (m.get("linked_item_ids") or [])}),
                "evidence_ids": ev, "evidence_element_ids": elems,
                "pages": sorted({p for m in members for p in m["pages"] if p is not None}),
                "origin": head["origin"], "information_status": head["information_status"],
                "lineage": head["lineage"], "profile_id": head["profile_id"],
                "conflict_group": None, "conflict_state": "",
                "rule_ids": [head["metric_rule"], head["sample_basis"], head["unit_rule"]]}

    tier_stats = collections.Counter()
    # 5a R-F8a：条件签名逐字一致
    for k, ms in groups.items():
        if len(ms) < 2:
            continue
        consumed.update(m["row_uid"] for m in ms)
        tier_stats["MERGED_SAME_FACT"] += 1
        tier_stats["MERGED_SAME_FACT_rows"] += len(ms)
        facts.append(make_fact(ms, "MERGED_SAME_FACT",
                               f"R-F8a:条件签名逐字一致（{k[4][:120]}）"))

    # 5b R-F8b：条件互补且互相不矛盾（同一实验的不同完备程度）
    loose = collections.defaultdict(list)
    for a in atoms:
        if a["row_uid"] in consumed:
            continue
        if a["fact_kind"] not in MERGIBLE_KINDS or not a["sample_id"] or a["value_norm"] is None:
            continue
        loose[(a["sample_id"], a["metric_canonical"], a["substrate"], a["product"],
               a["value_norm"], a["unit_norm"])].append(a)
    for k, ms in loose.items():
        if len(ms) < 2:
            continue
        pair_conflict = [(x["row_uid"], y["row_uid"], dims_conflict(x["cond_dims"],
                                                                    y["cond_dims"]))
                         for i, x in enumerate(ms) for y in ms[i + 1:]]
        bad = [p for p in pair_conflict if p[2]]
        overlap = any(set(x["cond_dims"]) & set(y["cond_dims"])
                      for i, x in enumerate(ms) for y in ms[i + 1:])
        if bad:
            tier_stats["KEPT_SEPARATE_CONDITION_CONFLICT_groups"] += 1
            continue
        strength = "STRONG_SHARED_DIM" if overlap else "WEAK_NO_SHARED_DIM"
        consumed.update(m["row_uid"] for m in ms)
        tier_stats["MERGED_COMPLEMENTARY_CONDITIONS"] += 1
        tier_stats["MERGED_COMPLEMENTARY_CONDITIONS_rows"] += len(ms)
        tier_stats[f"premise_{strength}"] += 1
        facts.append(make_fact(ms, "MERGED_COMPLEMENTARY_CONDITIONS",
                               "R-F8b:同一样品身份/指标/底物产物/数值单位，各来源写明的条件维度互不矛盾；"
                               "合并后条件取并集，逐条原始写法保留在 sources。"
                               "前提强度 " + strength +
                               ("（一方未写明可比较条件，汇总仅依据身份+指标+数值，请专家复核）"
                                if not overlap else "")))
    # 5c 未并条目单条保留
    for a in atoms:
        if a["row_uid"] in consumed:
            continue
        if a["fact_kind"] in MERGIBLE_KINDS and a["sample_id"] and a["value_norm"] is not None:
            facts.append(make_fact([a], "SINGLE_SOURCE_VALUE"))
        else:
            facts.append(make_fact([a], "SINGLE_SOURCE"))

    # ---- 6) 冲突登记：先比前提，再比数值
    #         同一前提 = 身份/指标/底物产物一致，且各来源写明的条件维度互不矛盾
    #         前提真的不同（同一维度写明而取值不同）属不同实验，不得记冲突
    buckets = collections.defaultdict(list)
    for f in facts:
        if f["value_norm"] is None or not f["sample_id"]:
            continue
        buckets[(f["sample_id"], f["metric_canonical"], f["substrate"], f["product"])].append(f)
    diff_premise_pairs = sum(
        1 for fs in buckets.values() for i, x in enumerate(fs) for y in fs[i + 1:]
        if dims_conflict(x["cond_cmp_union"], y["cond_cmp_union"]))
    conflicts = []
    for gid, (key, cl) in enumerate(expected_conflict_cliques(facts), start=1):
        g = f"CONF-{gid:03d}"
        for f in cl:
            f["conflict_group"] = g
            # 只加标，不覆盖 merge_status：某条事实可以既是「两来源合并」又「与其他条构成数值冲突」
            f["conflict_state"] = "IN_UNRESOLVED_VALUE_CONFLICT"
        vals = sorted({(f["value_norm"], f["unit_norm"]) for f in cl})
        checks = []
        for i in range(len(cl)):
            for j in range(i + 1, len(cl)):
                a, b = cl[i], cl[j]
                checks.append({
                    "pair": [f"{a['value_norm']} {a['unit_norm']}",
                             f"{b['value_norm']} {b['unit_norm']}"],
                    "fact_ids": [a["fact_id"], b["fact_id"]],
                    "same_unit": ukey(a["unit_norm"]) == ukey(b["unit_norm"]),
                    "equal_after_conversion": fact_values_equal(a, b),
                    "conflicting_condition_dims": dims_conflict(a["cond_cmp_union"],
                                                                b["cond_cmp_union"])})
        both_bare = all(not f["cond_cmp_union"] for f in cl)
        shared_dim = any(set(a["cond_cmp_union"]) & set(b["cond_cmp_union"])
                         for i, a in enumerate(cl) for b in cl[i + 1:])
        strength = "STRONG_SHARED_DIM" if shared_dim else "WEAK_NO_SHARED_DIM"
        conflicts.append({
            "conflict_id": g, "sample_id": key[0], "sample_name": cl[0]["sample_name"],
            "metric_canonical": key[1], "substrate": key[2], "product": key[3],
            "premise_strength": strength,
            "premise": ("两来源均未写明可解析条件 → 前提同一性仅依据样品身份+指标+数值单位，"
                        "待专家确认" if both_bare else
                        "各来源写明的条件维度互不矛盾（取并集一致）"),
            "premise_basis": "NO_PARSED_CONDITION" if both_bare else "NON_CONTRADICTORY_DIMS",
            "condition_sigs": " | ".join(sorted({f["condition_sig"] for f in cl})),
            "distinct_values": " | ".join(f"{v} {u}" for v, u in vals),
            "fact_ids": ",".join(f["fact_id"] for f in cl),
            "row_uids": ",".join(x for f in cl for x in f["row_uids"]),
            "value_pair_checks": json.dumps(checks, ensure_ascii=False),
            "handling": "数值分别保留、不合并；差异交由专家按原文语境裁定",
        })

    # ---- 7) 映射表
    mapping = []
    for f in facts:
        for s in f["sources"]:
            mapping.append({
                "fact_id": f["fact_id"], "fact_kind": f["fact_kind"], "face": s["face"],
                "row_uid": s["row_uid"], "record_id": s["record_id"], "record_type": s["record_type"],
                "surface": s["surface"], "metric_canonical": f["metric_canonical"],
                "sample_id": f["sample_id"] or "", "sample_basis": f["sample_basis"],
                "condition_sig": s["condition_sig"],
                "value_norm": "" if f["value_norm"] is None else f["value_norm"],
                "unit_norm": f["unit_norm"] or "", "value_raw": f["value_raw"] or "",
                "unit_raw": f["unit_raw"] or "", "value_status": f["value_status"],
                "merge_status": f["merge_status"], "conflict_group": f["conflict_group"] or "",
                "conflict_state": f.get("conflict_state", ""),
                "evidence_ids": ",".join(s["evidence_ids"]),
                "evidence_element_ids": ",".join(s["element_ids"]),
                "linked_item_ids": ",".join(s["linked_item_ids"]),
                "pages": ",".join(str(p) for p in f["pages"]),
            })
    for it in c.items:
        hit = [f for f in facts if it["item_id"] in f["item_ids"]]
        if hit:
            continue
        direct = [f for f in facts if it["item_id"] in (f.get("row_uid") or "")]
        if direct:
            continue
        mapping.append({"fact_id": "", "fact_kind": "ITEM_NOT_CONSUMED", "face": "B:P03.1条目",
                        "row_uid": it["item_id"], "record_id": it.get("strict_record_id") or "",
                        "record_type": f"ITEM:{it.get('kind')}",
                        "surface": flat(it.get("statement") or it.get("surface_form"))[:90],
                        "metric_canonical": "", "sample_id": "", "sample_basis": "",
                        "condition_sig": "", "value_norm": "", "unit_norm": "", "value_raw": "",
                        "unit_raw": "", "value_status": "", "merge_status": "NOT_FACT_LAYER",
                        "conflict_group": "", "evidence_ids": "",
                        "evidence_element_ids": ",".join(a["element_id"] for a in it.get("anchors") or []),
                        "linked_item_ids": it["item_id"], "pages": ""})

    # ---- 8) 闸门（与自检台共用同一实现）
    gates, detail = [], {}
    cons = gate_fact_input_not_conserved(fact_rows, c.items, atoms, facts)
    if any(cons.values()):
        gates.append(f"FACT_INPUT_NOT_CONSERVED: 未成原子的记录 {len(cons['missing_fact_rows'])} 条 / "
                     f"未成原子的条目 {len(cons['missing_items'])} 条 / "
                     f"未落事实的原子 {len(cons['orphan_atoms'])} 条 / "
                     f"重复落事实的原子 {len(cons['duplicated_atoms'])} 条")
    detail["FACT_INPUT_NOT_CONSERVED"] = {
        "missing_fact_rows": cons["missing_fact_rows"][:10],
        "n_missing_fact_rows": len(cons["missing_fact_rows"]),
        "missing_items": cons["missing_items"][:10],
        "n_missing_items": len(cons["missing_items"]),
        "orphan_atoms": cons["orphan_atoms"][:10],
        "duplicated_atoms": cons["duplicated_atoms"][:10]}
    cross_sample = gate_cross_sample_merge(facts)
    detail["CROSS_SAMPLE_MERGE"] = cross_sample
    if cross_sample:
        gates.append(f"CROSS_SAMPLE_MERGE: {cross_sample}")
    cross_cond = gate_cross_condition_merge(facts)
    detail["CROSS_CONDITION_MERGE"] = cross_cond
    if cross_cond:
        gates.append(f"CROSS_CONDITION_MERGE: {[x['fact_id'] for x in cross_cond]}")
    lost_raw = gate_raw_value_unit_loss(facts)
    detail["RAW_VALUE_UNIT_LOSS"] = lost_raw
    if lost_raw:
        gates.append(f"RAW_VALUE_UNIT_LOSS: {lost_raw}")
    conf_miss = gate_conflict_not_registered(facts, conflicts)
    detail["CONFLICT_NOT_REGISTERED"] = conf_miss[:10]
    if conf_miss:
        gates.append(f"CONFLICT_NOT_REGISTERED: {len(conf_miss)} 组同前提数值分歧未进冲突表")
    blank_src = gate_source_surface_empty(facts)
    detail["SOURCE_SURFACE_EMPTY"] = blank_src
    if blank_src:
        gates.append(f"SOURCE_SURFACE_EMPTY: {blank_src}")
    clob = gate_merge_label_clobbered(facts)
    detail["MERGE_LABEL_CLOBBERED"] = clob
    if clob:
        gates.append(f"MERGE_LABEL_CLOBBERED: {[(x['fact_id'], x['issue']) for x in clob]}")
    selftest = run_gate_selftest_p02a(fact_rows, c.items, atoms, facts, conflicts)

    counts = {
        "fact_layer_records": len(fact_rows),
        "fulltext_items": len(c.items),
        "fact_atoms": len(atoms),
        "atoms_by_face": dict(collections.Counter(a["face"] for a in atoms)),
        "atoms_by_kind": dict(collections.Counter(a["fact_kind"] for a in atoms)),
        "canonical_facts": len(facts),
        "r_f8a_same_signature_facts": tier_stats.get("MERGED_SAME_FACT", 0),
        "r_f8a_same_signature_rows": tier_stats.get("MERGED_SAME_FACT_rows", 0),
        "merged_facts_all_tiers": sum(1 for f in facts if f["source_count"] > 1),
        "facts_labelled_merged": sum(1 for f in facts if f["merge_status"].startswith("MERGED")),
        "facts_in_conflict_group": sum(1 for f in facts if f.get("conflict_group")),
        "multi_source_facts_in_conflict_group": sum(
            1 for f in facts if f["source_count"] > 1 and f.get("conflict_group")),
        "merged_source_rows_all_tiers": sum(f["source_count"] for f in facts
                                            if f["source_count"] > 1),
        "merge_tier_stats": dict(tier_stats),
        "different_premise_pairs": diff_premise_pairs,
        "conflict_groups": len(conflicts),
        "facts_with_sample_identity": sum(1 for f in facts if f["sample_id"]),
        "facts_without_sample_identity": sum(1 for f in facts if not f["sample_id"]),
        "facts_with_value": sum(1 for f in facts if f["value_norm"] is not None),
        "facts_multi_value_token": sum(1 for f in facts if f["value_status"] == "MULTI_TOKEN_NOT_PICKED"),
        "facts_qualitative": sum(1 for f in facts if f["value_status"] == "QUALITATIVE"),
        "unit_conversion_rows": sum(1 for f in facts if f["unit_rule"] == "R-U2:factor-table"),
        "temperature_conversions": sum(1 for f in facts if f["unit_rule"] == "R-U1:K->C"),
        "no_conversion_units": sum(1 for f in facts if f["unit_rule"] == "NO_CONVERSION"),
        "item_contributions_to_facts": sum(1 for f in facts for _ in f["item_ids"]),
        "distinct_items_in_facts": len({x for f in facts for x in f["item_ids"]}),
        "items_merged_into_a_face_atoms": sum(
            len(s.get("linked_item_ids") or [])
            for f in facts for s in f["sources"] if s["face"].startswith("A:")),
        "mapping_rows": len(mapping),
        "sample_basis_breakdown": dict(collections.Counter(a["sample_basis"] for a in atoms)),
        "gate_rows_red": len(gates),
        "gate_selftest_summary": {
            "rows": len(selftest),
            "PASS_旧形状落红": sum(1 for x in selftest if x["verdict"].startswith("PASS")),
            "FAIL_闸门恒绿": sum(1 for x in selftest if x["verdict"].startswith("FAIL")),
            "NOT_EXERCISABLE": sum(1 for x in selftest if x["verdict"].startswith("NOT_EXERCISABLE")),
        },
    }

    dump_jsonl(OUT / "canonical_facts.jsonl", facts)
    dump_csv(OUT / "fact_evidence_mapping.csv", mapping,
             ["fact_id", "fact_kind", "face", "row_uid", "record_id", "record_type", "surface",
              "metric_canonical", "sample_id", "sample_basis", "condition_sig", "value_norm",
              "unit_norm", "value_raw", "unit_raw", "value_status", "merge_status",
              "conflict_group", "conflict_state", "evidence_ids", "evidence_element_ids",
              "linked_item_ids", "pages"])
    dump_csv(OUT / "fact_conflicts.csv", conflicts,
             ["conflict_id", "sample_id", "sample_name", "metric_canonical", "substrate", "product",
              "premise_strength", "premise_basis", "premise", "condition_sigs", "distinct_values",
              "fact_ids", "row_uids", "value_pair_checks", "handling"])
    registry = {"profile": f"{DOC}-normalization-v1 / P02A canonical facts", "generated_at": now(),
                "counts": counts, "gates": {"fail": gates, "detail": detail},
                "gate_selftest": selftest,
                "rules": {
                    "R-F1": "指标名取 quantity_type > property_ref > feature_label > canonical_label > 原文短语",
                    "R-F2": "同一表述命中多个指标模板时保留组合，不择一",
                    "R-F3": "无模板命中的指标按原文短语保留",
                    "R-F4": "条目 sample_label 唯一命中 P01 样品身份 → 该事实归属该身份",
                    "R-F5": "标签集合/通用称谓/无标签 → 不猜测归属",
                    "R-F6": "文本中唯一出现某规范化样品名 → 归属该身份并记录命中",
                    "R-F7": "文本同时出现多个样品名 → 归属不确定，保留为未归属",
                    "R-F8a": "样品身份/指标/底物产物/条件比较签名/换算后数值逐字一致 → 归并为同一事实",
                    "R-F8b": "身份/指标/底物产物/数值单位一致，且各来源写明的条件维度互不矛盾 → 按同一事实"
                             "汇总，条件取并集，原始写法逐条保留在 sources；premise_strength 标注前提强度",
                    "R-F8c": "STRONG_SHARED_DIM=至少一个条件维度由两来源共同写明；"
                             "WEAK_NO_SHARED_DIM=没有任何共同条件维度，汇总仅依据身份+指标+数值，需专家复核",
                    "R-F8d": "同一维度写明而取值不同 = 不同实验条件 → 任何情况下不归并",
                    "R-F9": "冲突先比前提，前提取该事实全部来源的条件并集（含被并伙伴写明的条件）；"
                            "身份/指标/底物产物一致且条件不矛盾而换算后数值不同 → 分别保留并登记冲突；"
                            "条件矛盾的成对记录属不同实验，不记冲突",
                    "R-U1": "温度 K→°C 换算，原始写法保留",
                    "R-U2": "压力/时间/质量/物质的量按系数表换算；表外单位不换算并标 NO_CONVERSION",
                    "R-U3": "eV 与 kJ/mol 视为同一物理量（1 eV = 96.485 kJ/mol），换算相等不记冲突",
                    "R-V1": "数值有多个候选 token 时不挑选，记 MULTI_TOKEN_NOT_PICKED",
                },
                "conflicts": conflicts, "sample_basis_breakdown":
                    dict(collections.Counter(a["sample_basis"] for a in atoms))}
    dump(OUT / "p02a_facts_registry.json", registry)
    return {"facts": facts, "mapping": mapping, "conflicts": conflicts, "atoms": atoms,
            "counts": counts, "gates": gates, "detail": detail, "registry": registry,
            "selftest": selftest,
            "fact_rows": fact_rows}


# ------------------------------------------------------------------ P02B 七类认知复核

CAT_EN = {"Scientific Claim": "CLAIM", "Mechanistic Explanation": "MECHANISM",
          "Scientific Hypothesis": "HYPOTHESIS", "Research Contribution": "CONTRIBUTION",
          "Research Limitation": "LIMITATION", "Research Gap": "GAP", "Future Direction": "FUTURE"}
CAT_ZH = {"CLAIM": "科研观点与结论", "MECHANISM": "科学解释与机理", "HYPOTHESIS": "科学假设",
          "CONTRIBUTION": "创新与贡献", "LIMITATION": "研究局限", "GAP": "研究空白",
          "FUTURE": "未来研究方向"}
# CLAIM / MECHANISM 的区分靠语义（句中出现 mechanism ≠ 该句是机理解释），本阶段不启动 LLM，
# 因此只在「原文逐字出现另一类的强标记」时把它们并入五类之一，反向改动一律不做。
SEMANTIC_CLASSES = ("CLAIM", "MECHANISM")
CLASS_PRIORITY = {"FUTURE": 5, "GAP": 4, "LIMITATION": 3, "CONTRIBUTION": 2, "HYPOTHESIS": 1}

# 强标记：词组本身即宣告该认知角色，出现即可作为改类依据。
MARKER_STRONG = {
    "FUTURE": [r"\bfuture (work|studies|study|research|investigations?|directions?|applications?|"
               r"developments?|exploration)\b",
               r"\bfurther (study|studies|investigation|research|exploration|optimization|work)\b",
               r"\bremain(s|ing)? to be (explored|investigated|elucidated|studied|addressed|systematically)\b",
               r"\bin the future\b", r"\bprospect(s|ive)?\b", r"\bnext[- ]generation\b",
               r"\bcould be (further|extended|applied|scaled|used)\b",
               r"\bshould be (further|explored|investigated)\b", r"\bwould enable\b",
               r"\bopens? (a|new) (route|pathway|avenue|direction|opportunity)\b",
               r"\bdirections? for future\b",
               r"\b(pave|paves|paving) the way\b",
               r"\bwill (deliver|enable|allow|permit|provide|offer|open|remove|reduce|improve|"
               r"support|facilitate|avoid|eliminate)\b"],
    "GAP": [r"\blittle is known\b", r"\bremains? (unclear|elusive|unknown|controversial|debated)\b",
            r"\bis (still )?(unclear|unknown|not understood)\b",
            r"\bhas not been (reported|studied|explored|established|addressed|directly)\b",
            r"\bhave not been (reported|studied|explored|established)\b",
            r"\bnot been (directly )?(studied|reported|established|elucidated)\b",
            r"\bfew (studies|reports?|examples?)\b", r"\bto the best of our knowledge\b",
            r"\blenders? elusive\b", r"\brarely (reported|studied)\b",
            r"\black(s|ing)? of (a |an )?(systematic|general|universal|direct)\b",
            r"\b(persistent|chronic|unsolved|unresolved) (problem|challenge|issue|obstacle|difficulty)\b",
            r"\b(critical|major|common|fundamental|central) (issue|problem|challenge|obstacle)\b"],
    # LIMITATION 的强标记只收「作者直接宣告该角色」的词；描述性形容词（debilitating 等）
    # 与 \bsuffers? from\b 只能作旁证，否则会把一句普通科研观点误判成研究局限。
    "LIMITATION": [r"\blimitations?\b", r"\bdrawbacks?\b", r"\bshortcomings?\b", r"\bconstraints?\b",
                   r"\bwe (cannot|were unable|could not)\b", r"\bthis (approach|study|method) (cannot|fails)\b",
                   r"\bremains? challenging\b", r"\bfails? to\b", r"\bat the cost of\b"],
    "CONTRIBUTION": [r"\bherein\b", r"\bin this work\b",
                     r"\bthis (work|study|paper) (reports?|presents?|develops?|demonstrates?|"
                     r"shows?|establishes?|describes?)\b",
                     r"\bwe (report|present|develop|design|introduce|fabricate|put forward)\b",
                     r"\bwe (has|have)? ?extended\b", r"\bwe (extend|expand|broaden)(ed)?\b",
                     r"\bfor the first time\b", r"\ba novel\b",
                     r"\bour\b(?:\s+[\w-]+){0,3}\s+(design|strategy|approach|concept|protocol|"
                     r"architecture|route)s?\b"],
    "HYPOTHESIS": [r"\bwe (propose|hypothesize|assume|speculate|suspect|believe)\b",
                   r"\b(is|it is) (hypothesi[sz]ed|proposed|conceivable|presumed)\b",
                   r"\bputative\b", r"\bspeculat", r"\bpresumabl", r"\bmost likely\b",
                   r"\bprobably\b", r"\bmay (be|arise|result|stem|come|originate)\b",
                   r"\bmight\b", r"\bis likely (to|that|due)\b"],
}
# 弱标记：只能作旁证，不足以支撑改类。
MARKER_WEAK = {
    "FUTURE": [r"\bwill be\b", r"\bis expected to\b", r"\bpotential\b", r"\bextend",
               r"\bif used in\b", r"\bcost-efficien\w+\b"],
    "GAP": [r"\bunclear\b", r"\bunknown\b", r"\bunde(r)?explored\b", r"\bmissing\b", r"\bdebate"],
    "LIMITATION": [r"\bhowever,?\b", r"\balthough\b", r"\bdespite\b", r"\bonly when\b",
                   r"\bsuffers? from\b", r"\bdebilitating\b", r"\bhindered by\b", r"\brestricted by\b",
                   r"\bcompromis\w+\b", r"\bprecluded\b", r"\bchallenged the\b",
                   r"\bdi(ff)?icult to\b", r"\bcannot be\b"],
    "CONTRIBUTION": [r"\bwe show\b", r"\bour (system|method|results?)\b", r"\bdeveloped\b",
                     r"\bsuperior to\b", r"\bgeneraliz\w+\b"],
    "HYPOTHESIS": [r"\bsuggests?\b", r"\bimplies?\b", r"\bappears? to\b", r"\bseems? to\b",
                   r"\bcould\b", r"\bmay\b"],
}
CAUSAL_MARKERS = [r"\bbecause\b", r"\bdue to\b", r"\battribut\w+ to\b", r"\barises? from\b",
                  r"\bresults? from\b", r"\bleads? to\b", r"\bis caused by\b",
                  r"\bresponsible for\b", r"\bby (forming|generating|creating)\b",
                  r"\bthereby\b", r"\bspillover\b"]
HEDGE_MARKERS = [r"\bmay\b", r"\bmight\b", r"\bcould\b", r"\bsuggests?\b", r"\blikely\b",
                 r"\bappears? to\b", r"\bpropos", r"\bhypothes", r"\bpossibly\b", r"\bwe believe\b"]


def norm_phrase(text) -> str:
    """小写 + 连字断行合并 + 空白折叠：让 'self- healing' 与 'self-healing' 可比。"""
    t = re.sub(r"(\w)[-\u2010\u2011]\s+(\w)", r"\1\2", flat(text).lower())
    return re.sub(r"\s+", " ", t).strip()


WORD_RE = re.compile(r"[a-z0-9%°µ/\.\-]+")


def token_overlap(part: str, whole: str) -> float:
    """part 的词有多少能在 whole 里找到（多重集计数，不按子串侥幸命中）。"""
    a, b = collections.Counter(WORD_RE.findall(norm_phrase(part))), \
        collections.Counter(WORD_RE.findall(norm_phrase(whole)))
    if not a:
        return 0.0
    return sum(min(v, b[k]) for k, v in a.items()) / sum(a.values())


def marker_hits(text: str, table: dict) -> dict:
    t = norm_phrase(text)
    out = {}
    for cls, pats in table.items():
        hits = [p for p in pats if re.search(p, t, re.I)]
        if hits:
            out[cls] = hits
    return out


def any_marker(text: str, pats: list) -> list:
    t = norm_phrase(text)
    return [p for p in pats if re.search(p, t, re.I)]


def recoin_category(item: dict) -> dict:
    """七类复核：只依据条目自带的原文逐字证据（evidence_quote）判断，表述层改写不作改类依据。"""
    declared = CAT_EN.get(flat(item.get("category")), "")
    quote, stmt = flat(item.get("evidence_quote")), flat(item.get("statement"))
    qv, sv = marker_hits(quote, MARKER_STRONG), marker_hits(stmt, MARKER_STRONG)
    qw, sw = marker_hits(quote, MARKER_WEAK), marker_hits(stmt, MARKER_WEAK)
    competing = sorted((c for c in qv if c != declared),
                       key=lambda c: (-len(qv[c]), -CLASS_PRIORITY[c]))

    if declared not in CAT_EN.values():          # 输入出现七类之外的类别 → 不猜测
        return {"declared": declared, "final": declared, "status": "UNRESOLVED_FOR_EXPERT",
                "reason": f"申报类别 `{item.get('category')}` 不在七类之内",
                "verbatim_strong": qv, "verbatim_weak": qw,
                "statement_strong": sv, "statement_weak": sw, "competing": competing}

    if qv.get(declared) or qw.get(declared):
        strong = bool(qv.get(declared))
        return {"declared": declared, "final": declared,
                "status": "CONFIRMED" if strong else "CONFIRMED_WEAK_MARKER",
                "reason": ("原文逐字出现该类别的强标记" if strong else
                           "原文仅出现该类别的弱标记（表述层另有强标记），类别保留、强度待专家复核"),
                "verbatim_strong": qv, "verbatim_weak": qw,
                "statement_strong": sv, "statement_weak": sw, "competing": competing}

    if declared in SEMANTIC_CLASSES:
        if competing:                            # 观点/机理 → 可依据逐字强标记并入五类之一
            new = competing[0]
            return {"declared": declared, "final": new, "status": "RECLASSIFIED",
                    "reason": f"原文逐字出现 `{new}` 强标记 {qv[new]}，未出现原申报类别 `{declared}` 的标记",
                    "verbatim_strong": qv, "verbatim_weak": qw,
                    "statement_strong": sv, "statement_weak": sw, "competing": competing}
        return {"declared": declared, "final": declared, "status": "CONFIRMED_SEMANTIC_CLASS",
                "reason": "科研观点与结论 / 科学解释与机理的区分需语义判断；本阶段 0 次 LLM，"
                          "保留申报类别，仅登记他类强标记作旁证",
                "verbatim_strong": qv, "verbatim_weak": qw,
                "statement_strong": sv, "statement_weak": sw, "competing": competing}

    # 护栏 1：上游表述层逐字宣告了原申报类别，而引文里没有 —— 属证据与措辞不一致，
    # 不能凭引文中的他类标记改类，保留申报类别转专家裁定。
    if sv.get(declared):
        return {"declared": declared, "final": declared, "status": "STATEMENT_MARKER_CONFLICT",
                "reason": f"原文逐字证据中未出现 `{declared}` 标记，但上游表述层逐字出现 "
                          f"{sv[declared]}：引文与表述措辞不一致，不改类，转专家核对引文选段是否完整",
                "verbatim_strong": qv, "verbatim_weak": qw,
                "statement_strong": sv, "statement_weak": sw, "competing": competing}

    # 护栏 2：HYPOTHESIS 的标记是 may/might/likely 等模糊语气词，任何类别的句子都会共现，
    # 不足以把作者宣告过的认知角色改判为科学假设。
    cand = [c for c in competing if c != "HYPOTHESIS"]
    if cand:                                 # 五类之间只在强标记下改类
        new = cand[0]
        return {"declared": declared, "final": new, "status": "RECLASSIFIED",
                "reason": f"原文逐字未出现原申报类别 `{declared}` 的任何标记，"
                          f"而出现 `{new}` 强标记 {qv[new]}",
                "verbatim_strong": qv, "verbatim_weak": qw,
                "statement_strong": sv, "statement_weak": sw, "competing": competing}
    return {"declared": declared, "final": declared, "status": "UNRESOLVED_FOR_EXPERT",
            "reason": "原文逐字证据中既无原申报类别标记，也无其它类别强标记 —— 不猜测、不改类，转专家裁定"
                      + ("（引文另有推测语气标记，不作改类依据）" if competing else ""),
            "verbatim_strong": qv, "verbatim_weak": qw,
            "statement_strong": sv, "statement_weak": sw, "competing": competing}


def recoin_voice(item: dict, support: float, quote: str) -> dict:
    """三分认知来源：作者直接陈述 / 作者解释（含因果或推测语气）/ 系统推断或改写。
    申报为 SYSTEM_INFERRED 的条目一律不升格为作者观点。"""
    declared = flat(item.get("source_type"))
    causal, hedge = any_marker(quote, CAUSAL_MARKERS), any_marker(quote, HEDGE_MARKERS)
    if declared == "SYSTEM_INFERRED":
        return {"state": "SYSTEM_INFERRED", "zh": "系统推断",
                "basis": "上游申报 source_type=SYSTEM_INFERRED，按纪律保留，不写成作者观点"}
    if support < 0.70:
        return {"state": "SYSTEM_REPHRASED_UNVERIFIED", "zh": "系统改写，未逐字核验",
                "basis": f"statement 与原文逐字重合度 {support:.2f} < 0.70，措辞由系统组织，"
                         "不得作为作者原话引用"}
    if flat(item.get("category")) in ("Mechanistic Explanation", "Scientific Hypothesis") \
            or causal or hedge:
        return {"state": "AUTHOR_INTERPRETED", "zh": "作者解释/推测",
                "basis": "原文逐字出现因果或推测语气标记 "
                         + "、".join((causal + hedge)[:3]) if (causal or hedge) else
                         "该条属机理/假设类：作者对观测的因果解释，非直接测量陈述"}
    return {"state": "AUTHOR_DIRECT", "zh": "作者直接陈述",
            "basis": f"statement 与原文逐字重合度 {support:.2f}，且无因果/推测语气标记"}


def gate_cognition_not_conserved(seven: list, rows: list) -> dict:
    ids_in, ids_out = [x["item_id"] for x in seven], [x["item_id"] for x in rows]
    return {"missing": sorted(set(ids_in) - set(ids_out)),
            "added": sorted(set(ids_out) - set(ids_in)),
            "duplicated": [k for k, v in collections.Counter(ids_out).items() if v > 1],
            "count_mismatch": len(ids_in) != len(ids_out)}


def gate_quote_not_preserved(seven: list, rows: list) -> list:
    src = {x["item_id"]: x for x in seven}
    return [r["item_id"] for r in rows
            if not flat(r.get("evidence_quote"))
            or flat(r["evidence_quote"]) != flat(src[r["item_id"]].get("evidence_quote"))]


def gate_reclassify_without_marker(rows: list) -> list:
    bad = []
    for r in rows:
        if r["category_status"] != "RECLASSIFIED":
            continue
        hit = r["recoin_detail"]["verbatim_strong"]
        if not hit.get(r["category_final"]) or hit.get(r["category_declared_code"]):
            bad.append(r["item_id"])
    return bad


def gate_invented_epistemic_role(rows: list) -> list:
    """只拦本阶段补造：把条目改写成局限/空白/未来方向，而原文逐字证据无该角色强标记。
    上游已申报为该类别的条目属继承状态（不算本阶段补造），转由
    inherited_epistemic_without_marker 计数 + UNRESOLVED_FOR_EXPERT 状态交专家裁定。"""
    bad = []
    for r in rows:
        if r["category_final"] not in ("LIMITATION", "GAP", "FUTURE"):
            continue
        if r["category_declared_code"] == r["category_final"]:
            continue
        if r["recoin_detail"]["verbatim_strong"].get(r["category_final"]):
            continue
        bad.append({"item_id": r["item_id"], "category_declared": r["category_declared_code"],
                    "category_assigned": r["category_final"],
                    "category_status": r["category_status"]})
    return bad


def inherited_epistemic_without_marker(rows: list) -> list:
    """上游申报为局限/空白/未来方向，但引文里没有该类强标记 —— 继承而非本阶段自造。"""
    out = []
    for r in rows:
        if r["category_final"] not in ("LIMITATION", "GAP", "FUTURE"):
            continue
        if r["category_declared_code"] != r["category_final"]:
            continue
        if r["recoin_detail"]["verbatim_strong"].get(r["category_final"]):
            continue
        out.append({"item_id": r["item_id"], "category": r["category_final"],
                    "category_status": r["category_status"],
                    "statement_verbatim_overlap": r["statement_verbatim_overlap"],
                    "evidence_quote": r["evidence_quote"]})
    return out


def gate_system_inferred_as_author(seven: list, rows: list) -> list:
    src = {x["item_id"]: x for x in seven}
    return [r["item_id"] for r in rows
            if flat(src[r["item_id"]].get("source_type")) == "SYSTEM_INFERRED"
            and r["voice_state"].startswith("AUTHOR")]


def gate_provenance_lost(rows: list) -> list:
    need = ("item_id", "run_id", "call_id", "evidence_element_id", "evidence_document")
    return [r["item_id"] for r in rows if any(not str(r.get(k) or "") for k in need)]


def run_gate_selftest_p02b(seven: list, rows: list) -> list:
    """旧形状落红对照：证明六道 P02B 闸门不是恒绿。只改内存副本，不写回任何产物。"""
    out = []

    def record(gate, clean, red, note):
        out.append({"gate": gate, "clean_shape_fires": clean, "old_shape_fires": red,
                    "mutation": note, "mutation_source": f"{SRC_TAG}_COGNITION",
                    "verdict": "PASS（旧形状落红）" if (red and not clean) else "FAIL（闸门未落红）"})

    def na(gate, why):
        out.append({"gate": gate, "old_shape_fires": None, "verdict": f"NOT_EXERCISABLE（{why}）"})

    # 1) COGNITION_ROWS_NOT_CONSERVED：删掉一条（修复前"复核=重写"会丢条目）
    if rows:
        dropped = rows[:-1]
        record("COGNITION_ROWS_NOT_CONSERVED",
               any(gate_cognition_not_conserved(seven, rows).values()),
               any(gate_cognition_not_conserved(seven, dropped).values()),
               f"把最后一条 `{rows[-1]['item_id']}` 从复核结果中删掉")
    else:
        na("COGNITION_ROWS_NOT_CONSERVED", "无认知条目")

    # 2) EVIDENCE_QUOTE_LOSS：把原文证据替换为系统转述（必须选转述与原话不同的行，否则变异是恒等的）
    tgt = next((i for i, r in enumerate(rows)
                if flat(r["statement"]) != flat(r["evidence_quote"])), None)
    if tgt is not None:
        m = copy.deepcopy(rows)
        m[tgt]["evidence_quote"] = flat(m[tgt]["statement"])
        record("EVIDENCE_QUOTE_LOSS", bool(gate_quote_not_preserved(seven, rows)),
               bool(gate_quote_not_preserved(seven, m)),
               f"把 `{rows[tgt]['item_id']}`（statement 与原文逐字重合 "
               f"{rows[tgt]['statement_verbatim_overlap']:.2f}，措辞不同）的 evidence_quote "
               f"换成 statement 改写句")
    else:
        na("EVIDENCE_QUOTE_LOSS", "本轮所有条目的 statement 与 evidence_quote 逐字相同，无可用变异样本")

    # 3) RECLASSIFY_WITHOUT_VERBATIM_MARKER：仅凭表述层措辞改类（修复前的正则口径）
    tgt = next((i for i, r in enumerate(rows) if r["category_status"] == "RECLASSIFIED"), None)
    if tgt is not None:
        m = copy.deepcopy(rows)
        m[tgt]["recoin_detail"] = dict(m[tgt]["recoin_detail"], verbatim_strong={})
        record("RECLASSIFY_WITHOUT_VERBATIM_MARKER", bool(gate_reclassify_without_marker(rows)),
               bool(gate_reclassify_without_marker(m)),
               f"保留 `{rows[tgt]['item_id']}` 的改类结论但抹掉逐字强标记")
    else:
        m = copy.deepcopy(rows[:1])
        if m:
            m[0]["category_status"] = "RECLASSIFIED"
            m[0]["recoin_detail"] = dict(m[0]["recoin_detail"], verbatim_strong={})
            record("RECLASSIFY_WITHOUT_VERBATIM_MARKER",
                   bool(gate_reclassify_without_marker(rows)),
                   bool(gate_reclassify_without_marker(m)),
                   f"把 `{rows[0]['item_id']}` 无逐字标记地直接标为改类（本轮无真实改类样本，用构造行）")
        else:
            na("RECLASSIFY_WITHOUT_VERBATIM_MARKER", "无认知条目")

    # 4) INVENTED_EPISTEMIC_ROLE：把普通观察写成"研究局限"（补造）
    lim = [r for r in rows if r["category_final"] in ("LIMITATION", "GAP", "FUTURE")]
    if lim and len(rows) > len(lim):
        m = copy.deepcopy(rows)
        other = next(r for r in m if r["category_final"] not in ("LIMITATION", "GAP", "FUTURE"))
        other["category_final"] = "LIMITATION"
        other["category_declared_code"] = "CLAIM"
        other["support_class_recoin"] = "LOW"
        other["recoin_detail"] = dict(other["recoin_detail"], verbatim_strong={})
        record("INVENTED_EPISTEMIC_ROLE", bool(gate_invented_epistemic_role(rows)),
               bool(gate_invented_epistemic_role(m)),
               f"把无逐字标记的 `{other['item_id']}` 写成研究局限（补造）")
    else:
        na("INVENTED_EPISTEMIC_ROLE", "无对照条目可构造补造形状")

    # 5) SYSTEM_INFERRED_AS_AUTHOR：把系统推断改标为作者陈述
    inf = [r for r in rows if r["declared_source_type"] == "SYSTEM_INFERRED"]
    if inf:
        m = copy.deepcopy(rows)
        for r in m:
            if r["declared_source_type"] == "SYSTEM_INFERRED":
                r["voice_state"] = "AUTHOR_DIRECT"
        record("SYSTEM_INFERRED_AS_AUTHOR", bool(gate_system_inferred_as_author(seven, rows)),
               bool(gate_system_inferred_as_author(seven, m)),
               f"把 `{inf[0]['item_id']}`（申报 SYSTEM_INFERRED）标成作者直接陈述")
    else:
        na("SYSTEM_INFERRED_AS_AUTHOR", "本轮无申报为系统推断的条目")

    # 6) PROVENANCE_LOST：丢掉原始条目 ID / 元素锚点
    if rows:
        m = copy.deepcopy(rows)
        m[0]["run_id"] = ""
        record("PROVENANCE_LOST", bool(gate_provenance_lost(rows)),
               bool(gate_provenance_lost(m)),
               f"清空 `{rows[0]['item_id']}` 的 run_id，使其无法回溯到抽取批次")
    else:
        na("PROVENANCE_LOST", "无认知条目")
    return out


def run_p02b(c: Inputs, p01: dict, p02a: dict) -> dict:
    seven = c.seven_items
    # 上游认知条目引用的是旧命名空间：row_uid 第三段是 chunk 号（P02A 为 "full"），
    # fact_id 为上游 FACT-FU003-*（本阶段为 NRMF-*）。因此按 record_id / 原始实体 ID 分别建索引，
    # 映射不上的原样保留为 legacy 引用，不伪造成链路。
    row_to_fact, row_to_entity = {}, {}
    rid_to_fact, rid_to_entity = collections.defaultdict(set), collections.defaultdict(set)
    rawent_to_entity = {}
    el_to_fact, el_to_entity = collections.defaultdict(set), collections.defaultdict(set)
    for f in p02a["facts"]:
        for uid in f["row_uids"]:
            row_to_fact[uid] = f["fact_id"]
        for rid in f["record_ids"]:
            rid_to_fact[rid].add(f["fact_id"])
        for eid in f["evidence_element_ids"]:
            el_to_fact[eid].add(f["fact_id"])
    fact_by_id = {f["fact_id"]: f for f in p02a["facts"]}
    for e in p01["entities"]:
        cid = e["canonical_id"]
        for u in e["member_row_uids"]:
            row_to_entity[u] = cid
        for rid in e["member_record_ids"]:
            rid_to_entity[rid].add(cid)
        for rid in e["member_raw_entity_ids"]:
            rawent_to_entity[rid] = cid
        for eid in e["evidence_element_ids"]:
            el_to_entity[eid].add(cid)
    sample_identity_ids = {e["canonical_id"] for e in p01["entities"] if e.get("is_sample_identity")}

    rows = []
    for i, item in enumerate(sorted(seven, key=lambda x: x["item_id"]), start=1):
        doc, eid = flat(item.get("document_id")), flat(item.get("evidence_element_id"))
        el = (c.ir.get(doc) or {}).get(eid) or {}
        sa = el.get("source_anchor") or {}
        quote = flat(item.get("evidence_quote"))
        audit = c.cognition_audit.get(item["item_id"]) or {}
        support = max(token_overlap(item.get("statement"), quote),
                      token_overlap(item.get("statement"), el.get("text")))
        rc = recoin_category(item)
        vo = recoin_voice(item, support, quote)
        lf = [x for x in (item.get("linked_facts") or []) if isinstance(x, dict)]
        le = [x for x in (item.get("linked_entities") or []) if isinstance(x, dict)]
        luid = [flat(x.get("row_uid")) for x in lf + le if x.get("row_uid")]
        tails = sorted({u.split("|")[-1] for u in luid})
        fset, eset, legacy_f, legacy_e = set(), set(), set(), set()
        basis = collections.Counter()
        for u in luid:
            if u in row_to_fact:
                fset.add(row_to_fact[u]); basis["ROW_UID_EXACT"] += 1
            if u in row_to_entity:
                eset.add(row_to_entity[u]); basis["ROW_UID_EXACT"] += 1
        for t in tails:
            if t in rid_to_fact:
                fset |= rid_to_fact[t]; basis["RECORD_ID→FACT"] += 1
            if t in rid_to_entity:
                eset |= rid_to_entity[t]; basis["RECORD_ID→ENTITY"] += 1
        for x in lf:
            fid = flat(x.get("fact_id"))
            if fid and fid not in fact_by_id:
                legacy_f.add(fid)
        for x in le:
            rid = flat(x.get("entity_id"))
            if not rid:
                continue
            if rid in rawent_to_entity:
                eset.add(rawent_to_entity[rid]); basis["RAW_ENTITY_ID→ENTITY"] += 1
            else:
                legacy_e.add(rid)
        # 同锚点共现：只作上下文关联，不与条目显式申报的链路混为一谈
        co_f = (set(el_to_fact.get(eid, ())) - fset) if eid else set()
        co_e = (set(el_to_entity.get(eid, ())) - eset) if eid else set()
        if co_f:
            basis["SAME_ANCHOR→FACT(contextual)"] += 1
        if co_e:
            basis["SAME_ANCHOR→ENTITY(contextual)"] += 1
        fids = sorted(fset)
        eids = sorted(eset)
        sids = sorted({fact_by_id[f]["sample_id"] for f in fids + sorted(co_f)
                       if fact_by_id[f]["sample_id"]}
                      | (set(eids) & sample_identity_ids))
        rows.append({
            "cognition_id": f"NRM-C-{i:04d}",
            "item_id": item["item_id"], "document_id": doc, "run_id": flat(item.get("run_id")),
            "call_id": flat(item.get("call_id")), "declared_verdict": flat(item.get("verdict")),
            "category_declared": flat(item.get("category")),
            "category_declared_code": rc["declared"],
            "category_declared_zh": CAT_ZH.get(rc["declared"], ""),
            "category_final": rc["final"], "category_final_zh": CAT_ZH.get(rc["final"], ""),
            "category_status": rc["status"], "category_reason": rc["reason"],
            "recoin_detail": {"verbatim_strong": rc["verbatim_strong"],
                              "verbatim_weak": rc["verbatim_weak"],
                              "statement_strong": rc["statement_strong"],
                              "statement_weak": rc["statement_weak"],
                              "competing_classes": rc["competing"]},
            "declared_source_type": flat(item.get("source_type")),
            "voice_state": vo["state"], "voice_state_zh": vo["zh"], "voice_basis": vo["basis"],
            "statement_verbatim_overlap": round(support, 3),
            "support_class_recoin": flat(audit.get("support_class")),
            "evidence_tier_recoin": flat(audit.get("evidence_tier_recoin")),
            "voice_state_recoin": flat(audit.get("voice_state_recoin")),
            "voice_vs_declared_recoin": flat(audit.get("voice_vs_declared")),
            "inherited_findings": audit.get("finding_codes", ""),
            "certainty_declared": flat(item.get("author_certainty")),
            "predicate_basis_declared": flat(item.get("predicate_basis")),
            "statement": flat(item.get("statement")), "subject": flat(item.get("subject")),
            "scope": flat(item.get("scope")), "scope_basis": flat(item.get("scope_basis")),
            "scope_state_recoin": flat(audit.get("scope_state_recoin")),
            "related_sample_or_measurement": flat(item.get("related_sample_or_measurement")),
            "evidence_quote": quote, "evidence_section": flat(item.get("evidence_section")),
            "evidence_element_id": eid, "evidence_document": doc,
            "evidence_page": el.get("page"), "evidence_locator": flat(sa.get("locator")),
            "element_chars": len(flat(el.get("text"))),
            "linked_facts": lf, "linked_entities": le,
            "canonical_fact_ids": fids, "canonical_entity_ids": eids,
            "co_anchor_fact_ids": sorted(co_f), "co_anchor_entity_ids": sorted(co_e),
            "legacy_fact_ids": sorted(legacy_f), "legacy_entity_ids": sorted(legacy_e),
            "link_basis": dict(basis),
            "canonical_sample_ids": sids,
            "rule_ids": ["R-B1", "R-B2", "R-B3", "R-B4", "R-B5"],
        })

    changes = []
    for r in rows:
        if r["category_status"] == "RECLASSIFIED":
            kind, review = "CATEGORY_RECLASSIFIED", "是"
        elif r["category_status"] == "UNRESOLVED_FOR_EXPERT":
            kind, review = "CATEGORY_UNRESOLVED", "是"
        elif r["category_status"] == "STATEMENT_MARKER_CONFLICT":
            kind, review = "CATEGORY_EVIDENCE_WORDING_CONFLICT", "是"
        elif r["category_status"] == "CONFIRMED_WEAK_MARKER":
            kind, review = "CATEGORY_WEAK_MARKER", "是"
        elif r["voice_state"] != r["declared_source_type"] and r["voice_state"] in (
                "SYSTEM_REPHRASED_UNVERIFIED", "SYSTEM_INFERRED", "AUTHOR_INTERPRETED"):
            kind, review = "VOICE_REFINED", "是"
        else:
            continue
        d = r["recoin_detail"]
        changes.append({
            "change_id": f"CHG-{len(changes) + 1:03d}", "item_id": r["item_id"],
            "cognition_id": r["cognition_id"], "change_kind": kind,
            "category_before": f"{r['category_declared']}（{r['category_declared_zh']}）",
            "category_after": (f"{r['category_final']}（{r['category_final_zh']}）"
                               if kind.startswith("CATEGORY") else r["category_final_zh"]),
            "voice_before": r["declared_source_type"], "voice_after": r["voice_state"],
            "reason": r["category_reason"] if kind.startswith("CATEGORY") else r["voice_basis"],
            "verbatim_strong_markers": json.dumps(d["verbatim_strong"], ensure_ascii=False),
            "verbatim_weak_markers": json.dumps(d["verbatim_weak"], ensure_ascii=False),
            "statement_only_markers": json.dumps(d["statement_strong"], ensure_ascii=False),
            "competing_classes": ",".join(d["competing_classes"]),
            "statement_verbatim_overlap": r["statement_verbatim_overlap"],
            "evidence_quote": r["evidence_quote"], "evidence_element_id": r["evidence_element_id"],
            "page": r["evidence_page"], "needs_expert_review": review,
            "rule_ids": ",".join(r["rule_ids"]),
        })

    gates, detail = [], {}
    cons = gate_cognition_not_conserved(seven, rows)
    detail["COGNITION_ROWS_NOT_CONSERVED"] = cons
    if any(cons.values()):
        gates.append(f"COGNITION_ROWS_NOT_CONSERVED: {cons}")
    qloss = gate_quote_not_preserved(seven, rows)
    detail["EVIDENCE_QUOTE_LOSS"] = qloss
    if qloss:
        gates.append(f"EVIDENCE_QUOTE_LOSS: {qloss}")
    recl_bad = gate_reclassify_without_marker(rows)
    detail["RECLASSIFY_WITHOUT_VERBATIM_MARKER"] = recl_bad
    if recl_bad:
        gates.append(f"RECLASSIFY_WITHOUT_VERBATIM_MARKER: {recl_bad}")
    invented = gate_invented_epistemic_role(rows)
    detail["INVENTED_EPISTEMIC_ROLE"] = invented
    if invented:
        gates.append(f"INVENTED_EPISTEMIC_ROLE: {[x['item_id'] for x in invented]}")
    inherited = inherited_epistemic_without_marker(rows)
    detail["INHERITED_EPISTEMIC_WITHOUT_MARKER"] = inherited
    as_author = gate_system_inferred_as_author(seven, rows)
    detail["SYSTEM_INFERRED_AS_AUTHOR"] = as_author
    if as_author:
        gates.append(f"SYSTEM_INFERRED_AS_AUTHOR: {as_author}")
    lost = gate_provenance_lost(rows)
    detail["PROVENANCE_LOST"] = lost
    if lost:
        gates.append(f"PROVENANCE_LOST: {lost}")
    selftest = run_gate_selftest_p02b(seven, rows)

    before = dict(collections.Counter(r["category_declared_code"] for r in rows))
    after = dict(collections.Counter(r["category_final"] for r in rows))
    counts = {
        "seven_items_in": len(seven),
        "audit_rows_reused": len(c.cognition_audit),
        "cognition_rows_out": len(rows),
        "category_before": before,
        "category_after": after,
        "category_status": dict(collections.Counter(r["category_status"] for r in rows)),
        "reclassified": sum(1 for r in rows if r["category_status"] == "RECLASSIFIED"),
        "unresolved_for_expert": sum(1 for r in rows
                                     if r["category_status"] == "UNRESOLVED_FOR_EXPERT"),
        "weak_marker_only": sum(1 for r in rows
                                if r["category_status"] == "CONFIRMED_WEAK_MARKER"),
        "semantic_class_kept": sum(1 for r in rows
                                   if r["category_status"] == "CONFIRMED_SEMANTIC_CLASS"),
        "statement_marker_conflict": sum(1 for r in rows
                                         if r["category_status"] == "STATEMENT_MARKER_CONFLICT"),
        "inherited_epistemic_without_verbatim_marker": len(inherited),
        "link_resolution": {
            "rows_with_explicit_fact_link": sum(1 for r in rows if r["canonical_fact_ids"]),
            "rows_with_explicit_entity_link": sum(1 for r in rows if r["canonical_entity_ids"]),
            "rows_with_co_anchor_fact_link": sum(1 for r in rows if r["co_anchor_fact_ids"]),
            "rows_with_sample_id": sum(1 for r in rows if r["canonical_sample_ids"]),
            "rows_without_any_link": sum(1 for r in rows if not (
                r["canonical_fact_ids"] or r["canonical_entity_ids"] or r["co_anchor_fact_ids"])),
            "rows_with_unmapped_legacy_ref": sum(1 for r in rows
                                                 if r["legacy_fact_ids"] or r["legacy_entity_ids"]),
            "distinct_legacy_fact_ids": len({x for r in rows for x in r["legacy_fact_ids"]}),
            "basis_hits": dict(collections.Counter(
                k for r in rows for k in r["link_basis"]))},
        "voice_states": dict(collections.Counter(r["voice_state"] for r in rows)),
        "statement_support_buckets": {
            "≥0.95 逐字": sum(1 for r in rows if r["statement_verbatim_overlap"] >= 0.95),
            "0.70–0.95 轻度改写": sum(1 for r in rows if 0.70 <= r["statement_verbatim_overlap"] < 0.95),
            "<0.70 明显改写": sum(1 for r in rows if r["statement_verbatim_overlap"] < 0.70)},
        "change_rows": len(changes),
        "gate_rows_red": len(gates),
        "gate_selftest_summary": {
            "rows": len(selftest),
            "PASS_旧形状落红": sum(1 for x in selftest if x["verdict"].startswith("PASS")),
            "FAIL_闸门恒绿": sum(1 for x in selftest if x["verdict"].startswith("FAIL")),
            "NOT_EXERCISABLE": sum(1 for x in selftest if x["verdict"].startswith("NOT_EXERCISABLE"))},
    }

    dump_jsonl(OUT / "cognition_knowledge.jsonl", rows)
    dump_csv(OUT / "cognition_classification_changes.csv", changes,
             ["change_id", "item_id", "cognition_id", "change_kind", "category_before",
              "category_after", "voice_before", "voice_after", "reason", "verbatim_strong_markers",
              "verbatim_weak_markers", "statement_only_markers", "competing_classes",
              "statement_verbatim_overlap", "evidence_quote", "evidence_element_id", "page",
              "needs_expert_review", "rule_ids"])
    _cog_audit = QUALITY / "cognition_audit.csv"
    registry = {"profile": f"{DOC}-normalization-v1 / P02B epistemic seven review",
                "generated_at": now(), "counts": counts,
                "gates": {"fail": gates, "detail": detail}, "gate_selftest": selftest,
                "inputs": [{"name": "epistemic_seven_items", "path": str(SEVEN),
                            "sha256": sha256(SEVEN / "epistemic_seven_items.jsonl"),
                            "mtime": (SEVEN / "epistemic_seven_items.jsonl").stat().st_mtime},
                           ({"name": "p032_cognition_audit", "path": str(QUALITY),
                             "sha256": sha256(_cog_audit),
                             "mtime": _cog_audit.stat().st_mtime}
                            if _cog_audit.exists() else
                            {"name": "p032_cognition_audit", "path": rel_p(_cog_audit),
                             "sha256": "ABSENT（本批未运行 P03.2 评价台，改类判据无可交叉对照）",
                             "mtime": None})],
                "rules": {
                    "R-B1": "七类映射固定：Scientific Claim→科研观点与结论、Mechanistic Explanation→"
                            "科学解释与机理、Scientific Hypothesis→科学假设、Research Contribution→创新与贡献、"
                            "Research Limitation→研究局限、Research Gap→研究空白、Future Direction→未来研究方向",
                    "R-B2": "改类只依据该条目 evidence_quote 内的逐字强标记；"
                            "表述层（statement 为系统改写）命中的标记只作旁证，不足以改类",
                    "R-B3": "科研观点与结论 / 科学解释与机理二类的区分需语义判断：本阶段 0 次 LLM，"
                            "保留申报类别；仅当原文逐字出现五类强标记时才并入五类",
                    "R-B4": "认知来源三分：申报 SYSTEM_INFERRED 保持系统推断（不升格为作者观点）；"
                            "statement 与原文逐字重合度 <0.70 记为系统改写待确认；"
                            "原文含因果/推测语气标记记作者解释；其余记作者直接陈述",
                    "R-B5": "无逐字证据的条目一律保留申报类别并标 UNRESOLVED_FOR_EXPERT，"
                            "不补造研究局限/研究空白/未来方向",
                    "R-B6": "链路解析：显式申报的 linked_facts/linked_entities 按 record_id 末段与上游实体 ID "
                            "精确映射到 NRMF/NRM 命名空间；同一证据锚点下的事实只登记为 co_anchor 上下文关联，"
                            "不冒充显式链路；映射不上的上游 FACT-*/*ENT ID 原样保留在 legacy_* 字段，不伪造链路",
                },
                "epistemic_role_review": inherited,
                "changes": changes}
    dump(OUT / "p02b_cognition_registry.json", registry)
    return {"rows": rows, "changes": changes, "counts": counts, "gates": gates,
            "detail": detail, "registry": registry, "selftest": selftest}


def write_p02_report(a: dict, b: dict, c: Inputs, seconds: float) -> None:
    an, bn = a["counts"], b["counts"]
    lines = ["# P02 科学事实与七类认知知识规范化报告", ""]
    lines.append(f"耗时 {seconds:.1f} 秒；离线运行，LLM 调用 0 次；"
                 "输入目录（P03.1 stage / p03_fu003_fulltext / p032_fu003_quality / epistemic_seven / "
                 "document_ir）一律只读。")
    lines.append("")
    lines.append("## 1. 做了什么")
    lines.append("")
    lines.append("- **P02A 科学事实**：把 "
                 f"{an['fact_layer_records']} 条严格层事实记录与 {an['fulltext_items']} 条全文档案条目"
                 f"摊平成 {an['fact_atoms']} 个事实原子，按「样品身份 + 指标 + 底物/产物 + 条件比较签名 + "
                 "换算后数值 + 单位」归并；归并只允许在同一实验前提下发生，冲突先比前提再比数值。")
    lines.append("- **P02B 七类认知**：逐条复核 epistemic_seven 的 "
                 f"{bn['seven_items_in']} 条分类依据（只读复用 P03.2.4 `cognition_audit.csv` 的"
                 "逐字/支撑/语气复核列），并按原文标记重新裁定类别与认知来源三分。")
    lines.append("")
    lines.append("## 2. P02A 检查点数字（全部从盘上产物重算）")
    lines.append("")
    lines.append("| 检查点 | 数值 |")
    lines.append("|---|---|")
    ab = an["atoms_by_face"]
    face_a = sum(v for k, v in ab.items() if k.startswith("A:"))
    face_b = sum(v for k, v in ab.items() if k.startswith("B:"))
    face_detail = "；".join(f"`{k}` {v}" for k, v in sorted(ab.items()))
    lines.append(f"| 严格层事实记录（A 面） | {an['fact_layer_records']} |")
    lines.append(f"| 全文档案条目（B 面） | {an['fulltext_items']}（去重后进入事实层 "
                 f"{an['distinct_items_in_facts']} 条 = 并入 A 面原子 "
                 f"{an['items_merged_into_a_face_atoms']} + 自成 B 面原子 "
                 f"{face_b}；贡献次数 {an['item_contributions_to_facts']}） |")
    lines.append(f"| 事实原子数 | {an['fact_atoms']}（A 面 {face_a} / B 面 {face_b} = "
                 f"{face_a + face_b}；明细 {face_detail}） |")
    lines.append(f"| 规范化事实数 | {an['canonical_facts']} |")
    lines.append(f"| 多来源汇总事实（R-F8a 同签名 / R-F8b 条件互补） | "
                 f"{an['r_f8a_same_signature_facts']} / {an['merged_facts_all_tiers']} 组，"
                 f"吸收 {an['merged_source_rows_all_tiers']} 行 |")
    lines.append(f"| 合并标签对账（按 merge_status / 按来源数） | {an['facts_labelled_merged']} / "
                 f"{an['merged_facts_all_tiers']}（须相等） |")
    lines.append(f"| 进入未调和数值冲突组的事实 | {an['facts_in_conflict_group']} |")
    lines.append(f"| 因条件矛盾被拆开未合并的组 | {an['merge_tier_stats'].get('KEPT_SEPARATE_CONDITION_CONFLICT_groups', 0)} |")
    lines.append(f"| 前提不同（写明条件冲突）的事实对 | {an['different_premise_pairs']} |")
    lines.append(f"| 同前提数值分歧（冲突表条目） | {an['conflict_groups']} |")
    lines.append(f"| 有样品身份 / 无样品身份的事实 | {an['facts_with_sample_identity']} / "
                 f"{an['facts_without_sample_identity']} |")
    lines.append(f"| 带数值 / 纯定性 / 多 token 未择值 | {an['facts_with_value']} / "
                 f"{an['facts_qualitative']} / {an['facts_multi_value_token']} |")
    lines.append(f"| 单位换算行 / 表外单位不换算 | {an['unit_conversion_rows']} / "
                 f"{an['no_conversion_units']} |")
    lines.append(f"| 事实—证据映射行 | {an['mapping_rows']} |")
    lines.append(f"| P02A 闸门落红 | {an['gate_rows_red']} |")
    lines.append(f"| P02A 闸门旧形状落红对照 | {an['gate_selftest_summary']['PASS_旧形状落红']} / "
                 f"{an['gate_selftest_summary']['rows']} |")
    lines.append("")
    lines.append("### 2.1 冲突登记（同前提、换算后数值不同）")
    lines.append("")
    lines.append("| 冲突 | 样品 | 指标 | 底物→产物 | 前提强度 | 数值分歧 | 事实 |")
    lines.append("|---|---|---|---|---|---|---|")
    for x in a["conflicts"]:
        lines.append(f"| {mdc(x['conflict_id'])} | {mdc(x['sample_name'])} | {mdc(x['metric_canonical'])} | "
                     f"{mdc(x['substrate'] or '—')}→{mdc(x['product'] or '—')} | "
                     f"{mdc(x['premise_strength'])} | {mdc(x['distinct_values'])} | {mdc(x['fact_ids'])} |")
    lines.append("")
    lines.append("### 2.2 前提不同而未记冲突的分组（属不同实验，非漏记）")
    lines.append("")
    lines.append(f"- 共 {an['different_premise_pairs']} 对事实在同一条件维度上写明不同取值"
                 "（如反应时间 0.33 h vs 1.5 h、气氛 air vs H2），按 R-F9 判为不同实验前提，"
                 "数值分别保留、不记冲突。逐对维度见 `canonical_facts.jsonl` 的 `cond_cmp_union`。")
    lines.append("")
    lines.append("## 3. P02B 检查点数字")
    lines.append("")
    lines.append("| 检查点 | 数值 |")
    lines.append("|---|---|")
    lines.append(f"| 七类条目输入 / 复核输出 | {bn['seven_items_in']} / {bn['cognition_rows_out']} |")
    lines.append(f"| 复用的逐条审计行（P03.2.4） | {bn['audit_rows_reused']} |")
    lr = bn["link_resolution"]
    inherited = b["detail"].get("INHERITED_EPISTEMIC_WITHOUT_MARKER") or []
    lines.append(f"| 类别确认 / 改类 / 弱标记保留 / 语义类保留 / 引文与表述冲突 / 无法判断 | "
                 f"{bn['category_status'].get('CONFIRMED', 0)} / {bn['reclassified']} / "
                 f"{bn['weak_marker_only']} / {bn['semantic_class_kept']} / "
                 f"{bn['statement_marker_conflict']} / {bn['unresolved_for_expert']} |")
    lines.append(f"| 继承为局限/空白/未来但引文无逐字标记（转专家，非本阶段补造） | "
                 f"{bn['inherited_epistemic_without_verbatim_marker']} |")
    lines.append(f"| 认知来源三分（作者直接陈述 / 作者解释 / 系统改写待确认 / 系统推断） | "
                 f"{bn['voice_states'].get('AUTHOR_DIRECT', 0)} / "
                 f"{bn['voice_states'].get('AUTHOR_INTERPRETED', 0)} / "
                 f"{bn['voice_states'].get('SYSTEM_REPHRASED_UNVERIFIED', 0)} / "
                 f"{bn['voice_states'].get('SYSTEM_INFERRED', 0)} |")
    lines.append(f"| statement 与原文逐字重合度分桶（≥0.95 / 0.70–0.95 / <0.70） | "
                 f"{bn['statement_support_buckets']['≥0.95 逐字']} / "
                 f"{bn['statement_support_buckets']['0.70–0.95 轻度改写']} / "
                 f"{bn['statement_support_buckets']['<0.70 明显改写']} |")
    lines.append(f"| 链路：显式挂到规范化事实 / 显式挂到规范化实体 / 同锚点上下文关联 / 带样品身份 | "
                 f"{lr['rows_with_explicit_fact_link']} / {lr['rows_with_explicit_entity_link']} / "
                 f"{lr['rows_with_co_anchor_fact_link']} / {lr['rows_with_sample_id']} |")
    lines.append(f"| 链路：无任何关联 / 含上游旧命名空间未映射引用（条 / 去重 fact ID） | "
                 f"{lr['rows_without_any_link']} / {lr['rows_with_unmapped_legacy_ref']} "
                 f"/ {lr['distinct_legacy_fact_ids']} |")
    lines.append(f"| 分类调整台账行数 | {bn['change_rows']} |")
    lines.append(f"| P02B 闸门落红 | {bn['gate_rows_red']} |")
    lines.append(f"| P02B 闸门旧形状落红对照 | {bn['gate_selftest_summary']['PASS_旧形状落红']} / "
                 f"{bn['gate_selftest_summary']['rows']} |")
    lines.append("")
    lines.append("### 3.1 分类调整前后各类别数量")
    lines.append("")
    lines.append("| 类别 | 调整前 | 调整后 | 变化 |")
    lines.append("|---|---|---|---|")
    for code, zh in CAT_ZH.items():
        bv = bn["category_before"].get(code, 0)
        av = bn["category_after"].get(code, 0)
        lines.append(f"| {zh}（{code}） | {bv} | {av} | "
                     f"{('+' if av - bv > 0 else '') + str(av - bv) if av != bv else '—'} |")
    lines.append("")
    lines.append("### 3.2 改类与待裁定条目（逐条原因）")
    lines.append("")
    lines.append("| 条目 | 处理 | 原类别 | 结论 | 逐字强标记 | 原因 |")
    lines.append("|---|---|---|---|---|---|")
    for x in b["changes"]:
        marks = x["verbatim_strong_markers"] if x["verbatim_strong_markers"] != "{}" else "无"
        lines.append(f"| {mdc(x['item_id'])} | {mdc(x['change_kind'])} | "
                     f"{mdc(x['category_before'])} | {mdc(x['category_after'])} | "
                     f"{mdc(marks[:90])} | {mdc(x['reason'][:150])} |")
    lines.append("")
    lines.append("## 4. 实际优化了哪些内容")
    lines.append("")
    lines.append("- 归并键剔除 `fact_kind`（record_type 派生，非 PI 判据），避免同一物理事实因记录类型不同而无法汇总。")
    lines.append(f"- 冲突登记不再覆盖 `merge_status`（旧写法会把进了冲突组的多来源事实改标成 "
                 f"CONFLICT_MEMBER_KEPT_SEPARATE，使按标签统计的归并数少算；本轮 "
                 f"{an['merged_facts_all_tiers']} 条多来源事实中有 "
                 f"{an['multi_source_facts_in_conflict_group']} 条曾被覆盖）。"
                 "现冲突状态由独立字段 `conflict_state` 标注，并新增第 7 道闸门 MERGE_LABEL_CLOBBERED 钉死，"
                 f"改后标签对账 {an['facts_labelled_merged']} = {an['merged_facts_all_tiers']}。")
    lines.append("- 条件比较面 `cond_cmp_union` 取该事实全部来源（含被并伙伴）写明的条件维度，"
                 "冲突判定不再只看首条来源。")
    lines.append("- 单位等价按物理量而非书写：40 bar ≡ 4 MPa、1 eV ≡ 96.485 kJ·mol⁻¹、K→°C。")
    lines.append("- 指标名按 quantity_type > property_ref > feature_label > canonical_label > 原文短语取值；"
                 "命中多个模板时保留组合不择一。")
    lines.append("- 七类认知改类只承认原文逐字强标记，表述层改写命中的标记降为旁证，"
                 "杜绝「按改写句措辞改类」的旧口径。")
    lines.append("- LIMITATION 强标记剔除描述性形容词（`debilitating`/`suffers from` 等降为弱标记），"
                 "避免一句普通科研观点因形容词被误判成研究局限。")
    lines.append("- 新增改类护栏：推测语气标记（may/might/likely）不足以把作者宣告过的局限/空白/未来方向改判为科学假设；"
                 "引文无该类别标记但上游表述层有 ⇒ 登记 STATEMENT_MARKER_CONFLICT 并保留申报类别转专家。")
    lines.append("- FUTURE/GAP/CONTRIBUTION 词典补齐作者直接宣告的短语（pave the way、will+受益动词、"
                 "persistent/critical(common) issue、this work demonstrates、our … design、we extended），"
                 "属漏检修复而非放宽判据。")
    lines.append("- 认知条目链路按 record_id 末段与上游实体 ID 精确映射到本阶段 NRMF/NRM 命名空间，"
                 "同锚点事实另存 co_anchor 上下文关联，映射不上的上游 ID 原样保留。")
    lines.append("")
    lines.append("## 5. 未解决的问题（保留原状，不做猜测性修复）")
    lines.append("")
    sb = a["registry"]["sample_basis_breakdown"]
    lines.append(f"- 样品身份未定：{an['facts_without_sample_identity']} 条事实无规范化样品身份"
                 f"（原子层：文本无样品名 {sb.get('SAMPLE_UNRESOLVED', 0)} 条、条目无 sample_label "
                 f"{sb.get('R-F5:条目无 sample_label', 0)} 条、标签非单一样品身份 "
                 f"{sb.get('R-F5:item.sample_label 非单一样品身份（标签集合/通用称谓）', 0)} 条、"
                 f"文本同时出现多个样品名 {sb.get('R-F7:文本同时出现多个样品名 → 归属不确定，不选', 0)} 条）。")
    lines.append(f"- 归并前提强度：{an['merge_tier_stats'].get('premise_WEAK_NO_SHARED_DIM', 0)} 组归并双方没有共同写明的条件维度"
                 "（汇总依据仅身份+指标+数值），已标 WEAK_NO_SHARED_DIM 待专家复核。")
    lines.append(f"- 定性事实 {an['facts_qualitative']} 条无数值可归一；"
                 f"{an['facts_multi_value_token']} 条一句含多个数值 token 未择值（R-V1）。")
    lines.append(f"- 七类认知 {bn['unresolved_for_expert']} 条原文无逐字类别标记、"
                 f"{bn['weak_marker_only']} 条仅有弱标记，均保留申报类别进 `cognition_classification_changes.csv`。")
    lines.append(f"- {bn['voice_states'].get('SYSTEM_REPHRASED_UNVERIFIED', 0)} 条 statement 与原文重合度 <0.70，"
                 "标为系统改写待确认，未当作作者原话。")
    if inherited:
        lines.append(f"- 上游把 {len(inherited)} 条写成研究局限/研究空白/未来方向，但引文里没有该类逐字标记："
                     + "、".join(f"{mdc(x['item_id'])}（{x['category']}）" for x in inherited)
                     + "。本阶段不改类也不删条目，需专家核对引文选段是否完整。")
    if lr['rows_with_unmapped_legacy_ref']:
        lines.append(f"- 认知条目引用的上游事实 ID 属旧命名空间："
                     f"{lr['rows_with_unmapped_legacy_ref']} 条条目含未映射引用，去重后 "
                     f"{lr['distinct_legacy_fact_ids']} 个 `FACT-{DOC}-*` ID 无法对应本阶段 "
                     f"`NRMF-*` 事实（P02A 按 record_id 重建了事实），已原样保留在 `legacy_fact_ids`，"
                     "未伪造成链路。")
    else:
        lines.append(f"- 未发现引用旧命名空间 `FACT-{DOC}-*` 而未能对应本阶段 `NRMF-*` 事实的认知条目"
                     "（未映射引用 0 条）。")
    lines.append("")
    lines.append("## 6. 原始数据是否保持不变")
    lines.append("")
    p01_reg = json.loads((OUT / "entity_registry.json").read_text(encoding="utf-8"))
    ut = p01_reg.get("inputs_untouched") or []
    n_written = sum(1 for x in ut if x.get("written_during_this_run"))
    lines.append(f"- 是。P02A/P02B 只读输入，写入范围仅 "
                 f"`{OUT_REL}`。P01 对 {len(ut)} 项输入逐一算了 SHA256："
                 f"{prev_hash_clause(ut)}；{n_written} 项在本批次被写过"
                 "（明细见 `entity_registry.json.inputs_untouched`）；P02B 另对 "
                 "`epistemic_seven_items.jsonl` 与 `cognition_audit.csv` 记录 SHA256 "
                 "（见 `p02b_cognition_registry.json.inputs`）。")
    for x in b["registry"]["inputs"]:
        lines.append(f"  - `{x['name']}`：SHA256 {x['sha256'][:16]}…")
    src_seven = {x["item_id"]: x for x in c.seven_items}
    brk = sum(1 for r in b["rows"]
              if flat(src_seven[r["item_id"]]["evidence_quote"])
              != src_seven[r["item_id"]]["evidence_quote"])
    mismatch = sum(1 for r in b["rows"]
                   if r["evidence_quote"] != flat(src_seven[r["item_id"]]["evidence_quote"]))
    lines.append(f"- 引文逐字保留，仅折叠空白/断行：{brk} 条原文含断行或多空白，折叠后字符一致；"
                 f"落盘引文与折叠后原文不一致的条目 {mismatch} 条。"
                 "`EVIDENCE_QUOTE_LOSS` 闸门与被检数据用同一折叠口径。")
    lines.append("")
    lines.append("## 7. 闸门与旧形状落红对照")
    lines.append("")
    lines.append("| 阶段 | 闸门 | 干净形状 | 旧形状 | 变异 |")
    lines.append("|---|---|---|---|---|")
    for tag, res in (("P02A", a), ("P02B", b)):
        for x in res["selftest"]:
            if x.get("verdict", "").startswith("NOT_EXERCISABLE"):
                lines.append(f"| {tag} | {mdc(x['gate'])} | NOT_EXERCISABLE | NOT_EXERCISABLE | "
                             f"{mdc(x['verdict'])[:120]} |")
                continue
            lines.append(f"| {tag} | {mdc(x['gate'])} | "
                         f"{'落红' if x.get('clean_shape_fires') else '绿'} | "
                         f"{'落红' if x.get('old_shape_fires') else '未落红'} | {mdc(x.get('mutation') or '')[:120]} |")
    lines.append("")
    _na = [(tag, x["gate"]) for tag, res in (("P02A", a), ("P02B", b)) for x in res["selftest"]
           if str(x.get("verdict", "")).startswith("NOT_EXERCISABLE")]
    lines.append(f"- 对照行 {sum(len(r['selftest']) for r in (a, b))} 条，其中 NOT_EXERCISABLE "
                 f"{len(_na)} 条{('（' + '、'.join(f'{t}/{g}' for t, g in _na) + '）') if _na else ''}"
                 f"——这些闸门本批没有可用变异样本，**既不算通过也不算落红**。")
    lines.append("")
    lines.append(f"- P02A 闸门落红 {an['gate_rows_red']} 项；P02B 闸门落红 {bn['gate_rows_red']} 项。")
    lines.append("")
    lines.append("## 8. 下一阶段计划")
    lines.append("")
    lines.append("- P03：以本层 `NRMF-*` 事实与 `NRM-C-*` 认知条目为端点，整理样品→制备→表征→反应条件→性能→"
                 "观点/机理链条，复用已有关系并用规范化 ID 修复可明确关联，不同样品禁止误连。")
    lines.append("- P04：合并为最终档案 v2 与科研审查 HTML。")
    lines.append("")
    lines.append("## 9. 输入 / 输出文件")
    lines.append("")
    lines.append("输出：")
    for fn in ("canonical_facts.jsonl", "fact_evidence_mapping.csv", "fact_conflicts.csv",
               "p02a_facts_registry.json", "cognition_knowledge.jsonl",
               "cognition_classification_changes.csv", "p02b_cognition_registry.json",
               "P02_REPORT.md"):
        p = OUT / fn
        if p.exists():
            lines.append(f"- `{OUT_REL}{fn}` — {p.stat().st_size:,} 字节")
    (OUT / "P02_REPORT.md").write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")


# ============================================================ P03 科学关系整理
#
# 关系面（全部只读复用，不重新抽取）：
#   A 面 77 条 = P03.1 严格层 relations.jsonl（端点是 record_id）
#   B 面 45 条 = P03.1 candidate_relations.jsonl + P03.2.2 relation_audit.csv 逐条核查类别
#   C 面 76 条 = P03.1 unresolved.jsonl（未进严格层台账）
# 规范化面：P01 entity_registry（record_id→NRM-*）、P02A canonical_facts（record_id→NRMF-*）、
#           P02B cognition_knowledge（item_id→NRM-C-*）。

REL_STATUS_ZH = {
    "EXPLICIT": "显式：严格层已准入且两端可解析到规范化 ID",
    "CONTEXTUAL": "上下文：只有同元素跨句/同锚点共指，或端点未落进严格层",
    "WEAK": "弱：候选关系逐字同句共指，但受严格 Schema/融合准入限制未进严格层",
    "CANDIDATE": "候选：锚点在原文，但端点身份未被原文逐字支撑",
    "UNRESOLVED": "未决：端点存在性或类型不成立（原文与理由逐条保留）",
}

PREDICATE_ZH = {
    "HAS_COMPONENT": "含有组分", "SUPPORTED_ON": "负载于载体", "PREPARED_BY": "由…制备",
    "MODIFIED_BY": "被…改性", "INTERACTS_WITH_SUPPORT": "与载体相互作用",
    "HAS_FEATURE": "表征给出特征", "MEASURED_BY": "由…测得", "HAS_VALUE": "取值",
    "MEASURES": "度量", "ABOUT_SAMPLE": "关于样品", "CORRELATES_WITH": "与之相关",
    "SUPPORTED_BY": "由证据支持", "CHALLENGED_BY": "被证据质疑", "PROMOTED_BY": "被…促进",
    "MODIFIES": "改变", "LIMITED_BY": "受限于", "HAS_CONDITION": "反应条件为",
    "OBSERVED_IN": "在…中被观测", "SITE_OF": "发生在…位点",
}

# 「不把相关当因果」：只有作者直接宣告因果/改性的谓词才允许读作因果
CAUSAL_PREDICATES = {"PREPARED_BY", "MODIFIED_BY", "PROMOTED_BY", "MODIFIES", "LIMITED_BY",
                     "SITE_OF", "INTERACTS_WITH_SUPPORT"}

REC_TYPE_STAGE = {
    "CatalystSample": "SAMPLE", "Catalyst": "SAMPLE",
    "CatalystComponent": "PREPARATION", "Support": "PREPARATION", "Promoter": "PREPARATION",
    "PreparationProcess": "PREPARATION",
    "CharacterizationProcess": "CHARACTERIZATION", "CharacterizationFeature": "CHARACTERIZATION",
    "Evidence": "CHARACTERIZATION", "ConditionSet": "CONDITION",
    "PerformanceTest": "PERFORMANCE", "Measurement": "PERFORMANCE", "QuantityRecord": "PERFORMANCE",
    "PropertyObservation": "PERFORMANCE", "Observation": "PERFORMANCE",
    "Claim": "COGNITION", "MechanismConcept": "COGNITION", "OpenQuestion": "COGNITION",
    "AlternativeExplanation": "COGNITION",
}
ENT_LAYER_STAGE = {
    "SAMPLE": "SAMPLE", "COMPONENT": "PREPARATION", "PREPARATION_ROUTE": "PREPARATION",
    "PROCEDURE_DESCRIPTION": "PREPARATION", "COLUMN_HEADER_NOT_COMPONENT": "PREPARATION",
    "MEASUREMENT_METHOD": "CHARACTERIZATION", "MEASUREMENT_EVENT": "CHARACTERIZATION",
    "PERFORMANCE_TEST": "PERFORMANCE", "EXTERNAL_CONCEPT_NOT_COMPONENT": "COGNITION",
    "SURFACE_IS_STATEMENT_NOT_COMPONENT": "COGNITION",
}
CHAIN_STAGES = ["SAMPLE", "PREPARATION", "CHARACTERIZATION", "CONDITION", "PERFORMANCE", "COGNITION"]
CHAIN_STAGE_ZH = {"SAMPLE": "样品", "PREPARATION": "制备", "CHARACTERIZATION": "表征",
                  "CONDITION": "反应条件", "PERFORMANCE": "性能", "COGNITION": "观点与机理"}
EDGES = [
    ("E1", "样品→制备", "严格层 PREPARED_BY / MODIFIED_BY / HAS_COMPONENT / SUPPORTED_ON 直连"),
    ("E2", "制备→表征", "表征事件与该样品同锚点共现，或有关系直连样品/组分"),
    ("E3", "表征→反应条件", "表征事实/锚点原文写明测试条件"),
    ("E4", "反应条件→性能", "同一条性能事实内条件维度与数值齐备"),
    ("E5", "性能→观点及机理", "认知条目显式挂到该样品的性能事实，或同锚点共现"),
]
PERF_METRIC_HINTS = ("conversion", "selectivity", "tof", "yield", "activity", "turnover",
                     "rate", "conversion_percent")


def boundary_pat(surface: str) -> str:
    """整串匹配：左右不得贴着标识符字符，避免 `Pd/CeO2` 命中 `Ni-Pd/CeO2`、`CeO2` 命中 `Ni/CeO2`。"""
    return r"(?<![0-9A-Za-z\-/])" + re.escape(surface.strip()) + r"(?![0-9A-Za-z])"


def build_surface_index(pairs: list) -> list:
    """[(surface, target_id)] → 去重后的可匹配表（含编译好的整串正则）。"""
    out, seen = [], set()
    for s, tid in pairs:
        t = flat(s).strip()
        if len(t) < 3:
            continue
        key = (EF.surf_key(t), tid)
        if key in seen:
            continue
        seen.add(key)
        out.append((t, EF.surf_key(t), tid, re.compile(boundary_pat(t), re.I)))
    return out


def surface_hits(index: list, text: str) -> dict:
    """返回 {target_id: 命中的表面写法}；只认整串命中。"""
    t = flat(text)
    hits = {}
    for surf, _k, tid, pat in index:
        if pat.search(t):
            hits.setdefault(tid, surf)
    return hits


def json_list(v) -> list:
    """P03.2.2 审计表里的 JSON 串列 → 列表；解不开就原样保留一条，不静默丢。"""
    if isinstance(v, list):
        return [str(x) for x in v]
    if not v:
        return []
    try:
        d = json.loads(v)
    except Exception:
        return [str(v)]
    if isinstance(d, list):
        return [str(x) for x in d]
    return [str(d)]


def build_rel_index(c: Inputs, p01: dict, p02a: dict, p02b: dict) -> dict:
    ents = {e["canonical_id"]: e for e in p01["entities"]}
    facts = {f["fact_id"]: f for f in p02a["facts"]}
    cog_by_item = {r["item_id"]: r for r in p02b["rows"]}
    rec_by_id = {r["record_id"]: r for r in c.records}
    rec2ent, rec2fact = collections.defaultdict(set), collections.defaultdict(set)
    for e in p01["entities"]:
        for rid in e.get("member_record_ids") or []:
            rec2ent[rid].add(e["canonical_id"])
    for f in p02a["facts"]:
        for rid in list(f.get("record_ids") or []) + [s.get("record_id") for s in f["sources"]]:
            if rid:
                rec2fact[rid].add(f["fact_id"])

    ent_pairs, rec_pairs, cog_pairs = [], [], []
    for e in p01["entities"]:
        for s in [e["canonical_name"]] + list(e.get("alias_names") or []) + list(e.get("member_surface_forms") or []):
            ent_pairs.append((s, e["canonical_id"]))
    for r in c.records:
        rec_pairs.append((r.get("surface_form"), r["record_id"]))
        rec_pairs.append((r.get("canonical_label"), r["record_id"]))
    for row in p02b["rows"]:
        for s in (row.get("statement"), row.get("subject"), row.get("evidence_quote")):
            if len(EF.surf_key(s)) >= 12:
                cog_pairs.append((s, row["cognition_id"]))

    samples = {e["canonical_id"]: e for e in p01["entities"] if e.get("is_sample_identity")}
    sample_pairs = []
    for sid, e in samples.items():
        for s in [e["canonical_name"]] + list(e.get("alias_names") or []) + list(e.get("member_surface_forms") or []):
            sample_pairs.append((s, sid))

    # record → 样品身份（三条通道各自记 basis，互相独立可回溯）
    rec2sample = collections.defaultdict(dict)
    for sid, e in samples.items():
        for rid in e.get("member_record_ids") or []:
            rec2sample[rid][sid] = "R-L1:该记录本身就是规范化样品身份"
    for f in p02a["facts"]:
        sid = f.get("sample_id")
        if not sid:
            continue
        for rid in list(f.get("record_ids") or []) + [s.get("record_id") for s in f["sources"]]:
            if rid:
                rec2sample[rid].setdefault(sid, "R-L2:所在规范化事实的样品身份")

    idx = {
        "ents": ents, "facts": facts, "cog_by_item": cog_by_item, "rec_by_id": rec_by_id,
        "rec2ent": rec2ent, "rec2fact": rec2fact, "samples": samples,
        "ent_ix": build_surface_index(ent_pairs), "rec_ix": build_surface_index(rec_pairs),
        "cog_ix": build_surface_index(cog_pairs), "sample_ix": build_surface_index(sample_pairs),
        "rec2sample": rec2sample, "el2sample": collections.defaultdict(set),
        "c": c,
    }
    # 元素原文 → 提及的样品身份（整串命中；多样品同现则不指派）
    mention_count = collections.defaultdict(set)
    for doc, els in c.ir.items():
        for eid, el in els.items():
            hit = set(surface_hits(idx["sample_ix"], el.get("text")).keys())
            if len(hit) == 1:
                idx["el2sample"][eid] = hit
            mention_count[eid] = hit
    idx["el2sample_multi"] = {k: v for k, v in mention_count.items() if len(v) > 1}

    # 严格层关系把组分/载体/制备挂到主语样品
    for r in c.relations:
        subj = set(rec2sample.get(r.get("subject_ref") or "", {}))
        subj |= idx["el2sample"].get(next((a.get("element_id") for a in r.get("anchors") or []), ""), set())
        if not subj:
            continue
        for rid in (r.get("subject_ref"), r.get("object_ref")):
            rec = rec_by_id.get(rid or "")
            if rec and REC_TYPE_STAGE.get(rec["record_type"]) in ("PREPARATION", "CHARACTERIZATION",
                                                                 "PERFORMANCE", "CONDITION"):
                for sid in subj:
                    rec2sample[rid].setdefault(sid, "R-L3:经严格层关系从样品主语传导")
    return idx


def endpoint_of(idx: dict, ref: str, label: str) -> dict:
    """把一个关系端点解析到规范化 ID 面：实体 / 事实 / 认知条目 / 记录，并记 basis。"""
    ent, fact, cog, recs = set(), set(), set(), set()
    basis, notes = [], []
    ref = ref or ""
    lab = flat(label)
    if ref and ref in idx["rec_by_id"]:
        recs.add(ref)
        ent |= idx["rec2ent"].get(ref, set())
        fact |= idx["rec2fact"].get(ref, set())
        basis.append("R-L1:record_id 命中严格层记录")
    elif ref:
        notes.append(f"端点 record_id `{ref}` 不在本批 {len(idx['c'].records)} 条严格层记录里（旧命名空间），原样保留不伪造")
    if lab:
        ehit = surface_hits(idx["ent_ix"], lab)
        rhit = surface_hits(idx["rec_ix"], lab)
        chit = surface_hits(idx["cog_ix"], lab)
        exact = {tid for tid, s in ehit.items() if EF.surf_key(s) == EF.surf_key(lab)}
        if len(exact) == 1:
            ent |= exact
            basis.append("R-L2:端点写法与规范化实体名逐字一致")
        elif len(exact) > 1:
            notes.append(f"端点写法 `{lab[:40]}` 同时等于多个规范化实体 {sorted(exact)}，身份不唯一")
        else:
            rexact = {tid for tid, s in rhit.items() if EF.surf_key(s) == EF.surf_key(lab)}
            if len(rexact) == 1:
                recs |= rexact
                for rid in rexact:
                    ent |= idx["rec2ent"].get(rid, set())
                    fact |= idx["rec2fact"].get(rid, set())
                basis.append("R-L2:端点写法与严格层记录表面形式逐字一致")
            elif len(rexact) > 1:
                notes.append(f"端点写法 `{lab[:40]}` 逐字等于多条严格层记录 {sorted(rexact)[:4]}，身份不唯一")
            else:
                if len(ehit) == 1:
                    ent |= set(ehit)
                    basis.append("R-L2b:端点写法整串包含某个规范化实体名")
                elif len(ehit) > 1:
                    notes.append(f"端点写法 `{lab[:40]}` 整串命中多个规范化实体 {sorted(set(ehit))[:4]}，不指派")
                if not ent and len(rhit) == 1:
                    recs |= set(rhit)
                    for rid in set(rhit):
                        ent |= idx["rec2ent"].get(rid, set())
                        fact |= idx["rec2fact"].get(rid, set())
                    basis.append("R-L2b:端点写法整串包含某条严格层记录的表面形式")
                elif not ent and len(rhit) > 1:
                    notes.append(f"端点写法 `{lab[:40]}` 整串命中多条严格层记录，不指派")
                if len(chit) == 1:
                    cog |= set(chit)
                    basis.append("R-L2c:端点写法整串命中一条认知条目的原文")
                elif len(chit) > 1:
                    notes.append(f"端点写法 `{lab[:40]}` 整串命中多条认知条目，不指派")
    # 端点写成「数值+指标」时按规范化事实匹配（如 `45.9% conversion`）
    if not ent and not fact and lab:
        nums = set()
        for d in extract_values(lab):
            try:
                nums.add(round(float(d["value"]), 6))
            except (TypeError, ValueError):
                pass
        metric = norm_metric(lab)
        if nums and metric:
            hit = {fid for fid, f in idx["facts"].items()
                   if f["value_norm"] is not None and round(float(f["value_norm"]), 6) in nums
                   and (f["metric_canonical"] or "").lower().startswith(metric[:4].lower())}
            if len(hit) == 1:
                fact |= hit
                basis.append("R-L4:按数值+指标命中唯一规范化事实")
            elif len(hit) > 1:
                notes.append(f"数值 {sorted(nums)} + 指标 `{metric}` 命中 {len(hit)} 条事实，未择一")
    samples = set()
    sample_basis = []
    for rid in recs:
        for sid, b in idx["rec2sample"].get(rid, {}).items():
            samples.add(sid)
            sample_basis.append(b)
    for fid in fact:
        sid = idx["facts"][fid].get("sample_id")
        if sid:
            samples.add(sid)
            sample_basis.append("R-L2:所在规范化事实的样品身份")
    for eid in ent:
        if eid in idx["samples"]:
            samples.add(eid)
            sample_basis.append("R-L1:该端点即规范化样品身份")
    stages = set()
    for rid in recs:
        st = REC_TYPE_STAGE.get(idx["rec_by_id"][rid]["record_type"])
        if st:
            stages.add(st)
    for eid in ent:
        st = ENT_LAYER_STAGE.get(idx["ents"][eid]["canonical_layer"])
        if st:
            stages.add(st)
    for fid in fact:
        f = idx["facts"][fid]
        mk = (f["metric_canonical"] or "").lower()
        st = REC_TYPE_STAGE.get((f["sources"][0]["record_type"] if f["sources"] else ""), "")
        stages.add("PERFORMANCE" if any(h in mk for h in PERF_METRIC_HINTS) else (st or "PERFORMANCE"))
    if cog:
        stages.add("COGNITION")
    return {
        "raw_ref": ref, "raw_label": lab,
        "entity_ids": sorted(ent), "fact_ids": sorted(fact),
        "cognition_ids": sorted(cog), "record_ids": sorted(recs),
        "sample_ids": sorted(samples), "sample_basis": sorted(set(sample_basis)),
        "stages": sorted(stages) or ["UNCHAINED"],
        "resolved": bool(ent or fact or cog or recs),
        "resolution_basis": basis, "resolution_notes": notes,
        "canonical_ids": sorted(ent | fact | cog),
    }


def anchor_rows(c: Inputs, anchors: list, face: str) -> list:
    """把关系自带的锚点逐条转成映射行，并回盘核验引文是否真在该元素原文里。"""
    rows = []
    for a in anchors or []:
        eid = a.get("element_id")
        doc = a.get("document_id") or DOC
        text = c.element_text(doc, eid)
        quote = flat(a.get("quote"))
        if quote:
            vk = EF.surf_key(quote)
            verbatim = bool(vk) and vk in EF.surf_key(text)
            basis = "VERBATIM_SUBSTRING" if verbatim else "QUOTE_NOT_IN_ELEMENT_TEXT"
        else:
            verbatim, basis = False, "LOCATOR_ONLY" if a.get("locator") else "NO_QUOTE"
        rows.append({
            "source_face": face, "document_id": doc, "element_id": eid or "",
            "page": a.get("page"), "locator": a.get("locator") or "",
            "quote": quote, "verbatim": verbatim, "match_basis": basis,
            "element_found": bool(text),
        })
    return rows


def gate_relation_input_not_conserved(raw_rows: list, mapping: list) -> dict:
    """守恒按「每条原始关系是否在映射里出现」判；映射是关系×锚点粒度，多锚点不算重复。"""
    seen = {x["raw_id"] for x in mapping}
    raw_ids = {x["raw_id"] for x in raw_rows}
    dup = [k for k, v in collections.Counter(x["raw_id"] for x in raw_rows).items() if v > 1]
    return {
        "missing_raw_relations": sorted(raw_ids - seen),
        "phantom_raw_relations": sorted(seen - raw_ids),
        "duplicated_raw_ids": sorted(dup),
        "n_missing": len(raw_ids - seen),
        "n_phantom": len(seen - raw_ids),
        "n_duplicated": len(dup),
    }


def gate_cross_sample_relation(rows: list) -> list:
    """两端样品身份都明确且不相交 ⇒ 禁止判成可读取的关联（不同样品禁止误连）。"""
    bad = []
    for r in rows:
        if r["status"] not in ("EXPLICIT", "CONTEXTUAL", "WEAK"):
            continue
        s1, s2 = set(r["subject"]["sample_ids"]), set(r["object"]["sample_ids"])
        if s1 and s2 and not (s1 & s2) and not r["shared_anchor_element_ids"]:
            bad.append(r["relation_id"])
    return bad


def gate_duplicate_canonical_triples(rows: list) -> list:
    """未决行按设计没有归并键（R-L7 逐条单独成行），空键不得算成「同三元组未归并」。"""
    keys = collections.Counter(r["merge_key"] for r in rows if r["merge_key"])
    return [k for k, v in keys.items() if v > 1]


def gate_relation_without_anchor(rows: list) -> list:
    return [r["relation_id"] for r in rows
            if r["status"] in ("EXPLICIT", "CONTEXTUAL", "WEAK") and not r["anchors"]]


def gate_raw_endpoint_not_kept(rows: list, raw_rows: list) -> list:
    kept = {r["relation_id"]: {f["raw_id"]: f for f in r["raw_faces"]} for r in rows}
    bad = []
    for x in raw_rows:
        rid = x.get("in_canonical_relation_id") or ""
        if not rid:
            continue
        f = kept.get(rid, {}).get(x["raw_id"])
        if not f:
            bad.append(f"{rid} 的 raw_faces 里没有原始关系 `{x['raw_id']}`")
            continue
        for side in ("subject", "object"):
            for key in ("ref", "label"):
                v = x["endpoints"].get(side, {}).get(key) or ""
                if v and v != f.get(f"{side}_{key}", ""):
                    bad.append(f"{rid}←{x['raw_id']} 的原始端点 `{side}.{key}={v[:30]}` 未原样保留")
    return bad


def gate_status_out_of_domain(rows: list) -> list:
    return [r["relation_id"] for r in rows if r["status"] not in REL_STATUS_ZH]


def gate_candidate_upgraded_without_strict(rows: list) -> list:
    return [r["relation_id"] for r in rows if r["status"] == "EXPLICIT" and not r["has_strict_source"]]


def gate_chain_edge_overclaimed(chains: list) -> list:
    bad = []
    for ch in chains:
        for eid, _zh, _rule in EDGES:
            e = ch["edges"][eid]
            if e["status"] in ("EXPLICIT", "CONTEXTUAL") and not e["evidence_ids"]:
                bad.append(f"{ch['chain_id']}:{eid}")
    return bad


def gate_chain_sample_not_conserved(chains: list, idx: dict) -> list:
    got = {ch["sample_id"] for ch in chains}
    return sorted(set(idx["samples"]) - got)


def run_gate_selftest_p03(rows: list, raw_rows: list, mapping: list, chains: list, idx: dict) -> list:
    """每道闸门夹一次「干净形状 vs 旧形状」，旧形状必须落红，否则该闸门是恒绿的。"""
    out = []

    def record(gate, clean, old, mut):
        out.append({"gate": gate, "clean_shape_fires": bool(clean), "old_shape_fires": bool(old),
                    "mutation": mut, "mutation_source": f"{SRC_TAG}_RELATIONS",
                    "verdict": "PASS（旧形状落红）" if (not clean and old) else
                    ("NOT_EXERCISABLE" if not old else "FAIL（判据恒真）")})

    def na(gate, why):
        out.append({"gate": gate, "clean_shape_fires": False, "old_shape_fires": False,
                    "mutation": f"NOT_EXERCISABLE：{why}", "mutation_source": "NONE",
                    "verdict": f"NOT_EXERCISABLE（{why}）"})

    # 1) 输入守恒
    cons = gate_relation_input_not_conserved(raw_rows, mapping)
    dropped = [x for x in mapping if x["raw_id"] != mapping[-1]["raw_id"]]
    record("RELATION_INPUT_NOT_CONSERVED", cons["n_missing"] + cons["n_duplicated"],
           gate_relation_input_not_conserved(raw_rows, dropped)["n_missing"],
           f"从证据映射里删掉最后一条原始关系 `{mapping[-1]['raw_id']}` 后重算")

    # 2) 跨样品误连
    cross = gate_cross_sample_relation(rows)
    tgt = next((i for i, r in enumerate(rows)
                if r["status"] == "EXPLICIT" and r["subject"]["sample_ids"] and r["object"]["sample_ids"]), None)
    if tgt is None:
        na("CROSS_SAMPLE_RELATION", "盘上没有两端都带样品身份的显式关系可改")
    else:
        m = copy.deepcopy(rows)
        other = [s for s in idx["samples"] if s not in set(m[tgt]["object"]["sample_ids"])]
        m[tgt]["subject"]["sample_ids"] = [other[0]]
        m[tgt]["shared_anchor_element_ids"] = []
        record("CROSS_SAMPLE_RELATION", bool(cross), bool(gate_cross_sample_relation(m)),
               f"把 `{m[tgt]['relation_id']}` 主语样品改成另一样品 `{other[0]}` 并清掉同锚点证据")

    # 3) 同三元组未归并
    dup = gate_duplicate_canonical_triples(rows)
    src = next((r for r in rows if r["merge_key"]), None)
    if src is None:
        na("DUPLICATE_CANONICAL_TRIPLE", "盘上没有带归并键的规范化关系可复制")
    else:
        m = rows + [dict(copy.deepcopy(src), relation_id=src["relation_id"] + "-COPY")]
        record("DUPLICATE_CANONICAL_TRIPLE", bool(dup), bool(gate_duplicate_canonical_triples(m)),
               f"复制 `{src['relation_id']}`（{src['predicate']} 同三元组 `{src['merge_key'][:40]}…`）为第二条规范化关系")

    # 4) 无锚点的显式关系
    noanch = gate_relation_without_anchor(rows)
    m = copy.deepcopy(rows)
    tgt = next((i for i, r in enumerate(m) if r["status"] == "EXPLICIT" and r["anchors"]), None)
    if tgt is None:
        na("RELATION_WITHOUT_ANCHOR", "盘上没有带锚点的显式关系可清空")
    else:
        rid = m[tgt]["relation_id"]
        m[tgt]["anchors"] = []
        record("RELATION_WITHOUT_ANCHOR", bool(noanch), bool(gate_relation_without_anchor(m)),
               f"把 `{rid}` 的全部原文锚点清空，使其成为无证据的显式关系")

    # 5) 原始端点写法丢失
    lost = gate_raw_endpoint_not_kept(rows, raw_rows)
    m = copy.deepcopy(rows)
    e = next((x for x in raw_rows if x.get("in_canonical_relation_id")), None)
    if not e:
        na("RAW_ENDPOINT_NOT_KEPT", "没有已归并进规范化关系的原始端点写法可抹")
    else:
        rid = e["in_canonical_relation_id"]
        tgt = next((i for i, r in enumerate(m) if r["relation_id"] == rid), None)
        side, key = ("subject", "ref") if e["endpoints"]["subject"]["ref"] else ("subject", "label")
        hit = next((f for f in m[tgt]["raw_faces"] if f["raw_id"] == e["raw_id"]), None)
        if hit is None:
            na("RAW_ENDPOINT_NOT_KEPT", f"规范化关系 `{rid}` 的 raw_faces 里没有 `{e['raw_id']}`")
        else:
            del hit[f"{side}_{key}"]
            record("RAW_ENDPOINT_NOT_KEPT", bool(lost),
                   bool(gate_raw_endpoint_not_kept(m, raw_rows)),
                   f"把 `{rid}` 里原始关系 `{e['raw_id']}` 的端点 `{side}.{key}="
                   f"{(e['endpoints'][side][key] or '')[:30]}` 删掉")

    # 6) 候选关系被冒充成严格层已准入
    upgraded = gate_candidate_upgraded_without_strict(rows)
    m = copy.deepcopy(rows)
    tgt = next((i for i, r in enumerate(m)
                if not r["has_strict_source"] and r["anchors"]), None)
    if tgt is None:
        na("CANDIDATE_UPGRADED_TO_EXPLICIT", "盘上没有非严格层来源的关系可升格")
    else:
        before, rid = m[tgt]["status"], m[tgt]["relation_id"]
        m[tgt]["status"] = "EXPLICIT"
        record("CANDIDATE_UPGRADED_TO_EXPLICIT", bool(upgraded),
               bool(gate_candidate_upgraded_without_strict(m)),
               f"把只有候选/未决来源的 `{rid}`（原状态 {before}）直接标成 EXPLICIT")

    # 7) 链条环节空口声明
    over = gate_chain_edge_overclaimed(chains)
    m = copy.deepcopy(chains)
    tgt = next(((i, eid) for i, ch in enumerate(m) for eid, _z, _r in EDGES
                if m[i]["edges"][eid]["status"] != "EXPLICIT"), None)
    if tgt is None:
        na("CHAIN_EDGE_OVERCLAIMED", "盘上没有可被改判的链条环节")
    else:
        i, eid = tgt
        before = m[i]["edges"][eid]["status"]
        m[i]["edges"][eid]["status"] = "EXPLICIT"
        m[i]["edges"][eid]["evidence_ids"] = []
        record("CHAIN_EDGE_OVERCLAIMED", bool(over), bool(gate_chain_edge_overclaimed(m)),
               f"把 `{m[i]['chain_id']}` 的环节 `{eid}`（原 {before}）标成 EXPLICIT 却不给任何证据 ID")

    # 8) 引入六态之外的终态（PI 禁止 NEEDS_REVIEW 这类中间终态）
    ood = gate_status_out_of_domain(rows)
    if not rows:
        na("STATUS_OUT_OF_DOMAIN", "本批无关系行可改写终态")
    else:
        m = copy.deepcopy(rows)
        m[0]["status"] = "NEEDS_REVIEW"
        record("STATUS_OUT_OF_DOMAIN", bool(ood), bool(gate_status_out_of_domain(m)),
               f"把 `{m[0]['relation_id']}` 的状态写成域外值 `NEEDS_REVIEW`")

    # 9) 链条漏掉某个规范化样品
    miss = gate_chain_sample_not_conserved(chains, idx)
    if not chains:
        na("CHAIN_SAMPLE_NOT_CONSERVED", "本批无样品—实验链条行")
        return out
    m = chains[:-1]
    record("CHAIN_SAMPLE_NOT_CONSERVED", bool(miss),
           bool(gate_chain_sample_not_conserved(m, idx)),
           f"从链条表删掉最后一个样品 `{chains[-1]['sample_id']}` 后重算")
    return out


def run_p03(c: Inputs, p01: dict, p02a: dict, p02b: dict) -> dict:
    idx = build_rel_index(c, p01, p02a, p02b)
    # P03.2 的逐条核查表只在 FU003 批内存在：缺件时按「无继承核查行」处理，不补造也不报错
    audit_rows = csv_rows(QUALITY / "relation_audit.csv")
    audit = {i + 1: r for i, r in enumerate(audit_rows)}
    p033_rows = csv_rows(FINAL_P033 / "final_relations.csv")
    p033_by_rel = {}
    for r in p033_rows:
        if r["relation_id"]:
            p033_by_rel.setdefault(r["relation_id"], r)
        if r["predicate"] and r["subject_label"] and r["source"].startswith("P03.1 候选"):
            p033_by_rel.setdefault("CAND|" + r["predicate"] + "|" + r["subject_label"] + "|" + r["object_label"], r)

    raw_rows, groups = [], collections.OrderedDict()
    align_mismatch, audit_hits = [], 0

    def merge_key(pred, s, o):
        ks = ",".join(s["canonical_ids"]) or ("RAW:" + EF.surf_key(s["raw_label"] or s["raw_ref"]))
        ko = ",".join(o["canonical_ids"]) or ("RAW:" + EF.surf_key(o["raw_label"] or o["raw_ref"]))
        return f"{pred}|{ks}|{ko}"

    # ---- A 面：77 条严格层关系
    for n, r in enumerate(c.relations, 1):
        subj = endpoint_of(idx, r.get("subject_ref"), "")
        # 严格层端点没有 label 字段，用记录表面形式补上
        rec = idx["rec_by_id"].get(r.get("subject_ref") or "")
        subj["raw_label"] = flat(rec.get("surface_form")) if rec else ""
        obj = endpoint_of(idx, r.get("object_ref"), "")
        reco = idx["rec_by_id"].get(r.get("object_ref") or "")
        obj["raw_label"] = flat(reco.get("surface_form")) if reco else ""
        an = anchor_rows(c, r.get("anchors"), "A:严格层关系")
        raw_rows.append({
            "raw_id": "A|" + r["relation_id"], "face": "A:严格层关系（relations.jsonl）", "seq": n,
            "relation_id": r["relation_id"], "predicate": r["predicate"],
            "endpoints": {"subject": {"ref": r.get("subject_ref") or "", "label": subj["raw_label"]},
                          "object": {"ref": r.get("object_ref") or "", "label": obj["raw_label"]}},
            "anchors": an, "subject": subj, "object": obj, "original": r,
            "extra": {"qualifiers": r.get("qualifiers"), "origin": r.get("origin"),
                      "profile_id": r.get("profile_id"), "lineage": r.get("lineage"),
                      "row_uid": r.get("row_uid"), "chunk_id": r.get("chunk_id")},
        })

    # ---- B 面：45 条候选关系（复用 P03.2.2 逐条核查）
    for i, r in enumerate(c.candidates, 1):
        subj = endpoint_of(idx, "", r.get("subject_label"))
        obj = endpoint_of(idx, "", r.get("object_label"))
        a = audit.get(i) or {}
        if a and (a.get("subject_label", "") != flat(r.get("subject_label"))
                  or a.get("predicate") != r.get("predicate")):
            align_mismatch.append({"candidate_no": i, "audit_id": a.get("audit_id"),
                                   "candidate": [r.get("subject_label"), r.get("predicate")],
                                   "audit": [a.get("subject_label"), a.get("predicate")]})
        else:
            audit_hits += 1
        an = anchor_rows(c, r.get("anchors"), "B:候选关系（candidate_relations.jsonl）")
        raw_rows.append({
            "raw_id": f"B#{i}|" + str(r.get("predicate")), "face": "B:候选关系（candidate_relations.jsonl）",
            "seq": i,
            "relation_id": "", "predicate": r.get("predicate") or "",
            "endpoints": {"subject": {"ref": "", "label": flat(r.get("subject_label"))},
                          "object": {"ref": "", "label": flat(r.get("object_label"))}},
            "anchors": an, "subject": subj, "object": obj, "original": r,
            "extra": {"qualifiers": r.get("qualifiers"), "statement": r.get("statement"),
                      "reason_declared": r.get("reason"), "call_id": r.get("call_id"),
                      "k_module": r.get("k_module"), "k_field": r.get("k_field"),
                      "audit_id": a.get("audit_id"), "audit_class": a.get("audit_class"),
                      "class_reason": a.get("class_reason"), "co_mention": a.get("co_mention"),
                      "endpoint_type_check": a.get("endpoint_type_check"),
                      "same_triple_already_strict": a.get("same_triple_already_strict"),
                      "duplicate_of": a.get("duplicate_of"),
                      "expected_object_family": a.get("expected_object_family"),
                      "found_object_family": a.get("found_object_family"),
                      "object_strict_hits": a.get("object_strict_hits")},
        })

    # ---- C 面：76 条未进严格层台账（10 种异构行形状，逐类按实际字段取，不猜）
    for i, u in enumerate(c.unresolved, 1):
        row = u.get("row") or {}
        rel = row.get("relation") if isinstance(row.get("relation"), dict) else {}
        qual = rel.get("qualifiers") if isinstance(rel.get("qualifiers"), dict) else {}
        pred = row.get("predicate") or rel.get("predicate") or ""
        subj_ref = rel.get("subject_ref") or ""
        obj_ref = rel.get("object_ref") or ""
        subj_lab = flat(qual.get("subject_label") or row.get("subject_description") or "")
        obj_lab = flat(qual.get("object_label") or row.get("object_description") or "")
        subj = endpoint_of(idx, subj_ref, subj_lab)
        obj = endpoint_of(idx, obj_ref, obj_lab)
        sa = row.get("source_anchor")
        anchors = (row.get("source_anchors")
                   or ([sa] if isinstance(sa, dict) else [])
                   or (rel.get("source_anchors") if isinstance(rel.get("source_anchors"), list) else []))
        an = anchor_rows(c, anchors, "C:未进严格层台账（unresolved.jsonl）")
        detail = row.get("details") or row.get("detail") or row.get("message") or row.get("note") or ""
        rid = row.get("relation_id") or rel.get("relation_id") or ""
        raw_rows.append({
            "raw_id": f"C#{i}|" + str(row.get("unresolved_id") or row.get("task_id") or rid),
            "face": "C:未进严格层台账（unresolved.jsonl）", "seq": i,
            "relation_id": rid, "predicate": pred,
            "endpoints": {"subject": {"ref": subj_ref, "label": subj_lab},
                          "object": {"ref": obj_ref, "label": obj_lab}},
            "anchors": an, "subject": subj, "object": obj, "original": u,
            "extra": {"task_id": row.get("task_id") or "",
                      "unresolved_id": row.get("unresolved_id") or "",
                      "reason": row.get("reason") or "", "detail": flat(detail),
                      "claim_text": flat(row.get("claim_text") or ""),
                      "endpoint_descriptions": row.get("endpoint_descriptions"),
                      "subject_type": row.get("subject_type") or rel.get("unresolved_target_type"),
                      "object_type": row.get("object_type"),
                      "mapping_status": rel.get("mapping_status"),
                      "row_shape": ",".join(sorted(row.keys())),
                      "qualifiers": rel.get("qualifiers"),
                      "profile_id": u.get("profile_id"), "chunk_id": u.get("chunk_id"),
                      "document_id": u.get("document_id") or ""},
        })

    # ---- 归并键 + P03.2.2 判 E 的并入（先算自然键，再按核查表点名重定向）
    by_raw = {x["raw_id"]: x for x in raw_rows}
    audit2raw = {x["extra"].get("audit_id"): x["raw_id"] for x in raw_rows if x["face"][0] == "B"}
    for x in raw_rows:
        x["audit_class"] = (x["extra"].get("audit_class") or "").strip()
        x["attached_by"] = ""
        x["in_canonical_relation_id"] = ""
        x["merge_key_natural"] = (merge_key(x["predicate"], x["subject"], x["object"])
                                  if (x["predicate"] and x["face"][0] != "C") else "")

    def attach_key(x, depth=0):
        """R-L2e：核查表点名「严格层已存在同三元组」的候选并入那条严格层关系；找不到就不并。"""
        if x["face"][0] != "B" or x["audit_class"] != "E" or depth > 3:
            return ""
        for sid in json_list(x["extra"].get("same_triple_already_strict")):
            t = by_raw.get("A|" + sid)
            if t is not None and t["merge_key_natural"]:
                x["attached_by"] = "P032-E→严格层 " + sid
                return t["merge_key_natural"]
        t = by_raw.get(audit2raw.get(x["extra"].get("duplicate_of") or "", ""))
        if t is not None and t["raw_id"] != x["raw_id"]:
            k = t["merge_key_natural"] or attach_key(t, depth + 1)
            if k:
                x["attached_by"] = "P032-E→重复候选 " + t["raw_id"]
                return k
        return ""

    for x in raw_rows:
        if x["face"][0] == "C":
            x["merge_key"] = ""
            continue
        x["merge_key"] = attach_key(x) or x["merge_key_natural"]
        if x["merge_key"]:
            groups.setdefault(x["merge_key"], []).append(x)

    canonical, cand_rows = [], []
    status_seq = 0
    r_l5_guarded = []

    def pick_status(xs):
        """一组原始关系 → 规范化状态：严格层优先，其余按 P03.2.2 核查类别落档，不做二次猜测。"""
        faces = {x["face"][0] for x in xs}
        if "A" in faces:
            base = next(x for x in xs if x["face"][0] == "A")
            merged = [x["raw_id"] for x in xs if x["face"][0] != "A"]
            reason = "严格层已准入，端点解析到规范化 ID"
            if merged:
                reason += f"；P03.2.2 判 E 点名与本条同三元组的 {len(merged)} 条候选并入（原文各自保留）"
            return "EXPLICIT", reason, base, faces
        base = xs[0]
        cls = base["audit_class"]
        etc = base["extra"].get("endpoint_type_check") or ""
        resolved = base["subject"]["resolved"] and base["object"]["resolved"]
        if cls == "A":
            return ("WEAK" if resolved else "CONTEXTUAL"), (
                "P03.2.2 判 A：两端都在严格层、同句逐字共指，但未进严格层（受 Schema/融合准入限制）；"
                + ("端点已解析到规范化 ID，作弱关联可读" if resolved else "端点未解析到规范化 ID，只到上下文级")
            ), base, faces
        if cls == "B":
            return "CONTEXTUAL", "P03.2.2 判 B：两端都在严格层，但只在同一元素的不同句子中共指，跨句关联需人工确认", base, faces
        if cls == "C":
            return "CANDIDATE", "P03.2.2 判 C：锚点元素在 IR 里，但端点名未被该元素原文逐字提及，身份待确认", base, faces
        if cls == "D":
            return "UNRESOLVED", "P03.2.2 判 D：至少一个端点在严格层与 VALID 条目里都解析不到，存在性不成立", base, faces
        if cls == "E":
            return ("WEAK" if resolved else "CANDIDATE"), (
                "P03.2.2 判 E：核查称严格层已有同三元组，但其点名的 relation_id 未出现在本批 77 条严格层关系里，"
                "故无严格层来源，按 R-L9 不升格为 EXPLICIT"), base, faces
        if etc and etc != "OK":
            return "UNRESOLVED", f"P03.2.2 端点类型核查不通过：{etc}", base, faces
        return "CANDIDATE", "上游无逐条核查类别，按候选保留（未做二次判断，不升格）", base, faces

    def raw_faces_of(xs):
        """规范化关系逐条记下每一条来源原始关系的原始端点写法（原样，不改写不截断）。"""
        return [{"raw_id": x["raw_id"], "face": x["face"], "relation_id": x["relation_id"],
                 "predicate": x["predicate"],
                 "subject_ref": x["endpoints"]["subject"]["ref"],
                 "subject_label": x["endpoints"]["subject"]["label"],
                 "object_ref": x["endpoints"]["object"]["ref"],
                 "object_label": x["endpoints"]["object"]["label"],
                 "merge_key_natural": x["merge_key_natural"], "attached_by": x["attached_by"],
                 "anchor_element_ids": [a["element_id"] for a in x["anchors"] if a["element_id"]]}
                for x in xs]

    for key, xs in groups.items():
        xs.sort(key=lambda z: (z["face"][0], z["seq"]))
        status, reason, base, faces = pick_status(xs)
        subj, obj = base["subject"], base["object"]
        # 同锚点：某个锚点元素的原文同时逐字提到两端（或其所属同一样品）
        shared = []
        s_ent, o_ent = set(subj["entity_ids"]), set(obj["entity_ids"])
        s_sam, o_sam = set(subj["sample_ids"]), set(obj["sample_ids"])
        for a in base["anchors"] or []:
            eid = a["element_id"]
            if not eid:
                continue
            ment = set(surface_hits(idx["ent_ix"], idx["c"].element_text(a["document_id"], eid)))
            el_sam = idx["el2sample"].get(eid, set())
            if (s_ent & ment and o_ent & ment) or (s_sam & el_sam and o_sam & el_sam):
                shared.append(eid)
        if status in ("EXPLICIT", "CONTEXTUAL", "WEAK") and s_sam and o_sam and not (s_sam & o_sam) and not shared:
            r_l5_guarded.append({
                "relation_id": f"NRMREL-{status_seq + 1:04d}", "predicate": base["predicate"],
                "was": status, "subject_samples": sorted(s_sam), "object_samples": sorted(o_sam),
                "shared_anchor_element_ids": shared, "raw_ids": [x["raw_id"] for x in xs],
                "has_strict_source": "A" in faces})
            status = "UNRESOLVED"
            reason = ("R-L5 跨样品护栏：两端各自归属不同规范化样品，且没有同一锚点元素原文同时提到两端，"
                      "按「不同样品禁止误连」不判为可读取关联；原始关系与逐条理由完整保留")
        status_seq += 1
        rid = f"NRMREL-{status_seq:04d}"
        anchors = base["anchors"] or []
        for x in xs:
            x["in_canonical_relation_id"] = rid
        causal = ("作者直接陈述的因果/制备/改性关系" if base["predicate"] in CAUSAL_PREDICATES
                  and status in ("EXPLICIT", "WEAK") else
                  "证据只支持共现/归属，不得读作因果（R-L6）")
        rules = ["R-L1" if "A" in faces else "R-L2"]
        if subj["sample_basis"] or obj["sample_basis"]:
            rules.append("R-L3")
        if any("R-L4" in b for b in subj["resolution_basis"] + obj["resolution_basis"]):
            rules.append("R-L4")
        if reason.startswith("R-L5"):
            rules.append("R-L5")
        rules.append("R-L6")
        if any(x["attached_by"] for x in xs):
            rules.append("R-L2e")
        canonical.append({
            "relation_id": rid, "predicate": base["predicate"],
            "predicate_zh": PREDICATE_ZH.get(base["predicate"], base["predicate"]),
            "merge_key": key, "status": status, "status_zh": REL_STATUS_ZH[status],
            "status_reason": reason, "causal_reading": causal,
            "subject": subj, "object": obj,
            "sample_ids": sorted(s_sam | o_sam),
            "shared_anchor_element_ids": shared,
            "anchors": anchors,
            "element_ids": sorted({a["element_id"] for a in anchors if a["element_id"]}),
            "pages": sorted({a["page"] for a in anchors if a.get("page") is not None}),
            "verbatim_anchor": any(a["verbatim"] for a in anchors),
            "source_faces": sorted({x["face"] for x in xs}),
            "has_strict_source": "A" in faces,
            "raw_faces": raw_faces_of(xs),
            "raw_relation_ids": [x["raw_id"] for x in xs],
            "raw_relation_count": len(xs),
            "upstream": {"p033_tier": (p033_by_rel.get(base["relation_id"])
                                       or p033_by_rel.get("CAND|" + base["predicate"] + "|"
                                                           + flat(xs[0]["endpoints"]["subject"]["label"]) + "|"
                                                           + flat(xs[0]["endpoints"]["object"]["label"]))
                                       or {}).get("tier", ""),
                         "audit_class": base["audit_class"],
                         "class_reason": base["extra"].get("class_reason", ""),
                         "co_mention": base["extra"].get("co_mention", ""),
                         "same_triple_already_strict": base["extra"].get("same_triple_already_strict", ""),
                         "duplicate_of": base["extra"].get("duplicate_of", "")},
            "qualifiers": base["extra"].get("qualifiers"),
            "statement": base["extra"].get("statement", ""),
            "rule_ids": rules,
        })

    # C 面逐条单独成行（R-L7：没有可归并的严格三元组，不与 A/B 面并条）
    for x in [z for z in raw_rows if z["face"][0] == "C"]:
        status_seq += 1
        rid = f"NRMREL-{status_seq:04d}"
        x["in_canonical_relation_id"] = rid
        anchors = x["anchors"] or []
        canonical.append({
            "relation_id": rid, "predicate": x["predicate"] or "NO_PREDICATE",
            "predicate_zh": PREDICATE_ZH.get(x["predicate"], "未给出谓词"),
            "merge_key": "", "status": "UNRESOLVED", "status_zh": REL_STATUS_ZH["UNRESOLVED"],
            "status_reason": f"上游台账记为未进严格层：{x['extra'].get('reason', '')}",
            "causal_reading": "未成立的关系，只登记原文与理由，不读作因果",
            "subject": x["subject"], "object": x["object"],
            "sample_ids": sorted(set(x["subject"]["sample_ids"]) | set(x["object"]["sample_ids"])),
            "shared_anchor_element_ids": [], "anchors": anchors,
            "element_ids": sorted({a["element_id"] for a in anchors if a["element_id"]}),
            "pages": sorted({a["page"] for a in anchors if a.get("page") is not None}),
            "verbatim_anchor": any(a["verbatim"] for a in anchors),
            "source_faces": [x["face"]], "has_strict_source": False,
            "raw_faces": raw_faces_of([x]),
            "raw_relation_ids": [x["raw_id"]], "raw_relation_count": 1,
            "upstream": {"p033_tier": "UNRESOLVED", "audit_class": "",
                         "class_reason": x["extra"].get("reason", ""), "co_mention": "",
                         "same_triple_already_strict": "", "duplicate_of": ""},
            "qualifiers": x["extra"].get("qualifiers"),
            "statement": x["extra"].get("claim_text") or x["extra"].get("detail", ""),
            "rule_ids": ["R-L7"],
        })

    canonical.sort(key=lambda r: r["relation_id"])

    # ---- 候选清单（B 面逐条处置）
    for i, x in enumerate([z for z in raw_rows if z["face"][0] == "B"], 1):
        rid = x.get("in_canonical_relation_id") or ""
        row = next((r for r in canonical if r["relation_id"] == rid), None)
        merged = bool((row or {}).get("raw_relation_count", 0) > 1)
        cand_rows.append({
            "candidate_no": i, "audit_id": x["extra"].get("audit_id", ""), "raw_id": x["raw_id"],
            "predicate": x["predicate"],
            "subject_label": x["endpoints"]["subject"]["label"],
            "object_label": x["endpoints"]["object"]["label"],
            "subject_canonical": ",".join(x["subject"]["canonical_ids"]),
            "object_canonical": ",".join(x["object"]["canonical_ids"]),
            "subject_stage": ",".join(x["subject"]["stages"]),
            "object_stage": ",".join(x["object"]["stages"]),
            "resolution_basis": "；".join(x["subject"]["resolution_basis"] + x["object"]["resolution_basis"]),
            "resolution_note": "；".join(x["subject"]["resolution_notes"] + x["object"]["resolution_notes"]),
            "audit_class": x["audit_class"], "class_reason": x["extra"].get("class_reason", ""),
            "co_mention": x["extra"].get("co_mention", ""),
            "endpoint_type_check": x["extra"].get("endpoint_type_check", ""),
            "same_triple_already_strict": x["extra"].get("same_triple_already_strict", ""),
            "duplicate_of": x["extra"].get("duplicate_of", ""),
            "declared_reason": json.dumps(x["extra"].get("reason_declared"), ensure_ascii=False)
                               if x["extra"].get("reason_declared") else "",
            "disposition": ("" if not row else
                            ("MERGED_INTO_STRICT" if (merged and x["attached_by"].startswith("P032-E→严格层"))
                             else ("MERGED_INTO_CANONICAL" if merged else "KEPT_SEPARATE"))),
            "attached_by": x["attached_by"],
            "canonical_relation_id": rid,
            "status": (row or {}).get("status", ""),
            "why_not_strict": (row or {}).get("status_reason", ""),
            "statement": x["extra"].get("statement", ""),
            "element_ids": ",".join((row or {}).get("element_ids", [])),
            "pages": ",".join(str(p) for p in (row or {}).get("pages", [])),
        })

    # ---- 证据映射（规范化关系 × 原始关系 × 锚点）
    mapping = []
    no_anchor_raw = 0
    for r in canonical:
        for xid in r["raw_relation_ids"]:
            x = by_raw[xid]
            anchors = x["anchors"] or [{"document_id": "", "element_id": "", "page": None,
                                        "locator": "", "quote": "", "verbatim": False,
                                        "match_basis": "NO_ANCHOR_DECLARED", "element_found": False}]
            if not x["anchors"]:
                no_anchor_raw += 1
            for a in anchors:
                mapping.append({
                    "relation_id": r["relation_id"], "predicate": r["predicate"],
                    "status": r["status"], "raw_id": xid, "source_face": x["face"],
                    "raw_relation_id": x.get("relation_id", ""),
                    "attached_by": x["attached_by"], "merge_key_natural": x["merge_key_natural"],
                    "subject_raw_ref": x["endpoints"]["subject"]["ref"],
                    "subject_raw_label": x["endpoints"]["subject"]["label"],
                    "object_raw_ref": x["endpoints"]["object"]["ref"],
                    "object_raw_label": x["endpoints"]["object"]["label"],
                    "subject_canonical": ",".join(x["subject"]["canonical_ids"]),
                    "object_canonical": ",".join(x["object"]["canonical_ids"]),
                    "document_id": a.get("document_id", ""), "element_id": a.get("element_id", ""),
                    "page": a.get("page"), "locator": a.get("locator", ""),
                    "quote": a.get("quote", ""), "verbatim": a.get("verbatim", ""),
                    "match_basis": a.get("match_basis", ""),
                    "element_found": a.get("element_found", ""),
                    "resolution_basis": "；".join(x["subject"]["resolution_basis"] + x["object"]["resolution_basis"]),
                    "resolution_note": "；".join(x["subject"]["resolution_notes"] + x["object"]["resolution_notes"]),
                })

    # ---- 样品→制备→表征→条件→性能→观点/机理 链条
    rels_by_sample = collections.defaultdict(list)
    for r in canonical:
        for sid in r["sample_ids"]:
            rels_by_sample[sid].append(r)
    fact_by_sample = collections.defaultdict(list)
    for f in p02a["facts"]:
        if f.get("sample_id"):
            fact_by_sample[f["sample_id"]].append(f)
    cog_by_sample = collections.defaultdict(list)
    for row in p02b["rows"]:
        for sid in row.get("canonical_sample_ids") or []:
            cog_by_sample[sid].append(row)

    chains = []
    for n, (sid, e) in enumerate(sorted(idx["samples"].items()), 1):
        rels = rels_by_sample.get(sid, [])
        fs = fact_by_sample.get(sid, [])
        cs = cog_by_sample.get(sid, [])
        def ids_with_stage(stage):
            out = set()
            for r in rels:
                for side in ("subject", "object"):
                    if stage in r[side]["stages"]:
                        out |= set(r[side]["canonical_ids"])
            return sorted(out)

        prep = ids_with_stage("PREPARATION")
        char = ids_with_stage("CHARACTERIZATION")
        cond = sorted({f["fact_id"] for f in fs if f["cond_dims"]})
        perf = sorted({f["fact_id"] for f in fs
                       if any(h in (f["metric_canonical"] or "").lower() for h in PERF_METRIC_HINTS)})
        cog_ids = sorted({x["cognition_id"] for x in cs})
        nodes = {"SAMPLE": [sid], "PREPARATION": prep, "CHARACTERIZATION": char,
                 "CONDITION": cond, "PERFORMANCE": perf, "COGNITION": cog_ids}

        def edge(ids, status, basis, gap):
            return {"status": status if ids or status == "MISSING" else "MISSING",
                    "evidence_ids": ids, "basis": basis, "gap_note": gap}

        e1 = [r["relation_id"] for r in rels
              if r["predicate"] in ("PREPARED_BY", "MODIFIED_BY") and r["status"] in ("EXPLICIT", "WEAK")]
        e1c = [r["relation_id"] for r in rels if r["predicate"] in ("PREPARED_BY", "MODIFIED_BY")
               and r["status"] not in ("EXPLICIT", "WEAK")]
        e2 = [r["relation_id"] for r in rels if "CHARACTERIZATION" in
              (r["subject"]["stages"] + r["object"]["stages"])
              and r["status"] in ("EXPLICIT",)]
        e2c = [r["relation_id"] for r in rels if "CHARACTERIZATION" in
               (r["subject"]["stages"] + r["object"]["stages"]) and r["status"] not in ("EXPLICIT",)]
        e3 = sorted({f["fact_id"] for f in fs if f["cond_dims"] and
                     any("Characterization" in (s["record_type"] or "") for s in f["sources"])})
        e4 = sorted({f["fact_id"] for f in fs if f["cond_dims"] and f["fact_id"] in perf})
        e5 = sorted({x["cognition_id"] for x in cs if set(x.get("canonical_fact_ids") or []) & set(perf)})
        e5c = sorted({x["cognition_id"] for x in cs if x["cognition_id"] not in e5
                      and set(x.get("co_anchor_fact_ids") or []) & set(perf)})
        edges = {
            "E1": edge(e1, "EXPLICIT", "严格层 PREPARED_BY/MODIFIED_BY",
                       "" if e1 else "该样品没有写明的制备关系") if e1 else
            edge(e1c, "CANDIDATE", "仅候选/未决层提及制备", "严格层无制备关系，候选层待确认"),
            "E2": edge(e2, "EXPLICIT", "严格层关系直连表征事件",
                       "") if e2 else edge(e2c, "CONTEXTUAL", "候选/未决层提及表征",
                                           "严格层里没有样品→表征的关系，表征归属只到上下文级"),
            "E3": edge(e3, "EXPLICIT", "表征事实自带条件维度",
                       "" if e3 else "表征事实未写明测试条件（如 H2-TPR 升降温程序未落成条件维度）"),
            "E4": edge(e4, "EXPLICIT", "同一条性能事实内条件+数值齐备",
                       "该样品的性能事实没有写明反应条件"),
            "E5": edge(e5, "EXPLICIT", "认知条目显式挂到性能事实",
                       "") if e5 else edge(e5c, "CONTEXTUAL", "认知条目与性能事实同锚点共现",
                                           "认知条目未显式挂到该样品的性能事实"),
        }
        for eid in edges:
            if not edges[eid]["evidence_ids"]:
                edges[eid]["status"] = "MISSING"
        chains.append({
            "chain_id": f"CHAIN-{n:02d}", "sample_id": sid, "sample_name": e["canonical_name"],
            "nodes": nodes, "edges": edges,
            "explicit_edges": sum(1 for v in edges.values() if v["status"] == "EXPLICIT"),
            "contextual_edges": sum(1 for v in edges.values() if v["status"] == "CONTEXTUAL"),
            "candidate_edges": sum(1 for v in edges.values() if v["status"] == "CANDIDATE"),
            "missing_edges": sum(1 for v in edges.values() if v["status"] == "MISSING"),
            "relation_ids": sorted({r["relation_id"] for r in rels}),
            "rule_ids": ["R-L8"],
        })

    # ---- 闸门
    gates, detail = [], {}

    def add(name, payload):
        if payload:
            gates.append(name)
            detail[name] = payload

    cons = gate_relation_input_not_conserved(raw_rows, mapping)
    if cons["n_missing"] or cons["n_phantom"] or cons["n_duplicated"]:
        gates.append("RELATION_INPUT_NOT_CONSERVED")
        detail["RELATION_INPUT_NOT_CONSERVED"] = cons
    add("CROSS_SAMPLE_RELATION", gate_cross_sample_relation(canonical))
    add("DUPLICATE_CANONICAL_TRIPLE", gate_duplicate_canonical_triples(canonical))
    add("RELATION_WITHOUT_ANCHOR", gate_relation_without_anchor(canonical))
    add("RAW_ENDPOINT_NOT_KEPT", gate_raw_endpoint_not_kept(canonical, raw_rows))
    add("STATUS_OUT_OF_DOMAIN", gate_status_out_of_domain(canonical))
    add("CANDIDATE_UPGRADED_TO_EXPLICIT", gate_candidate_upgraded_without_strict(canonical))
    add("CHAIN_EDGE_OVERCLAIMED", gate_chain_edge_overclaimed(chains))
    add("CHAIN_SAMPLE_NOT_CONSERVED", gate_chain_sample_not_conserved(chains, idx))

    selftest = run_gate_selftest_p03(canonical, raw_rows, mapping, chains, idx)
    # 自测台必须逐条覆盖生产闸门清单，否则新加的闸门没有旧形状对照
    production = ["RELATION_INPUT_NOT_CONSERVED", "CROSS_SAMPLE_RELATION",
                  "DUPLICATE_CANONICAL_TRIPLE", "RELATION_WITHOUT_ANCHOR",
                  "RAW_ENDPOINT_NOT_KEPT", "STATUS_OUT_OF_DOMAIN",
                  "CANDIDATE_UPGRADED_TO_EXPLICIT", "CHAIN_EDGE_OVERCLAIMED",
                  "CHAIN_SAMPLE_NOT_CONSERVED"]
    st_gates = {x["gate"] for x in selftest}
    no_mutant = sorted(set(production) - st_gates)
    undeclared = sorted(st_gates - set(production))
    unexercisable = sorted(x["gate"] for x in selftest if x["verdict"].startswith("NOT_EXERCISABLE"))
    if no_mutant or undeclared:
        gates.append("SELFTEST_GATE_COVERAGE")
        detail["SELFTEST_GATE_COVERAGE"] = {
            "production_only": no_mutant, "selftest_only": undeclared,
            "not_exercisable": unexercisable}

    counts = {
        "raw_relations": {"A:strict": sum(1 for x in raw_rows if x["face"][0] == "A"),
                          "B:candidate": sum(1 for x in raw_rows if x["face"][0] == "B"),
                          "C:unresolved": sum(1 for x in raw_rows if x["face"][0] == "C"),
                          "total": len(raw_rows)},
        "canonical_relations": len(canonical),
        "canonical_by_status": dict(collections.Counter(r["status"] for r in canonical)),
        "canonical_by_face": dict(collections.Counter(
            "".join(sorted({x[0] for x in [y["face"][0] for y in r["raw_faces"]]}))
            for r in canonical)),
        "merged_raw_rows": sum(r["raw_relation_count"] - 1 for r in canonical),
        "merge_groups_multi_source": sum(1 for r in canonical if r["raw_relation_count"] > 1),
        "mapping_rows": len(mapping),
        "raw_rows_emitted": len(raw_rows),
        "raw_rows_without_anchor": no_anchor_raw,
        "e_class_attached": sum(1 for x in raw_rows if x["attached_by"]),
        "e_class_rows": sum(1 for x in raw_rows if x["face"][0] == "B" and x["audit_class"] == "E"),
        "r_l5_guarded": r_l5_guarded,
        "endpoint_resolution": {
            "strict_endpoints_total": sum(2 for x in raw_rows if x["face"][0] == "A"),
            "strict_endpoints_resolved": sum(
                sum(1 for ep in (x["subject"], x["object"]) if ep["resolved"])
                for x in raw_rows if x["face"][0] == "A"),
            "candidate_endpoints_total": sum(2 for x in raw_rows if x["face"][0] == "B"),
            "candidate_endpoints_resolved": sum(
                sum(1 for ep in (x["subject"], x["object"]) if ep["resolved"])
                for x in raw_rows if x["face"][0] == "B"),
            "unresolved_endpoints_total": sum(2 for x in raw_rows if x["face"][0] == "C"),
            "unresolved_endpoints_resolved": sum(
                sum(1 for ep in (x["subject"], x["object"]) if ep["resolved"])
                for x in raw_rows if x["face"][0] == "C"),
            "candidate_endpoint_note_hit": audit_hits,
            "candidate_endpoint_note_mismatch": len(align_mismatch),
        },
        "relations_with_sample_identity": sum(1 for r in canonical if r["sample_ids"]),
        "relations_cross_sample_pairs": sum(
            1 for r in canonical if set(r["subject"]["sample_ids"]) and set(r["object"]["sample_ids"])
            and not (set(r["subject"]["sample_ids"]) & set(r["object"]["sample_ids"]))),
        "relations_with_verbatim_anchor": sum(1 for r in canonical if r["verbatim_anchor"]),
        "relations_locator_only": sum(1 for r in canonical
                                      if r["anchors"] and not r["verbatim_anchor"]),
        "unresolved_reasons": dict(collections.Counter(
            x["extra"].get("reason", "") for x in raw_rows if x["face"][0] == "C")),
        "audit_class_counts": dict(collections.Counter(
            x["audit_class"] for x in raw_rows if x["face"][0] == "B")),
        "tier_diff_vs_p033": {},
        "chain": {
            "samples": len(chains),
            "explicit_edge_hist": dict(collections.Counter(ch["explicit_edges"] for ch in chains)),
            "missing_edge_hist": dict(collections.Counter(ch["missing_edges"] for ch in chains)),
            "full_chain_samples": [ch["sample_id"] for ch in chains if ch["explicit_edges"] == 5],
            "edge_status_counts": {eid: dict(collections.Counter(ch["edges"][eid]["status"] for ch in chains))
                                   for eid, _z, _r in EDGES},
        },
        "gate_rows_red": len(gates),
        "selftest_not_exercisable": unexercisable,
        "gate_selftest_summary": {
            "rows": len(selftest),
            "PASS_旧形状落红": sum(1 for x in selftest if x["verdict"].startswith("PASS")),
            "FAIL_闸门恒绿": sum(1 for x in selftest if x["verdict"] != "PASS（旧形状落红）"),
        },
    }

    # 与 P03.3 出口的层级差
    diffs = collections.Counter()
    for r in canonical:
        t = r["upstream"].get("p033_tier") or ""
        if t:
            diffs[f"p033={t} → norm={r['status']}"] += 1
    counts["tier_diff_vs_p033"] = dict(diffs)

    registry = {
        "profile": f"{DOC}-normalization-v1 / P03 canonical relations",
        "generated_at": now(), "unit": "关系层：只读复用 P03.1 严格层/候选层/未决台账 + P01/P02 规范化 ID",
        "method": "端点解析（record_id / 整串表面形式 / 数值+指标 / 认知条目原文）→ 同三元组归并 → "
                  "状态裁定（严格层优先，候选层按 P03.2.2 核查类别落档）→ 跨样品护栏 → 链条装配",
        "counts": counts, "gates": gates, "gate_detail": detail, "gate_selftest": selftest,
        "rules": {
            "R-L1": f"严格层关系端点是 record_id：命中 {len(c.records)} 条记录即视为可解析，"
                    "并原样保留 record_id 与记录表面形式",
            "R-L2": "候选/未决端点是自然语言写法：只在整串（带左右边界）等于某规范化实体名/记录表面形式时解析；"
                    "命中多个目标一律不指派，记为待确认",
            "R-L2b": "端点写法没有逐字等于任何规范化名时，允许「整串包含」级匹配（只命中一个目标才解析），并标为包含级证据",
            "R-L2e": "P03.2.2 判 E 的候选按核查表点名的严格层 relation_id 并入该条规范化关系（盘上逐条证据）；"
                     f"点名的 ID 不在本批 {len(c.relations)} 条严格层里就不并，且不升格 EXPLICIT；并入只改归属，原始行逐条完整保留",
            "R-L3": "组分/载体/制备/表征记录所属样品：由该记录所在规范化事实的样品身份，或严格层关系主语样品传导；逐条记 basis",
            "R-L4": "端点写成「数值+指标」时按规范化事实匹配（唯一命中才解析）",
            "R-L5": "跨样品护栏：两端各自归属不同规范化样品且无同锚点原文 ⇒ EXPLICIT/CONTEXTUAL/WEAK 一律降为 UNRESOLVED",
            "R-L6": "不把相关当因果：只有作者直接宣告的因果/制备/改性谓词才标因果读法，其余标「仅共现/归属」",
            "R-L7": f"未进严格层的 {len(c.unresolved)} 条台账逐条保留（谓词、任务号、理由、锚点定位），不与三元组归并",
            "R-L8": "链条环节状态：EXPLICIT=严格层关系或同一事实内条件+数值；CONTEXTUAL=仅同锚点/跨句；"
                    "CANDIDATE=仅候选层；MISSING=无任何证据链",
            "R-L9": "状态优先继承来源面：EXPLICIT 只允许出现在含严格层来源的规范化关系上（候选不得升格）",
        },
        "inputs": [{"name": n, "path": rel_p(p),
                    "sha256": sha256(p) if p.exists() else "ABSENT（本批无此件）"}
                   for n, p in (("stage_relations", STAGE_DIR / "relations.jsonl"),
                                ("stage_candidate_relations", STAGE_DIR / "candidate_relations.jsonl"),
                                ("stage_unresolved", STAGE_DIR / "unresolved.jsonl"),
                                ("p032_relation_audit", QUALITY / "relation_audit.csv"),
                                ("p033_final_relations", FINAL_P033 / "final_relations.csv"))],
        "audit_alignment_mismatch": align_mismatch,
        "r_l5_guarded": r_l5_guarded,
    }
    dump(OUT / "p03_relations_registry.json", registry)
    dump_jsonl(OUT / "raw_relations.jsonl", [
        {"raw_id": x["raw_id"], "face": x["face"], "seq": x["seq"],
         "relation_id": x["relation_id"], "predicate": x["predicate"], "endpoints": x["endpoints"],
         "resolution": {s: {"resolved": bool(x[s]["resolved"]),
                            "canonical_ids": x[s]["canonical_ids"],
                            "resolution_basis": x[s]["resolution_basis"]}
                        for s in ("subject", "object")},
         "anchors": x["anchors"], "extra": x["extra"],
         "merge_key_natural": x["merge_key_natural"], "attached_by": x["attached_by"],
         "in_canonical_relation_id": x.get("in_canonical_relation_id", ""),
         "original": x["original"]} for x in raw_rows])
    dump_jsonl(OUT / "canonical_relations.jsonl", canonical)
    dump_csv(OUT / "relation_evidence_mapping.csv", mapping,
             ["relation_id", "predicate", "status", "raw_id", "source_face", "raw_relation_id",
              "attached_by", "merge_key_natural",
              "subject_raw_ref", "subject_raw_label", "object_raw_ref", "object_raw_label",
              "subject_canonical", "object_canonical", "document_id", "element_id", "page", "locator",
              "quote", "verbatim", "match_basis", "element_found", "resolution_basis", "resolution_note"])
    dump_csv(OUT / "relation_candidates.csv", cand_rows,
             ["candidate_no", "audit_id", "raw_id", "predicate", "subject_label", "object_label",
              "subject_canonical", "object_canonical", "subject_stage", "object_stage",
              "resolution_basis", "resolution_note", "audit_class", "class_reason", "co_mention",
              "endpoint_type_check", "same_triple_already_strict", "duplicate_of", "declared_reason",
              "disposition", "attached_by", "canonical_relation_id", "status", "why_not_strict",
              "statement", "element_ids", "pages"])
    dump_csv(OUT / "sample_experiment_chains.csv", [
        {"chain_id": ch["chain_id"], "sample_id": ch["sample_id"], "sample_name": ch["sample_name"],
         **{f"n_{k.lower()}": len(v) for k, v in ch["nodes"].items()},
         **{f"{eid}_status": ch["edges"][eid]["status"] for eid, _z, _r in EDGES},
         **{f"{eid}_evidence": " ".join(ch["edges"][eid]["evidence_ids"][:8])
            + (" …" if len(ch["edges"][eid]["evidence_ids"]) > 8 else "") for eid, _z, _r in EDGES},
         **{f"{eid}_gap": ch["edges"][eid]["gap_note"] for eid, _z, _r in EDGES},
         "explicit_edges": ch["explicit_edges"], "contextual_edges": ch["contextual_edges"],
         "candidate_edges": ch["candidate_edges"], "missing_edges": ch["missing_edges"],
         "relation_ids": " ".join(ch["relation_ids"]) + (" …" if len(ch["relation_ids"]) > 8 else "")}
        for ch in chains],
        ["chain_id", "sample_id", "sample_name", "n_sample", "n_preparation", "n_characterization",
         "n_condition", "n_performance", "n_cognition"]
        + sum([[f"{eid}_status", f"{eid}_evidence", f"{eid}_gap"] for eid, _z, _r in EDGES], [])
        + ["explicit_edges", "contextual_edges", "candidate_edges", "missing_edges", "relation_ids"])
    return {"rows": canonical, "raw_rows": raw_rows, "mapping": mapping, "candidates": cand_rows,
            "chains": chains, "counts": counts, "gates": gates, "detail": detail,
            "registry": registry, "selftest": selftest, "index": idx}


def write_p03_report(res: dict, c: Inputs, seconds: float) -> None:
    """P03 报告：所有数字从盘上产物读回重算，并与 registry.counts 逐条对账（不一致必须显式印出）。"""
    def _csv(p):
        with p.open(encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))

    raw = load_jsonl(OUT / "raw_relations.jsonl")
    canon = load_jsonl(OUT / "canonical_relations.jsonl")
    mp = _csv(OUT / "relation_evidence_mapping.csv")
    cand = _csv(OUT / "relation_candidates.csv")
    chn = _csv(OUT / "sample_experiment_chains.csv")
    reg = json.loads((OUT / "p03_relations_registry.json").read_text(encoding="utf-8"))
    rc = reg["counts"]

    face = collections.Counter(x["face"][0] for x in raw)
    n_raw, n_canon = len(raw), len(canon)
    st = collections.Counter(r["status"] for r in canon)
    by_face_combo = collections.Counter(
        "".join(sorted({f["face"][0] for f in r["raw_faces"]})) for r in canon)
    multi = [r for r in canon if int(r["raw_relation_count"]) > 1]
    absorbed = sum(int(r["raw_relation_count"]) - 1 for r in canon)
    attached = [x for x in raw if x["attached_by"]]
    no_anchor_raw = sum(1 for x in raw if not x["anchors"])
    raw_ids_in_map = {x["raw_id"] for x in mp}
    lost_face = sum(1 for x in raw if x["in_canonical_relation_id"]
                    and x["raw_id"] not in {f["raw_id"]
                                            for f in next((r for r in canon
                                                            if r["relation_id"]
                                                            == x["in_canonical_relation_id"]),
                                                           {"raw_faces": []})["raw_faces"]})
    strict_ep_total = sum(2 for x in raw if x["face"][0] == "A")
    strict_ep_ok = sum(sum(1 for s in ("subject", "object")
                           if x["resolution"][s]["resolved"])
                       for x in raw if x["face"][0] == "A")
    cand_ep_total = sum(2 for x in raw if x["face"][0] == "B")
    cand_ep_ok = sum(sum(1 for s in ("subject", "object")
                         if x["resolution"][s]["resolved"])
                     for x in raw if x["face"][0] == "B")
    uns_ep_total = sum(2 for x in raw if x["face"][0] == "C")
    uns_ep_ok = sum(sum(1 for s in ("subject", "object")
                        if x["resolution"][s]["resolved"])
                    for x in raw if x["face"][0] == "C")
    guarded = [x for x in res["registry"]["r_l5_guarded"]]
    c_reasons = collections.Counter(x["extra"].get("reason", "") for x in raw if x["face"][0] == "C")
    tiers = collections.Counter(
        f"p033={r['upstream'].get('p033_tier') or '—'} → norm={r['status']}" for r in canon
        if r["upstream"].get("p033_tier"))
    verbatim = sum(1 for r in canon if r["verbatim_anchor"])
    locator_only = sum(1 for r in canon if r["anchors"] and not r["verbatim_anchor"])
    no_anchor_canon = sum(1 for r in canon if not r["anchors"])
    cross_pairs = sum(1 for r in canon
                      if set(r["subject"]["sample_ids"]) and set(r["object"]["sample_ids"])
                      and not (set(r["subject"]["sample_ids"]) & set(r["object"]["sample_ids"])))
    with_sample = sum(1 for r in canon if r["sample_ids"])
    causal_yes = sum(1 for r in canon
                     if r["causal_reading"].startswith("作者直接陈述的因果"))
    causal_no = sum(1 for r in canon
                    if r["causal_reading"].startswith("证据只支持共现"))
    causal_unset = n_canon - causal_yes - causal_no
    edge_stat = {eid: collections.Counter(x[f"{eid}_status"] for x in chn) for eid, _z, _r in EDGES}
    gap_notes = {eid: collections.Counter(x[f"{eid}_gap"] for x in chn if x[f"{eid}_gap"])
                 for eid, _z, _r in EDGES}
    full_chain = [x for x in chn if int(x["explicit_edges"]) == 5]
    disp = collections.Counter(x["disposition"] for x in cand)

    checks = []

    def ck(name, disk, from_reg):
        checks.append({"metric": name, "recomputed": disk, "registry": from_reg,
                       "agree": disk == from_reg})

    ck("原始关系行数", n_raw, rc["raw_relations"]["total"])
    ck("A 面原始行", face["A"], rc["raw_relations"]["A:strict"])
    ck("B 面原始行", face["B"], rc["raw_relations"]["B:candidate"])
    ck("C 面原始行", face["C"], rc["raw_relations"]["C:unresolved"])
    ck("规范化关系数", n_canon, rc["canonical_relations"])
    ck("吸收的原始行数", absorbed, rc["merged_raw_rows"])
    ck("多来源归并组", len(multi), rc["merge_groups_multi_source"])
    ck("证据映射行", len(mp), rc["mapping_rows"])
    ck("无锚点原始行", no_anchor_raw, rc["raw_rows_without_anchor"])
    ck("E 类并入条数", len(attached), rc["e_class_attached"])
    ck("带样品身份的关系", with_sample, rc["relations_with_sample_identity"])
    ck("跨样品端点对", cross_pairs, rc["relations_cross_sample_pairs"])
    ck("逐字锚点关系", verbatim, rc["relations_with_verbatim_anchor"])
    ck("仅定位锚点关系", locator_only, rc["relations_locator_only"])
    ck("链条样品数", len(chn), rc["chain"]["samples"])
    ck("满链样品数", len(full_chain), len(rc["chain"]["full_chain_samples"]))
    ck("严格层端点解析", strict_ep_ok, rc["endpoint_resolution"]["strict_endpoints_resolved"])
    ck("候选端点解析", cand_ep_ok, rc["endpoint_resolution"]["candidate_endpoints_resolved"])
    ck("未决端点解析", uns_ep_ok, rc["endpoint_resolution"]["unresolved_endpoints_resolved"])
    ck("层级差分类数", len(tiers), len(rc["tier_diff_vs_p033"]))
    ck("闸门落红项", len(reg["gates"]), rc["gate_rows_red"])
    n_disagree = sum(1 for x in checks if not x["agree"])

    lines = ["# P03 科学关系与样品—实验链条整理报告", ""]
    lines.append(f"耗时 {seconds:.1f} 秒；离线运行，LLM 调用 0 次；未重新抽取全文。"
                 "输入（P03.1 stage 严格层 / 候选层 / 未决台账、P03.2.2 核查表、P03.3 出口、"
                 "P01/P02A/P02B 规范化产物、document_ir）一律只读；"
                 f"写入范围仅 `{OUT_REL}`。")
    lines.append("")
    lines.append("## 1. 做了什么")
    lines.append("")
    lines.append(f"- 读取三面关系底块共 **{n_raw} 条原始关系**"
                 f"（A 严格层 {face['A']} / B 候选层 {face['B']} / C 未决台账 {face['C']}），"
                 f"逐条完整落盘为 `raw_relations.jsonl`（含原始端点写法、原文锚点、上游原行）。")
    lines.append("- 端点解析：严格层按 record_id 命中记录（R-L1）；候选/未决按「整串表面形式 + 词边界」"
                 "命中规范化实体或事实（R-L2 / R-L2b / R-L4），命中多个目标一律不指派。")
    lines.append(f"- 同三元组归并 + 状态裁定：{n_raw} 条原始关系 → **{n_canon} 条规范化关系**，"
                 f"其中 {len(multi)} 组由多来源合成，吸收 {absorbed} 行重复表述；"
                 "候选层不冒充严格层（R-L2e / R-L6），未决台账逐条单独成行（R-L7）。")
    lines.append(f"- 跨样品护栏：两端样品不同且无同锚点原文时降级为 UNRESOLVED（R-L5），"
                 f"本批触发 {len(guarded)} 条。")
    lines.append(f"- 样品→制备→表征→反应条件→性能→观点链条装配：覆盖 {len(chn)} 个规范化样品，"
                 f"满链（5 环全 EXPLICIT）样品 {len(full_chain)} 个。")
    lines.append("")
    lines.append("**输出文件**：`raw_relations.jsonl`（"
                 f"{n_raw} 行）、`canonical_relations.jsonl`（{n_canon} 行）、"
                 f"`relation_evidence_mapping.csv`（{len(mp)} 行）、"
                 f"`relation_candidates.csv`（{len(cand)} 行）、"
                 f"`sample_experiment_chains.csv`（{len(chn)} 行）、`p03_relations_registry.json`。")
    lines.append("")
    lines.append("## 2. 数字对账（盘上重算 vs 注册表汇总）")
    lines.append("")
    lines.append("| 指标 | 从工件重算 | registry.counts | 一致 |")
    lines.append("|---|---|---|---|")
    for x in checks:
        lines.append(f"| {mdc(x['metric'])} | {x['recomputed']} | {x['registry']} | "
                     f"{'✓' if x['agree'] else '✗ 不一致'} |")
    lines.append("")
    lines.append(f"- 对账不一致 **{n_disagree}** 项（须为 0；不为 0 说明汇总口径与逐行数据漂移）。")
    lines.append("")
    lines.append("## 3. 输入守恒与逐条保留")
    lines.append("")
    lines.append(f"- 原始关系 {n_raw} 条全部出现在证据映射里："
                 f"映射覆盖 {len(raw_ids_in_map)} 个 raw_id，缺失 {n_raw - len(raw_ids_in_map)} 条，"
                 f"无凭空新增。")
    lines.append(f"- 每条规范化关系的 `raw_faces` 逐条保留原始端点写法"
                 f"（{sum(len(r['raw_faces']) for r in canon)} 个原始端点面），"
                 f"落盘的 raw_faces 中缺失原始关系行 {lost_face} 条。")
    lines.append(f"- 原始行无锚点（上游台账只给文字不给定位）：{no_anchor_raw} 条，"
                 "逐条在映射表标 `NO_ANCHOR_DECLARED`，不改判、不补造定位。")
    lines.append("")
    lines.append("## 4. 规范化关系状态分布")
    lines.append("")
    lines.append("| 状态 | 条数 | 含义 |")
    lines.append("|---|---|---|")
    for code in ("EXPLICIT", "CONTEXTUAL", "WEAK", "CANDIDATE", "UNRESOLVED"):
        lines.append(f"| {code} | {st.get(code, 0)} | {mdc(REL_STATUS_ZH[code])} |")
    lines.append("")
    lines.append("| 来源面组合 | 条数 |")
    lines.append("|---|---|")
    for k, v in sorted(by_face_combo.items(), key=lambda x: -x[1]):
        lines.append(f"| {k} | {v} |")
    lines.append("")
    lines.append(f"- 带逐字原文锚点 {verbatim} 条 / 只有定位（无逐字引文）{locator_only} 条 / "
                 f"完全无锚点 {no_anchor_canon} 条。")
    lines.append(f"- 因果读法三分（合计 {causal_yes + causal_no + causal_unset} = 规范化关系 {n_canon}）："
                 f"作者直接陈述的因果/制备/改性谓词且状态 EXPLICIT/WEAK 才标因果读法 {causal_yes} 条；"
                 f"仅共现/归属、不得读作因果 {causal_no} 条；关系本身未成立（只登记原文与理由）"
                 f"{causal_unset} 条。")
    lines.append("")
    lines.append("## 5. 归并明细")
    lines.append("")
    lines.append("| 规范化关系 | 谓词 | 状态 | 吸收原始行 | 来源面 | 归并键 |")
    lines.append("|---|---|---|---|---|---|")
    for r in sorted(multi, key=lambda x: -int(x["raw_relation_count"])):
        lines.append(f"| {mdc(r['relation_id'])} | {mdc(r['predicate'])} | {r['status']} | "
                     f"{r['raw_relation_count']} | "
                     f"{'/'.join(sorted({f['face'][0] for f in r['raw_faces']}))} | "
                     f"{mdc(r['merge_key'])[:60]} |")
    lines.append("")
    e_rows = [x for x in raw if x["face"][0] == "B"
              and (x["extra"].get("audit_class") or "").strip() == "E"]
    e_unattached = [x for x in e_rows if not x["attached_by"]]
    lines.append(f"- P03.2.2 判 E（核查表认定「严格层已有同三元组」）的候选 {len(e_rows)} 条，"
                 f"其中 {len(e_rows) - len(e_unattached)} 条按核查表点名的严格层 relation_id "
                 f"并入既有规范化关系；未并 {len(e_unattached)} 条"
                 + (f"（{', '.join(mdc(x['raw_id']) for x in e_unattached)}）" if e_unattached else "")
                 + "——点名的 ID 不在本批严格层里就不并，且不升格 EXPLICIT。")
    lines.append("")
    lines.append("### 5.1 E 类候选并入去向")
    lines.append("")
    lines.append("| 原始候选 | 并入 | 依据 |")
    lines.append("|---|---|---|")
    for x in attached:
        lines.append(f"| {mdc(x['raw_id'])} | {mdc(x['in_canonical_relation_id'] or '—')} | "
                     f"{mdc(x['attached_by'])} |")
    lines.append("")
    lines.append(f"- 候选层处置分布：{'；'.join(f'`{k}` {v}' for k, v in sorted(disp.items()))}。")
    lines.append("")
    lines.append("## 6. 端点解析率")
    lines.append("")
    lines.append("| 来源面 | 端点数 | 解析到规范化 ID | 未解析 |")
    lines.append("|---|---|---|---|")
    lines.append(f"| A 严格层 | {strict_ep_total} | {strict_ep_ok} | {strict_ep_total - strict_ep_ok} |")
    lines.append(f"| B 候选层 | {cand_ep_total} | {cand_ep_ok} | {cand_ep_total - cand_ep_ok} |")
    lines.append(f"| C 未决台账 | {uns_ep_total} | {uns_ep_ok} | {uns_ep_total - uns_ep_ok} |")
    lines.append("")
    lines.append(f"- 候选端点写法与 P03.2.2 核查表逐条对齐命中 "
                 f"{rc['endpoint_resolution']['candidate_endpoint_note_hit']} 条、"
                 f"错配 {rc['endpoint_resolution']['candidate_endpoint_note_mismatch']} 条。")
    lines.append("- 未解析端点不指派：宁可留空并写明原因，也不按「数值相近」或样品名猜测归属。")
    lines.append("")
    lines.append("## 7. 跨样品护栏（不同样品禁止误连）")
    lines.append("")
    lines.append(f"- 两端样品身份都明确且不相交的关系 {cross_pairs} 条；"
                 f"其中被 R-L5 降级 {len(guarded)} 条。")
    lines.append("")
    if guarded:
        lines.append("| 关系 | 谓词 | 原状态 | 主语样品 | 宾语样品 | 同锚点元素 | 严格层来源 |")
        lines.append("|---|---|---|---|---|---|---|")
        for g in guarded:
            lines.append(f"| {mdc(g['relation_id'])} | {mdc(g['predicate'])} | {g['was']} | "
                         f"{mdc(', '.join(g['subject_samples']) or '—')} | "
                         f"{mdc(', '.join(g['object_samples']) or '—')} | "
                         f"{mdc(', '.join(g['shared_anchor_element_ids']) or '无')} | "
                         f"{'是' if g['has_strict_source'] else '否'} |")
        lines.append("")
    lines.append("## 8. 样品—实验—性能链条")
    lines.append("")
    lines.append("| 环节 | EXPLICIT | CONTEXTUAL | CANDIDATE | WEAK | MISSING |")
    lines.append("|---|---|---|---|---|---|")
    for eid, zh, _basis in EDGES:
        s = edge_stat[eid]
        lines.append(f"| {eid} {zh} | {s.get('EXPLICIT', 0)} | {s.get('CONTEXTUAL', 0)} | "
                     f"{s.get('CANDIDATE', 0)} | {s.get('WEAK', 0)} | {s.get('MISSING', 0)} |")
    lines.append("")
    lines.append("### 8.1 逐样品环节状态")
    lines.append("")
    lines.append("| 样品 | " + " | ".join(e[0] for e in EDGES) + " | 显式环 | 缺失环 |")
    lines.append("|---|" + "---|" * (len(EDGES) + 2))
    for x in sorted(chn, key=lambda r: (-int(r["explicit_edges"]), r["chain_id"])):
        lines.append(f"| {mdc(x['sample_name'])[:34]} | "
                     + " | ".join(x[f"{eid}_status"][:4] for eid, _z, _r in EDGES)
                     + f" | {x['explicit_edges']} | {x['missing_edges']} |")
    lines.append("")
    lines.append("### 8.2 断链归因（缺口原因逐类计数）")
    lines.append("")
    for eid, zh, _basis in EDGES:
        if not gap_notes[eid]:
            continue
        parts = "；".join(f"{mdc(k)}（{v}）" for k, v in gap_notes[eid].most_common(4))
        lines.append(f"- **{eid} {zh}**：{parts}")
    lines.append("")
    lines.append(f"- 满链样品 {len(full_chain)} 个"
                 + (f"：{', '.join(x['sample_id'] for x in full_chain)}" if full_chain else
                    "（本批无：链条在严格层即断开，属真实缺口，不做粉饰）") + "。")
    lines.append("")
    lines.append("## 9. 与 P03.3 出口的层级差")
    lines.append("")
    lines.append("| 上游层级 → 本阶段状态 | 条数 | 说明 |")
    lines.append("|---|---|---|")
    diff_note = {
        "EXPLICIT→EXPLICIT": "一致：严格层关系且两端可解析",
        "EXPLICIT→UNRESOLVED": "本阶段更保守：跨样品护栏命中，不判为可读取关联",
        "EXPLICIT→CONTEXTUAL": "本阶段更保守：端点身份只有上下文支撑",
        "EXPLICIT→WEAK": "本阶段更保守：候选层逐字共指但严格 Schema 未准入",
        "CONTEXTUAL→EXPLICIT": "本阶段更积极：规范化 ID 修复了原可解析端点",
        "CONTEXTUAL→CONTEXTUAL": "一致：仅同锚点/跨句上下文支撑",
        "CANDIDATE→CANDIDATE": "一致：锚点在原文但端点身份未被逐字支撑",
        "WEAK→UNRESOLVED": "本阶段更保守：端点类型不成立",
        "UNRESOLVED→UNRESOLVED": "一致：上游未决台账逐条保留（R-L7），不猜测补全",
    }
    for k, v in sorted(tiers.items(), key=lambda x: -x[1]):
        note = diff_note.get(k.replace("p033=", "").replace(" → norm=", "→"), "")
        lines.append(f"| {mdc(k)} | {v} | {mdc(note or '口径一致或未记层级')} |")
    lines.append("")
    lines.append("## 10. 本阶段发现并修复的工程缺陷")
    lines.append("")
    lines.append("| 缺陷 | 症状与根因 | 处置 |")
    lines.append("|---|---|---|")
    lines.append("| `norm_metric` 词内误删 | 停用词正则未加词边界，`ca\\.?` 会切进单词内部："
                 "`catalyst`→`talyst`、`co-localization`→`co-lo lization`、`application`→`appli tion`。"
                 "污染 P02A 的 `metric_canonical` 与 P03 端点数值面匹配 | 已加词边界；修复前后差异见 10.1 |")
    lines.append("| `el2sample` 取键错误 | 取 `.values()` 把样品名当成样品 ID 写进端点 sample_ids，"
                 "造成虚假跨样品降级 | 改为取键；复跑后 R-L5 触发 "
                 f"{len(guarded)} 条且样品 ID 均为 `NRM-S-xxxx` 形态 |")
    lines.append("| C 面异构字段未提取 | 未决台账 10 种行形状，端点写在 `relation` 子字典的 "
                 "`subject_ref/object_ref`，`claim_text` 是陈述不是身份 | 重写提取，端点 label 取"
                 "`qualifiers.subject_label` 优先、回退 `subject_description`，行形状登记在 `extra.row_shape` |")
    lines.append("| E 类候选伪升格 | 核查表点名「严格层已有同三元组」的候选被直接标 EXPLICIT，"
                 "等于用候选来源冒充严格层来源 | 改为按点名 ID 并入既有严格层关系；"
                 "无严格层来源的 E 类只落 WEAK/CANDIDATE，并由 `CANDIDATE_UPGRADED_TO_EXPLICIT` 闸门守住 |")
    lines.append("| 原始端点写法未留档 | 归并后只剩规范化端点，无法逐条回查原文写法 | "
                 "新增 `raw_faces` 逐条留档 + `RAW_ENDPOINT_NOT_KEPT` 闸门 |")
    lines.append("| 恒绿/恒红闸门 | 守恒闸门用「非空 dict 恒真」判定；"
                 "`SELFTEST_GATE_COVERAGE` 拿「已落红闸门」当比较基准 | 改为逐字段计数、"
                 "自测覆盖对照声明的全量生产闸门清单 |")
    lines.append("")
    snap = OUT / "_before_normmetric_fix" / "canonical_facts.jsonl"
    if snap.exists():
        old = {x["fact_id"]: x for x in load_jsonl(snap)}
        new = {x["fact_id"]: x for x in load_jsonl(OUT / "canonical_facts.jsonl")}
        changed = [k for k in old if k in new and old[k].get("metric_canonical")
                   != new[k].get("metric_canonical")]
        other = [k for k in old if k in new
                 and {a: b for a, b in old[k].items() if a != "metric_canonical"}
                 != {a: b for a, b in new[k].items() if a != "metric_canonical"}]
        lines.append(f"### 10.1 修复前后对账（快照 `{snap.parent.name}/`）")
        lines.append("")
        lines.append(f"- 事实数 {len(old)} → {len(new)}（ID 集合差 "
                     f"{len(set(old) - set(new))} / {len(set(new) - set(old))}）："
                     "归并结果不变，只有派生字符串变干净。")
        lines.append(f"- `metric_canonical` 被修复的条目 {len(changed)} 条；"
                     f"其中除该字段外还有其他字段变化的 {len(other)} 条。")
        def _win(a, b, w=26):
            i = next((j for j in range(min(len(a), len(b))) if a[j] != b[j]),
                     min(len(a), len(b)))
            lo = max(0, i - w // 2)
            return (("…" if lo else "") + a[lo:i + w // 2],
                    ("…" if lo else "") + b[lo:i + w // 2])
        head_same = sum(1 for k in changed
                        if (old[k]["metric_canonical"] or "")[:60]
                        == (new[k]["metric_canonical"] or "")[:60])
        lines.append(f"- 差异位置示例（截取首个不同字符前后窗口，避免只看串首而漏掉后段差异；"
                     f"其中串首 60 字符相同的 {head_same} 条）：")
        for k in changed[:8]:
            a_win, b_win = _win(old[k]["metric_canonical"] or "", new[k]["metric_canonical"] or "")
            lines.append(f"  - `{k}`：`{mdc(a_win)}` → `{mdc(b_win)}`")
        lines.append("")
    else:
        lines.append("### 10.1 修复前后对账")
        lines.append("")
        lines.append(f"- 修复前快照目录 `{OUT_REL}_before_normmetric_fix/` "
                     "不在盘上，本轮无法逐条比对（不做无证据的前后声称）。")
        lines.append("")
    lines.append("## 11. 未解决（保留为缺口，不为通过而删数据或放宽规则）")
    lines.append("")
    lines.append(f"- **UNRESOLVED 关系 {st.get('UNRESOLVED', 0)} 条**：主要来自未决台账的 "
                 f"{uns_ep_total - uns_ep_ok} 个不可解析端点，逐条原因见下。")
    lines.append("")
    lines.append("| 未决台账原因 | 条数 |")
    lines.append("|---|---|")
    for k, v in c_reasons.most_common():
        lines.append(f"| {mdc(k or '—')} | {v} |")
    lines.append("")
    lines.append(f"- **候选端点不可解析 {cand_ep_total - cand_ep_ok} 个**：原文写法未逐字等于任何"
                 "规范化名，且「整串包含」级匹配命中 0 个或多个目标——按纪律不指派，留待专家确认。")
    lines.append(f"- **链条断层**：{len(chn)} 个样品中 {edge_stat['E1'].get('MISSING', 0)} 个样品"
                 f"→制备环节 MISSING、{edge_stat['E2'].get('MISSING', 0)} 个制备→表征 MISSING、"
                 f"{edge_stat['E3'].get('MISSING', 0)} 个表征→条件 MISSING、"
                 f"{edge_stat['E5'].get('MISSING', 0)} 个性能→观点 MISSING。"
                 "这是上游抽取与 Schema 准入造成的真实缺口，本阶段不虚构补链。")
    lines.append(f"- **无锚点原始关系 {no_anchor_raw} 条**：上游台账未给定位，回链只能到记录层。")
    lines.append("- **层级差未消解项**：见第 9 节；本阶段与 P03.3 出口的差集逐条登记，"
                 "不通过修改上游产物来对齐（PI 裁定：不得用下游输出反改上游）。")
    lines.append("")
    lines.append("## 12. 原始数据是否保持不变")
    lines.append("")
    p01_reg = json.loads((OUT / "entity_registry.json").read_text(encoding="utf-8"))
    ut = p01_reg.get("inputs_untouched") or []
    n_written = sum(1 for x in ut if x.get("written_during_this_run"))
    lines.append(f"- 是。P03 只读复用上游关系底块与 P01/P02 规范化 ID，未改动任何历史 Run、"
                 f"P4、S01、P03.1 原始产物或 177 条参考事实。P01 对 {len(ut)} 项输入逐一算 SHA256："
                 f"{prev_hash_clause(ut)}；{n_written} 项在本批次被写过。")
    lines.append("- P03 自身登记的只读输入指纹：")
    for x in reg["inputs"]:
        lines.append(f"  - `{x['name']}` ← `{x['path']}`，SHA256 {x['sha256'][:16]}…")
    lines.append("")
    lines.append("## 13. 闸门")
    lines.append("")
    lines.append(f"- 生产闸门落红 {len(reg['gates'])} 项"
                 + ("。" if not reg["gates"] else f"：{reg['gates']}"))
    if reg["gate_detail"]:
        lines.append(f"- 落红明细：{json.dumps(reg['gate_detail'], ensure_ascii=False)[:600]}")
    lines.append(f"- 自测台 NOT_EXERCISABLE 项：{len(rc['selftest_not_exercisable'])}"
                 + ("。" if not rc["selftest_not_exercisable"]
                    else f"：{rc['selftest_not_exercisable']}"))
    lines.append("")
    lines.append("| 闸门 | 干净形状 | 旧形状 | 变异对照 |")
    lines.append("|---|---|---|---|")
    for x in res["selftest"]:
        lines.append(f"| {mdc(x['gate'])} | {'落红' if x['clean_shape_fires'] else '绿'} | "
                     f"{'落红' if x.get('old_shape_fires') else '未落红'} | {mdc(x['mutation'])[:110]} |")
    lines.append("")
    lines.append(f"- 规则集：{'；'.join(f'`{k}` {mdc(v)}' for k, v in reg['rules'].items())}")
    lines.append("")
    lines.append("## 14. 下一阶段计划（P04）")
    lines.append("")
    lines.append("- 合并 P01 实体、P02A 事实、P02B 七类认知、P03 关系与证据，"
                 "生成 `final_knowledge_v2.json` / `final_relations_v2.jsonl` / "
                 "`final_evidence_v2.jsonl`；")
    lines.append(f"- 产出科研人员逐条可查的 `{HTML_NAME}`"
                 "（原始记录 ID / 规范化 ID / 原文证据 / element_id / 页码定位 / 关系状态 / 处理说明），"
                 "不同样品的记录不得混在同一条事实里；")
    lines.append("- 写 `FINAL_NORMALIZATION_REPORT.md`，沿用本阶段口径：数字从盘上工件重算、"
                 "闸门配旧形状落红对照、缺口如实登记；仍为 0 次 LLM 调用、不 commit、不 push。")
    lines.append("")
    lines.append("## 15. 输出文件（行数/字节均按落盘文件重算）")
    lines.append("")
    for fn, n in (("raw_relations.jsonl", n_raw), ("canonical_relations.jsonl", n_canon),
                  ("relation_evidence_mapping.csv", len(mp)),
                  ("relation_candidates.csv", len(cand)),
                  ("sample_experiment_chains.csv", len(chn)),
                  ("p03_relations_registry.json", None)):
        p = OUT / fn
        if p.exists():
            lines.append(f"- `{OUT_REL}{fn}` — "
                         + (f"{n} 行" if n is not None else "汇总注册表")
                         + f"，{p.stat().st_size:,} 字节")
    lines.append("")
    (OUT / "P03_REPORT.md").write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return n_disagree


# ================================================================== P04 最终知识档案 v2

STATUS_DOMAIN_FINAL = {
    "relation": {"EXPLICIT", "CONTEXTUAL", "WEAK", "CANDIDATE", "UNRESOLVED"},
    "cognition_category": {"CLAIM", "MECHANISM", "HYPOTHESIS", "CONTRIBUTION",
                           "GAP", "FUTURE", "LIMITATION"},
    "fact_merge_status": {"SINGLE_SOURCE", "SINGLE_SOURCE_VALUE",
                          "MERGED_COMPLEMENTARY_CONDITIONS"},
    "fact_kind": {"OBSERVATION", "QUANTITY", "MEASUREMENT", "FEATURE", "PROPERTY",
                  "ENTITY_LAYER_LINK", "CONDITION_CONTEXT", "COGNITION_DEFERRED",
                  "CHAIN_DEFERRED", "NARRATIVE_DEFERRED", "EVIDENCE_SUPPORT"},
    "entity_layer": {"SAMPLE", "COMPONENT", "MEASUREMENT_METHOD", "MEASUREMENT_EVENT",
                     "PERFORMANCE_TEST", "PREPARATION_ROUTE", "PROCEDURE_DESCRIPTION",
                     "COLUMN_HEADER_NOT_COMPONENT", "SURFACE_IS_STATEMENT_NOT_COMPONENT",
                     "EXTERNAL_CONCEPT_NOT_COMPONENT"},
}

P04_RULES = {
    "R-N1": "P04 只从盘上的 P01/P02A/P02B/P03 产物读回，不重新抽取、不调用 LLM、不改上游工件",
    "R-N2": "四层记录（实体 / 事实 / 认知 / 关系）逐条投影，不因出口格式丢行；归并只在各阶段完成",
    "R-N3": "每条出口记录必须带原始痕迹（record_id / row_uid / raw_id / item_id 至少一类），缺项显式登记为缺口",
    "R-N4": "证据以 (归属层, 归属 ID, element_id, 锚点来源) 去重；同锚点不重复计条，不同锚点来源不合并；evidence_uid 与该键一一对应（逐行唯一）",
    "R-N5": "原文逐字引文只认 stage 证据台账的 quote 与上游声明的 quote；其余只给定位，标 LOCATOR_ONLY，不伪造逐字",
    "R-N6": "一条规范化事实只允许归属一个规范化样品；出现两个样品身份即为违规（PI 明令）",
    "R-N7": "关系状态沿用 P03 判定，P04 不升格不降格；EXPLICIT 仍要求有严格层来源",
    "R-N8": "HTML 面板上声明的条数必须等于该面板实际渲染的卡片数，按文件字节复算",
}

# P01 实体记录按「不适用即缺键」落盘；渲染视图补默认值只为不崩，出口档案保留原始记录
ENTITY_DEFAULTS = {
    "alias_names": [], "role_class": [], "member_raw_entity_ids": [], "member_record_ids": [],
    "member_surface_forms": [], "member_row_uids": [], "merge_rules_applied": [],
    "state_family_canonical_ids": [], "evidence_element_ids": [], "evidence_ids": [],
    "identity_scope": "", "specificity": "", "origin_class": "", "naming_basis": "",
    "upstream_mapping_status": "", "is_sample_identity": False, "expert_review_needed": False,
}


def csv_rows(p: pathlib.Path) -> list[dict]:
    if not p.exists():
        return []
    with p.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def find_element(c: Inputs, eid: str) -> tuple[str, dict]:
    for doc, _fn in DOC_PAIR:
        el = (c.ir.get(doc) or {}).get(eid)
        if el:
            return doc, el
    return "", {}


def read_p04_inputs() -> dict:
    """只读回盘：P04 的输入是 P01–P03 的落盘产物，不吃内存对象，出口与盘上一致才有意义。"""
    _p033_exit = FINAL_P033 / "final_knowledge.json"
    if not _p033_exit.exists():
        raise SystemExit(f"P04 需要 P03.3 合并出口 {_p033_exit}：档案的 title/source_line/template_id "
                         "只在该出口里。请先运行 P03.3 再跑 NORM。")
    src = {
        "entity_registry": json.loads((OUT / "entity_registry.json").read_text(encoding="utf-8")),
        "entity_mapping": csv_rows(OUT / "entity_mapping.csv"),
        "sample_identity_review": csv_rows(OUT / "sample_identity_review.csv"),
        "canonical_facts": load_jsonl(OUT / "canonical_facts.jsonl"),
        "fact_evidence_mapping": csv_rows(OUT / "fact_evidence_mapping.csv"),
        "fact_conflicts": csv_rows(OUT / "fact_conflicts.csv"),
        "cognition_knowledge": load_jsonl(OUT / "cognition_knowledge.jsonl"),
        "cognition_classification_changes": csv_rows(OUT / "cognition_classification_changes.csv"),
        "canonical_relations": load_jsonl(OUT / "canonical_relations.jsonl"),
        "raw_relations": load_jsonl(OUT / "raw_relations.jsonl"),
        "relation_evidence_mapping": csv_rows(OUT / "relation_evidence_mapping.csv"),
        "relation_candidates": csv_rows(OUT / "relation_candidates.csv"),
        "sample_experiment_chains": csv_rows(OUT / "sample_experiment_chains.csv"),
        "p03_registry": json.loads((OUT / "p03_relations_registry.json").read_text(encoding="utf-8")),
        "p02a_registry": json.loads((OUT / "p02a_facts_registry.json").read_text(encoding="utf-8")),
        "p02b_registry": json.loads((OUT / "p02b_cognition_registry.json").read_text(encoding="utf-8")),
        "p033_final_knowledge": json.loads(_p033_exit.read_text(encoding="utf-8")),
    }
    return src


# ------------------------------------------------------------------ 证据并集与原文元素岛


def build_evidence_v2(c: Inputs, src: dict) -> tuple[list, dict]:
    """四层归属的证据并集：逐条 (owner_layer, owner_id, element_id, anchor_origin) 去重落盘。

    原文全文不重复存：元素文本集中到 elements 岛，证据行只引用 element_id。
    """
    entities = src["entity_registry"]["entities"]
    facts = src["canonical_facts"]
    cog = src["cognition_knowledge"]
    rel = src["canonical_relations"]
    rows: list = []
    seen: set = set()
    elements: dict = {}
    owners_no_evidence: dict = {"ENTITY": [], "FACT": [], "COGNITION": [], "RELATION": []}

    def register(doc: str, eid: str):
        key = f"{doc}/{eid}"
        if key in elements:
            return elements[key]
        _, el = (doc, (c.ir.get(doc) or {}).get(eid) or {}) if doc else find_element(c, eid)
        doc = doc or ""
        text = flat(el.get("text"))
        elements[key] = {
            "document_id": doc,
            "element_id": eid,
            "page": el.get("page"),
            "element_type": el.get("element_type"),
            "text": text,
            "text_chars": len(text),
            "element_found": bool(el),
            "bbox": el.get("bbox"),
            "cited_by": {"ENTITY": 0, "FACT": 0, "COGNITION": 0, "RELATION": 0},
        }
        return elements[key]

    def add(layer: str, owner: str, eid: str, *, doc: str = "", row_uid: str = "",
            record_id: str = "", quote: str = "", origin: str = "", locator=None,
            page=None, verbatim: bool = False, note: str = "") -> None:
        d, el = find_element(c, eid)
        doc = doc or d
        info = register(doc, eid)
        key = (layer, owner, eid, origin, row_uid)
        if key in seen:
            return
        seen.add(key)
        quote = flat(quote)
        info["cited_by"][layer] += 1
        rows.append({
            "evidence_uid": evidence_id(f"{row_uid or layer + ':' + owner}|{origin}", eid, locator),
            "owner_layer": layer,
            "owner_id": owner,
            "document_id": doc,
            "element_id": eid,
            "page": page if page is not None else info["page"],
            "locator": locator or "",
            "locator_origin": ("STAGE_EVIDENCE_LOCATOR" if locator
                               else ("IR_PAGE_ONLY" if info["page"] is not None else "NONE")),
            "row_uid": row_uid,
            "record_id": record_id,
            "anchor_origin": origin,
            "verbatim": bool(verbatim and quote),
            "quote_chars": len(quote),
            "quote": quote,
            "element_found": info["element_found"],
            "text_chars": info["text_chars"],
            "note": note,
        })

    for e in entities:
        eids = list(e.get("evidence_element_ids") or [])
        hit = set()
        for uid in (e.get("member_row_uids") or []):
            for ev in c.ev_by_row.get(uid, []):
                if ev["element_id"] not in eids:
                    continue
                hit.add(ev["element_id"])
                add("ENTITY", e["canonical_id"], ev["element_id"],
                    doc=ev.get("document_id") or "", row_uid=uid,
                    quote=ev.get("quote") or "",
                    origin="STAGE_EVIDENCE_QUOTE" if ev.get("quote") else "STAGE_EVIDENCE_LOCATOR_ONLY",
                    locator=ev.get("locator"), page=ev.get("page"),
                    verbatim=bool(ev.get("quote")))
        for eid in eids:
            if eid in hit:
                continue
            add("ENTITY", e["canonical_id"], eid,
                origin="ENTITY_ELEMENT_ONLY",
                note="实体登记 element_id，stage 证据台账无同 (row_uid, element_id) 行，只给定位")
        if not eids:
            owners_no_evidence["ENTITY"].append(e["canonical_id"])

    for f in facts:
        got = 0
        for s in (f.get("sources") or []):
            uid = s.get("row_uid") or ""
            for eid in (s.get("element_ids") or []):
                ev = next((x for x in c.ev_by_row.get(uid, []) if x["element_id"] == eid), None)
                add("FACT", f["fact_id"], eid,
                    doc=(ev or {}).get("document_id") or "", row_uid=uid,
                    record_id=s.get("record_id") or "",
                    quote=(ev or {}).get("quote") or "",
                    origin=("STAGE_EVIDENCE_QUOTE" if (ev or {}).get("quote")
                            else "STAGE_EVIDENCE_LOCATOR_ONLY" if ev
                            else "SOURCE_ELEMENT_ID_NO_STAGE_ROW"),
                    locator=(ev or {}).get("locator"), page=(ev or {}).get("page"),
                    verbatim=bool((ev or {}).get("quote")),
                    note="" if ev else "stage 证据台账无此行（B 面全文条目无逐行台账）")
                got += 1
        if not got:
            owners_no_evidence["FACT"].append(f["fact_id"])

    for x in cog:
        add("COGNITION", x["cognition_id"], x["evidence_element_id"],
            doc=x.get("evidence_document") or "", row_uid=x.get("item_id") or "",
            quote=x.get("evidence_quote") or "",
            origin="COGNITION_QUOTE" if x.get("evidence_quote") else "COGNITION_LOCATOR_ONLY",
            locator=x.get("evidence_locator"), page=x.get("evidence_page"),
            verbatim=bool(x.get("evidence_quote")))

    for r in rel:
        got = 0
        for a in (r.get("anchors") or []):
            add("RELATION", r["relation_id"], a["element_id"],
                doc=a.get("document_id") or "", row_uid=a.get("raw_id") or "",
                quote=a.get("quote") or "",
                origin="RELATION_ANCHOR_VERBATIM" if a.get("verbatim") else "RELATION_ANCHOR_LOCATOR_ONLY",
                locator=a.get("locator"), page=a.get("page"), verbatim=bool(a.get("verbatim")),
                note=f"来源面 {a.get('source_face')}")
            got += 1
        if not got:
            owners_no_evidence["RELATION"].append(r["relation_id"])

    return rows, {"elements": elements, "owners_no_evidence": owners_no_evidence}


# ------------------------------------------------------------------ 关系出口与档案装配


def build_relations_v2(rel: list, ev_rows: list, ent_by_id: dict) -> list:
    by_owner = collections.defaultdict(list)
    for x in ev_rows:
        if x["owner_layer"] == "RELATION":
            by_owner[x["owner_id"]].append(x["evidence_uid"])
    out = []
    for r in rel:
        names = [ent_by_id.get(s, {}).get("canonical_name") or s for s in (r.get("sample_ids") or [])]
        out.append({
            "relation_id": r["relation_id"],
            "predicate": r["predicate"],
            "predicate_zh": r["predicate_zh"],
            "statement": r["statement"],
            "status": r["status"],
            "status_zh": r["status_zh"],
            "status_reason": r["status_reason"],
            "subject": r["subject"],
            "object": r["object"],
            "sample_ids": r["sample_ids"],
            "sample_names": names,
            "source_faces": r["source_faces"],
            "has_strict_source": r["has_strict_source"],
            "causal_reading": r["causal_reading"],
            "qualifiers": r["qualifiers"],
            "anchor_count": len(r["anchors"] or []),
            "element_ids": r["element_ids"],
            "pages": r["pages"],
            "verbatim_anchor": r["verbatim_anchor"],
            "shared_anchor_element_ids": r["shared_anchor_element_ids"],
            "evidence_uids": by_owner.get(r["relation_id"], []),
            "raw_relation_ids": r["raw_relation_ids"],
            "raw_relation_count": r["raw_relation_count"],
            "raw_faces": r["raw_faces"],
            "merge_key": r["merge_key"],
            "upstream": r["upstream"],
            "rule_ids": r["rule_ids"],
            "pending_expert": r["status"] in ("CANDIDATE", "UNRESOLVED"),
        })
    return out


# ------------------------------------------------------------------ P04 审查页 v2

HTML_CSS = """
body{font:14px/1.6 "Segoe UI","Microsoft YaHei",sans-serif;margin:0;color:#1c2430;background:#f6f7f9}
header{background:#12283f;color:#fff;padding:18px 26px}
header h1{margin:0 0 6px;font-size:20px}
header .sub{color:#a9c0d6;font-size:12px}
nav{position:sticky;top:0;background:#fff;border-bottom:1px solid #dfe3e8;padding:8px 26px;z-index:5}
nav a{margin-right:14px;color:#0b5cad;text-decoration:none;font-size:13px}
main{padding:18px 26px 60px}
section{background:#fff;border:1px solid #e2e6ea;border-radius:8px;margin:0 0 18px;padding:14px 18px}
h2{font-size:17px;margin:0 0 4px;border-left:4px solid #0b5cad;padding-left:9px}
h3{font-size:14px;margin:16px 0 6px;color:#243447;background:#eef2f7;padding:5px 8px;border-radius:4px}
.lead{color:#5a6672;font-size:12.5px;margin:0 0 12px}
.chip{display:inline-block;background:#eef2f7;border:1px solid #d7dee7;border-radius:11px;
padding:1px 8px;margin:2px 4px 2px 0;font-size:12px}
.declared{background:#0b5cad;color:#fff;border-radius:11px;padding:1px 9px;font-size:12px;margin-left:8px}
.card{border:1px solid #dde3ea;border-radius:7px;padding:9px 11px;margin:7px 0;background:#fcfdfe}
.card.pending{border-left:4px solid #c98a00;background:#fffdf5}
.card.bad{border-left:4px solid #b3261e;background:#fff7f7}
.card.ok{border-left:4px solid #1e7d43}
.cid{font-family:Consolas,monospace;font-weight:700;color:#12283f}
.raw{font-family:Consolas,monospace;font-size:12px;color:#5c6a78}
.k{color:#6b7785;font-size:12px}
.ev{font-family:Consolas,monospace;font-size:11.5px;background:#e8f0f8;border:1px solid #cfdfeb;
border-radius:4px;padding:0 5px;margin:2px 4px 2px 0;display:inline-block}
.ev.v{background:#e6f4ea;border-color:#c3e5cd}
.quote{font-size:12px;color:#3d4a57;background:#f7f9fb;border-left:3px solid #b9c8d6;
padding:4px 8px;margin:5px 0;white-space:pre-wrap}
table{border-collapse:collapse;width:100%;font-size:12.5px;margin:6px 0}
th,td{border:1px solid #dbe1e8;padding:4px 7px;text-align:left;vertical-align:top}
th{background:#eef2f7}
td.n{text-align:right;font-family:Consolas,monospace}
b.v{color:#12283f}
.tag{display:inline-block;font-size:11.5px;padding:0 6px;border-radius:3px;margin-right:4px}
.t-expl{background:#e6f4ea;color:#155724}.t-ctx{background:#e8f0f8;color:#0b5cad}
.t-cand{background:#fff4d6;color:#8a5a00}.t-unres{background:#fdecea;color:#8c1d18}
.t-weak{background:#efeaf7;color:#4b2e83}
"""

STATUS_CLASS = {"EXPLICIT": "t-expl", "CONTEXTUAL": "t-ctx", "CANDIDATE": "t-cand",
                "UNRESOLVED": "t-unres", "WEAK": "t-weak", "MISSING": "t-unres"}


def esc(v) -> str:
    import html as _h
    return _h.escape(cell(v), quote=True)


def snip(text: str, n: int = 190) -> str:
    t = flat(text)
    return t if len(t) <= n else t[:n] + "…"


def ev_chips(rows: list, elements: dict) -> str:
    """证据芯片：element_id + 页码 + 逐字/仅定位；全文只在原文元素面板给出，避免逐卡重复。"""
    out = []
    for x in rows[:8]:
        cls = "ev v" if x["verbatim"] else "ev"
        mark = "逐字" if x["verbatim"] else ("定位" if x["locator"] else "仅元素")
        key = f"{x['document_id']}/{x['element_id']}"
        info = elements.get(key) or {}
        title = (f"{x['anchor_origin']} · 页 {x['page']} · 定位 {x['locator'] or '无'} · "
                 f"元素字符 {info.get('text_chars')} · "
                 + ("自带逐字引文" if x["quote_chars"] else "无逐字引文（不伪造）"))
        out.append(f'<span class="{cls}" title="{esc(title)}">'
                   f'<a href="#el-{esc(x["element_id"])}">{esc(x["element_id"])}</a> · p{esc(x["page"])} · {mark}</span>')
    if len(rows) > 8:
        out.append(f'<span class="ev">另有 {len(rows) - 8} 条，见 final_evidence_v2.jsonl</span>')
    return "".join(out)


def quote_block(text: str, label: str = "原文逐字引文") -> str:
    if not text:
        return ""
    return f'<div class="quote"><span class="k">{label}：</span>{esc(snip(text))}</div>'


def ev_line(rows: list, elements: dict, empty: str = "无证据锚点（见缺口登记）") -> str:
    chips = ev_chips(rows, elements)
    return "<div>" + (chips or f'<span class="ev">{esc(empty)}</span>') + "</div>"


def pseudo_ev(elements: dict, eids: list, origin: str) -> list:
    """只有 element_id 列表的台账行 → ev_chips 可用形状；页码/文档从原文元素岛回查，查不到留空不猜。"""
    out = []
    for e in eids:
        key = next((kk for kk in elements if kk.endswith("/" + e)), "")
        info = elements.get(key) or {}
        out.append({"element_id": e, "page": info.get("page"), "verbatim": False,
                    "locator": "", "anchor_origin": origin, "quote_chars": 0,
                    "document_id": info.get("document_id") or ""})
    return out


def build_final_html_v2(src: dict, arc: dict, ev_rows: list, meta: dict,
                        gates: list, detail: dict, selftest: list, seconds: float) -> str:
    entities = [dict(e, **{k: v for k, v in ENTITY_DEFAULTS.items() if k not in e})
                for e in src["entity_registry"]["entities"]]
    facts = src["canonical_facts"]
    cog = src["cognition_knowledge"]
    rel = arc["relations"]
    chains = src["sample_experiment_chains"]
    elements = meta["elements"]
    ent_by_id = {e["canonical_id"]: e for e in entities}
    ev_by_owner = collections.defaultdict(list)
    for x in ev_rows:
        ev_by_owner[(x["owner_layer"], x["owner_id"])].append(x)

    n = {
        "ENTITY": len(entities), "MAP": len(src["entity_mapping"]),
        "FACT": len(facts), "COGNITION": len(cog), "RELATION": len(rel),
        "CHAIN": len(chains), "REVIEW": len(src["sample_identity_review"]),
        "CANDIDATE": len(src["relation_candidates"]), "CONFLICT": len(src["fact_conflicts"]),
        "ELEMENT": len(elements), "INPUT": len(arc["inputs"]), "RULE": len(P04_RULES),
        "CHANGED": len(src["cognition_classification_changes"]),
        "FACTMAP": len(src["fact_evidence_mapping"]), "RELMAP": len(src["relation_evidence_mapping"]),
        "RAWREL": len(src["raw_relations"]), "EVID": len(ev_rows),
    }

    def section(sid: str, title: str, declared: list, lead: str, body: str) -> str:
        chips = "".join(f'<span class="declared" data-declared="{k}">{v} {esc(zh)}</span>'
                        for k, v, zh in declared)
        return (f'<section id="{sid}"><h2>{esc(title)}{chips}</h2>'
                f'<p class="lead">{lead}</p>{body}</section>')

    def card(kind: str, cid: str, cls: str, body: str) -> str:
        return (f'<article class="card {cls}" data-card="{kind}" id="{esc(kind)}-{esc(cid)}">'
                f'<div><span class="cid">{esc(cid)}</span>{body}</div></article>')

    parts = []

    # ---- 摘要
    st_count = collections.Counter(r["status"] for r in rel)
    merge_c = collections.Counter(f["merge_status"] for f in facts)
    pend = sum(1 for f in facts if not f["sample_id"])
    body = ["<table><tr><th>项</th><th>值</th><th>说明</th></tr>"]
    for k, v, note in (
        ("文献", esc(arc["document"]["document_id"]), snip(arc["document"]["title"], 96)),
        ("规范化实体", n["ENTITY"], f"含 {meta['sample_slots']} 个样品槽位、"
                                    f"{meta['non_identity_slots']} 个非单一样品身份标签"),
        ("规范化事实", n["FACT"], f"归并状态 " + "、".join(f"{k2} {v2}" for k2, v2 in merge_c.items())),
        ("七类科研认知", n["COGNITION"],
         f"申报类别按原文逐字标记复核后重判，不改写原文语句（本阶段 LLM 调用 "
         f"{arc['generation']['llm_calls']} 次）"),
        ("规范化关系", n["RELATION"], "、".join(f"{k2} {v2}" for k2, v2 in st_count.most_common())),
        ("样品—实验链条", n["CHAIN"], f"满链样品 {len(meta['full_chain_samples'])} 个"),
        ("证据行", n["EVID"], f"引用原文元素 {n['ELEMENT']} 个"),
        ("待专家确认", n["REVIEW"] + n["CANDIDATE"] + n["CONFLICT"] + meta["cognition_pending"],
         f"样品身份 {n['REVIEW']}、关系候选 {n['CANDIDATE']}、数值冲突 {n['CONFLICT']}、"
         f"认知类别待定 {meta['cognition_pending']}"),
        ("事实缺规范化样品身份", pend, "保留为缺口，不按数值相近猜测归属"),
        ("LLM 调用", 0, "P04 全程离线，只读复用 P01–P03 盘上产物"),
        ("本阶段耗时", f"{seconds:.1f} 秒", "含证据并集、出口装配、审查页与报告"),
    ):
        body.append(f"<tr><td><b>{esc(k)}</b></td><td>{esc(v)}</td><td>{esc(note)}</td></tr>")
    body.append("</table>")
    if gates:
        body.append(f'<p class="bad">闸门落红 {len(gates)} 项：{esc("、".join(gates))}</p>')
    else:
        body.append("<p>生产闸门落红 0 项；每道闸门配旧形状落红对照，见第 10 面板。</p>")
    body.append("<p>逐条记录请查对应面板：卡片上原始记录 ID / 规范化 ID / 原文证据 element_id / "
                "页码定位 / 状态 / 处理说明六项齐备；缺项在卡片上明写「无（上游未给）」，不补造。</p>")
    parts.append(section("s0", "1. 摘要与阅读指引", [], "".join(body), ""))

    # ---- 输入与只读守恒
    rows = [f'<tr><th>输入</th><th>路径</th><th>SHA256（前 16）</th><th>行数</th><th>本轮是否写过</th></tr>']
    for x in arc["inputs"]:
        rows.append(f'<tr><td class="cid">{esc(x["name"])}</td><td class="raw">{esc(x["path"])}</td>'
                    f'<td class="raw">{esc(x["sha256"][:16])}</td><td class="n">{esc(x.get("rows"))}</td>'
                    f'<td>{"否" if not x.get("written_by_p04") else "是"}</td></tr>')
    rows.append("</table>")
    ut = meta["inputs_untouched"]
    rows.insert(1, f'<p class="lead">上游冻结输入 {len(ut)} 项：{esc(prev_hash_clause(ut))}；'
                  f'本批次被写过的 {sum(1 for x in ut if x["written_during_this_run"])} 项。</p>')
    parts.append(section("s1", "2. 输入指纹与只读守恒",
                         [("INPUT", n["INPUT"], "输入")], "", "".join(rows)))

    # ---- 实体
    body = []
    for e in entities:
        pend_badge = " pending" if e["expert_review_needed"] else ""
        maps = [m for m in src["entity_mapping"] if m["canonical_id"] == e["canonical_id"]]
        ev = ev_by_owner[("ENTITY", e["canonical_id"])]
        b = [f' <span class="tag t-ctx">{esc(e["canonical_layer"])}</span>']
        b.append(f'<b class="v">「{esc(e["canonical_name"])}」</b>')
        if e["alias_names"]:
            b.append(f' <span class="k">别名：</span>{esc("、".join(e["alias_names"]))}')
        b.append(f'<div><span class="k">身份判定：</span>{esc(e["naming_basis"])} · '
                 f'是否单一样品身份 {"是" if e["is_sample_identity"] else "否"} · '
                 f'范围 {esc(e["identity_scope"])} / {esc(e["specificity"])} · '
                 f'来源类 {esc(e["origin_class"])} · 角色 {esc("、".join(e["role_class"] or []))}</div>')
        attrs = []
        for kk, label in (("sample_state", "状态"), ("support", "载体"), ("metal_set", "金属"),
                          ("pd_loading_wt", "Pd 负载 wt%"), ("preparation_route", "路线"),
                          ("material_system", "材料体系")):
            if e.get(kk):
                attrs.append(f"{label}={cell(e[kk])}")
        if attrs:
            b.append(f'<div><span class="k">身份维度：</span>{esc("；".join(attrs))}</div>')
        b.append(f'<div><span class="k">成员原始实体：</span>{esc("、".join(e["member_raw_entity_ids"]))} '
                 f'· <span class="k">原始记录 ID：</span><span class="raw">{esc("、".join(e["member_record_ids"]))}</span></div>')
        b.append(f'<div><span class="k">原始写法逐条：</span>{esc(" ｜ ".join(e["member_surface_forms"]))}</div>')
        if e["merge_rules_applied"]:
            b.append(f'<div><span class="k">归并规则：</span>{esc("、".join(e["merge_rules_applied"]))}</div>')
        if e["upstream_mapping_status"]:
            b.append(f'<div><span class="k">上游对照：</span>{esc(e["upstream_mapping_status"])}'
                     + (f'（{esc(cell(e["upstream_merge_basis"]))}）' if e.get("upstream_merge_basis") else "")
                     + "</div>")
        if e["state_family_canonical_ids"]:
            b.append(f'<div><span class="k">同基态样品族：</span>{esc("、".join(e["state_family_canonical_ids"]))}</div>')
        if e["expert_review_needed"]:
            b.append('<div><span class="tag t-cand">待专家裁定</span>'
                     f'<span class="k">原因见第 8 面板逐条问题清单</span></div>')
        b.append(ev_line(ev, elements))
        if maps:
            b.append('<table><tr><th>原始面</th><th>原始写法</th><th>映射类型</th><th>规则</th><th>说明</th></tr>')
            for m in maps[:6]:
                b.append(f'<tr><td class="raw">{esc(m["raw_face"])}</td><td>{esc(m["raw_surface"])}</td>'
                         f'<td>{esc(m["mapping_kind"])}</td><td class="raw">{esc(m["rule_id"])}</td>'
                         f'<td>{esc(snip(m["merge_basis"] or m["distinct_reason"] or m["note"], 120))}</td></tr>')
            b.append("</table>")
            if len(maps) > 6:
                b.append(f'<p class="lead">另有 {len(maps) - 6} 行映射，完整见 entity_mapping.csv。</p>')
        body.append(card("ENTITY", e["canonical_id"], pend_badge, "".join(b)))
    parts.append(section("s2", "3. 规范化实体与原始写法映射",
                         [("ENTITY", n["ENTITY"], "实体"), ("MAP", n["MAP"], "映射行")],
                         "每个规范化实体自带：原始记录 ID、原始写法逐条、身份维度、归并规则、"
                         "证据锚点。禁止自动合并的四轴（状态 / 负载量 / 路线 / 主文-SI 同名）只在原文证据齐备时才并。",
                         "".join(body)))

    # ---- 事实（按样品分组）
    groups = collections.defaultdict(list)
    for f in facts:
        groups[f["sample_id"] or ""].append(f)
    order = sorted(groups.items(), key=lambda kv: (kv[0] == "", -len(kv[1]), kv[0]))
    body = []
    for sid, fs in order:
        ent = ent_by_id.get(sid)
        head = (f'{esc(ent["canonical_name"])} <span class="raw">（{esc(sid)}）</span>'
                if ent else '<span class="raw">（无规范化样品身份 · 待确认）</span>')
        body.append(f'<h3>样品 {head} · {len(fs)} 条事实</h3>')
        for f in fs:
            ev = ev_by_owner[("FACT", f["fact_id"])]
            cls = "" if f["sample_id"] else " pending"
            if f["conflict_state"]:
                cls = " bad"
            b = [f' <span class="tag t-ctx">{esc(f["fact_kind"])}</span>'
                 f'<b class="v">{esc(snip(f["metric_raw"] or f["metric_canonical"], 90))}</b>']
            if f["value_raw"]:
                b.append(f'<div><span class="k">数值：</span>{esc(f["value_raw"])} {esc(f["unit_raw"])}'
                         f' → <b>{esc(f["value_norm"])}</b> {esc(f["unit_norm"])}'
                         f' <span class="k">（{esc(f["value_status"])}'
                         + (f'；{esc(f["unit_rule"])}' if f["unit_rule"] else "") + "）</span></div>")
            else:
                b.append(f'<div><span class="k">数值：</span>无（定性陈述，不虚构数值）'
                         f' <span class="raw">{esc(f["value_status"])}</span></div>')
            if f["metric_canonical"] and f["metric_canonical"] != f["metric_raw"]:
                b.append(f'<div><span class="k">指标规范化：</span>{esc(f["metric_canonical"])}'
                         f' <span class="raw">{esc(f["metric_rule"])}</span></div>')
            b.append(f'<div><span class="k">样品归属：</span>'
                     + (f'{esc(f["sample_name"])} <span class="raw">{esc(f["sample_id"])}</span> · '
                        f'{esc(f["sample_basis"])}' if f["sample_id"]
                        else "未定（保留待确认，不按数值相近猜测）")
                     + ("；来源含多个样品 ID " + esc("、".join(f["distinct_sample_ids"]))
                        if len(f["distinct_sample_ids"] or []) > 1 else "") + "</div>")
            if f["substrate"] or f["product"] or f["species_mentioned"]:
                b.append(f'<div><span class="k">底物/产物/物种：</span>{esc(f["substrate"] or "—")} → '
                         f'{esc(f["product"] or "—")}'
                         + (f' · {esc("、".join(f["species_mentioned"]))}' if f["species_mentioned"] else "")
                         + "</div>")
            if f["condition_raw"]:
                b.append(quote_block(f["condition_raw"], "原文条件写法"))
            if f["cond_dims"]:
                b.append(f'<div><span class="k">条件维度：</span>{esc(json.dumps(f["cond_dims"], ensure_ascii=False))}'
                         f' <span class="raw">签名 {esc(f["cond_sig"])}</span></div>')
            b.append(f'<div><span class="k">来源记录（{f["source_count"]} 行，逐条保留）：</span>'
                     f'<span class="raw">{esc("、".join(f["record_ids"][:6]))}'
                     + ("…" if len(f["record_ids"]) > 6 else "") + "</span></div>")
            for s in f["sources"][:3]:
                b.append(f'<div class="raw"><span class="k">·</span> {esc(s["face"])} · '
                         f'{esc(s["record_id"] or s["row_uid"])} · 原文「{esc(snip(s["surface"], 110))}」'
                         + (f' · 候选值 {esc(json.dumps(s["value_candidates"], ensure_ascii=False)[:110])}'
                            if s.get("value_candidates") else "") + "</div>")
            if len(f["sources"]) > 3:
                b.append(f'<p class="lead">另有 {len(f["sources"]) - 3} 个来源行，完整见 canonical_facts.jsonl。</p>')
            b.append(f'<div><span class="k">归并：</span>{esc(f["merge_status"])}'
                     + (f' · {esc(f["merge_note"])}' if f["merge_status"] != "SINGLE_SOURCE" else "")
                     + f' · <span class="k">上游状态：</span>{esc(f["origin"])} / {esc(f["information_status"])}'
                     + (f' · <span class="k">血统：</span>{esc("、".join(f["lineage"]))}'))
            if f["conflict_state"]:
                b.append(f'<div><span class="tag t-unres">数值冲突未消解</span>'
                         f'<span class="k">冲突组 {esc(f["conflict_group"])} — 见第 8 面板，'
                         f'不擅自取任一值为真</span></div>')
            b.append(ev_line(ev, elements, "无证据锚点"))
            body.append(card("FACT", f["fact_id"], cls, "".join(b)))
    parts.append(section("s3", "4. 规范化事实（按样品分组，不混样品）",
                         [("FACT", n["FACT"], "事实"), ("FACTMAP", n["FACTMAP"], "证据映射行")],
                         "分组只按规范化样品 ID；一条事实内绝不混入两个样品的记录。"
                         "数值保留原始写法与单位，同时给出标准化表达与换算规则。", "".join(body)))

    # ---- 认知
    body = []
    for x in cog:
        ev = ev_by_owner[("COGNITION", x["cognition_id"])]
        cls = " pending" if x["category_status"] == "UNRESOLVED_FOR_EXPERT" else ""
        b = [f' <span class="tag t-ctx">{esc(x["category_final_zh"])}</span>'
             f'<b class="v">{esc(snip(x["statement"], 130))}</b>']
        b.append(f'<div><span class="k">类别复核：</span>申报 {esc(x["category_declared"])}'
                 f' → 最终 {esc(x["category_final"])} · {esc(x["category_status"])}'
                 + f'<div><span class="k">复核依据：</span>{esc(x["category_reason"])}</div>')
        b.append(f'<div><span class="k">陈述语气：</span>{esc(x["voice_state_zh"])}'
                 f'（{esc(x["voice_state"])}）· 逐字重合度 {esc(x["statement_verbatim_overlap"])} · '
                 f'{esc(x["voice_basis"])}</div>')
        b.append(f'<div><span class="k">主题 / 范围：</span>{esc(x["subject"] or "—")} · '
                 f'{esc(x["scope"] or "—")} <span class="raw">{esc(x["scope_state_recoin"])}</span></div>')
        b.append(f'<div><span class="k">挂载：</span>'
                 f'规范化事实 {esc("、".join(x["canonical_fact_ids"]) or "无（同锚点候选见 link_basis）")} · '
                 f'规范化实体 {esc("、".join(x["canonical_entity_ids"]) or "无")} · '
                 f'样品 {esc("、".join(x["canonical_sample_ids"]) or "未定")}</div>')
        b.append(f'<div><span class="k">挂载依据：</span>{esc(x["link_basis"])} · '
                 f'<span class="k">历史痕迹：</span><span class="raw">{esc(x["item_id"])} / '
                 f'{esc("、".join(x["legacy_fact_ids"]) or "无 legacy fact")}</span></div>')
        if x.get("inherited_findings") and x["inherited_findings"] not in ("[]", ""):
            b.append(f'<div><span class="k">继承标记：</span>{esc(x["inherited_findings"])}</div>')
        b.append(quote_block(x["evidence_quote"], "原文引文"))
        b.append(f'<div>{ev_chips(ev, elements)}</div>')
        body.append(card("COGNITION", x["cognition_id"], cls, "".join(b)))
    parts.append(section("s4", "5. 七类科研认知知识",
                         [("COGNITION", n["COGNITION"], "条目"),
                          ("CHANGED", n["CHANGED"], "分类变更登记")],
                         f"认知类别按原文标记复核：{arc['generation']['llm_calls']} 次 LLM 条件下"
                         "不强改需语义判断的类别，"
                         "凡需人来定的都登记为待确认；系统推断不得写成作者结论。", "".join(body)))

    # ---- 关系
    by_status = collections.defaultdict(list)
    for r in rel:
        by_status[r["status"]].append(r)
    body = []
    for st in ("EXPLICIT", "CONTEXTUAL", "WEAK", "CANDIDATE", "UNRESOLVED"):
        rs = by_status.get(st, [])
        if not rs:
            continue
        body.append(f'<h3>状态 {st} · {len(rs)} 条</h3>')
        for r in rs:
            ev = ev_by_owner[("RELATION", r["relation_id"])]
            cls = " bad" if r["status"] == "UNRESOLVED" else (" pending" if r["pending_expert"] else " ok")
            subj, obj = r["subject"], r["object"]
            b = [f' <span class="tag {STATUS_CLASS[r["status"]]}">{esc(r["status"])}</span>'
                 f'<b class="v">{esc(r["predicate"])} {esc(r["predicate_zh"])}</b>']
            if r["statement"]:
                b.append(f' — {esc(snip(r["statement"], 120))}')
            b.append(f'<div><span class="k">主语：</span>{esc(subj["raw_label"] or "—")} '
                     f'<span class="raw">原文 ref {esc(subj["raw_ref"] or "无")}</span> → '
                     f'{esc("、".join(subj["canonical_ids"]) or "未解析")} '
                     f'<span class="raw">{esc("；".join(subj["resolution_basis"]))}</span></div>')
            b.append(f'<div><span class="k">宾语：</span>{esc(obj["raw_label"] or "—")} '
                     f'<span class="raw">原文 ref {esc(obj["raw_ref"] or "无")}</span> → '
                     f'{esc("、".join(obj["canonical_ids"]) or "未解析")} '
                     f'<span class="raw">{esc("；".join(obj["resolution_basis"]))}</span></div>')
            b.append(f'<div><span class="k">样品：</span>'
                     + (f'{esc("、".join(f"{s}（{nm}）" for s, nm in zip(r["sample_ids"], r["sample_names"])))}'
                        if r["sample_ids"] else "未定（不猜测归属）")
                     + f' · <span class="k">来源面：</span>{esc("、".join(r["source_faces"]))}'
                     + f' · <span class="k">含严格层来源：</span>{"是" if r["has_strict_source"] else "否"}</div>')
            if r["qualifiers"]:
                b.append(f'<div><span class="k">限定：</span>{esc(json.dumps(r["qualifiers"], ensure_ascii=False))}</div>')
            b.append(f'<div><span class="k">读法约束：</span>{esc(r["causal_reading"])}</div>')
            b.append(f'<div><span class="k">状态理由：</span>{esc(r["status_reason"])}</div>')
            b.append(f'<div><span class="k">原始关系（{r["raw_relation_count"]} 条，逐条留原文写法）：</span>'
                     f'<span class="raw">{esc("、".join(r["raw_relation_ids"][:5]))}'
                     + ("…" if len(r["raw_relation_ids"]) > 5 else "") + "</span></div>")
            for rf in r["raw_faces"][:3]:
                b.append(f'<div class="raw">· {esc(rf["raw_id"])} ｜ {esc(rf["predicate"])} ｜ '
                         f'{esc(rf["subject_ref"] or rf["subject_label"] or "—")}'
                         f'〔{esc(snip(rf["subject_label"], 60))}〕→ '
                         f'{esc(rf["object_ref"] or rf["object_label"] or "—")}'
                         f'〔{esc(snip(rf["object_label"], 60))}〕</div>')
            if len(r["raw_faces"]) > 3:
                b.append(f'<p class="lead">另有 {len(r["raw_faces"]) - 3} 个原始关系面，完整见 raw_relations.jsonl。</p>')
            b.append(ev_line(ev, elements, "无原文定位（上游台账只给文字）"))
            body.append(card("RELATION", r["relation_id"], cls, "".join(b)))
    parts.append(section("s5", "6. 科学关系（六态，含原始关系写法）",
                         [("RELATION", n["RELATION"], "关系"),
                          ("RAWREL", n["RAWREL"], "原始关系"),
                          ("RELMAP", n["RELMAP"], "证据映射行")],
                         "关系按状态分组：显式只允许有严格层来源；候选层不得冒充严格层；"
                         "跨样品且无同锚点原文的一律降为未决。", "".join(body)))

    # ---- 链条
    body = ['<table><tr><th>样品</th><th>规范化 ID</th><th>E1 样品→制备</th><th>E2 制备→表征</th>'
            '<th>E3 表征→条件</th><th>E4 条件→性能</th><th>E5 性能→观点</th><th>显式环</th><th>缺失环</th></tr>']
    for chn in chains:
        cells = "".join(f'<td><span class="tag {STATUS_CLASS.get(chn[f"E{i}_status"], "t-ctx")}">'
                        f'{esc(chn[f"E{i}_status"])}</span></td>' for i in range(1, 6))
        body.append(f'<tr><td>{esc(chn["sample_name"])}</td><td class="raw">{esc(chn["sample_id"])}</td>'
                    f'{cells}<td class="n">{esc(chn["explicit_edges"])}</td>'
                    f'<td class="n">{esc(chn["missing_edges"])}</td></tr>')
    body.append("</table>")
    for chn in chains:
        gaps = [f'E{i}：{esc(chn[f"E{i}_gap"])}' for i in range(1, 6) if chn[f"E{i}_gap"]]
        ev = [f'E{i}={esc(chn[f"E{i}_evidence"])}' for i in range(1, 6) if chn[f"E{i}_evidence"]]
        body.append(card("CHAIN", chn["chain_id"], " pending" if int(chn["missing_edges"]) else "",
                         f'<b class="v">{esc(chn["sample_name"])}</b>'
                         f'<span class="raw"> {esc(chn["sample_id"])} · 关系 {esc(chn["relation_ids"])}</span>'
                         + (f'<div><span class="k">断链归因：</span>{"；".join(gaps)}</div>' if gaps else "")
                         + (f'<div><span class="k">证据：</span>{esc("；".join(ev))}</div>' if ev else "")))
    parts.append(section("s6", "7. 样品—制备—表征—条件—性能—观点链条",
                         [("CHAIN", n["CHAIN"], "样品链条")],
                         "环节状态沿用 P03 判定（显式 / 上下文 / 候选 / 缺失），缺口逐条写明原因；"
                         "链条在严格层断开属真实缺口，本阶段不虚构补链。", "".join(body)))

    # ---- 待专家确认
    body = ["<h3>7.1 样品身份待裁定（" + str(n["REVIEW"]) + " 条）</h3>"]
    for x in src["sample_identity_review"]:
        eids = [t for t in re.split(r"[;\s]+", x["evidence_element_ids"] or "") if t]
        ev_html = ev_line(pseudo_ev(elements, eids, "REVIEW_ELEMENT_ONLY"),
                          elements, "该裁定行无原文元素")
        body.append(card("REVIEW", x["review_id"], " pending",
                         f'<span class="tag t-cand">{esc(x["issue_class"])}</span>'
                         f'<span class="tag t-ctx">{esc(x["severity"])}</span>'
                         f'<b class="v">{esc(x["subject_surfaces"])}</b>'
                         f'<div><span class="k">涉及原始 ID：</span><span class="raw">{esc(x["subject_raw_ids"])}</span>'
                         f' → <span class="raw">{esc(x["candidate_canonical_ids"])}</span></div>'
                         f'<div><span class="k">为何未并：</span>{esc(x["why_not_merged"])}</div>'
                         f'<div><span class="k">请专家裁定：</span>{esc(x["question_for_expert"])}</div>'
                         f'<div><span class="k">默认处置（未裁定时）：</span>{esc(x["default_handling"])}</div>'
                         + ev_html))
    body.append("<h3>7.2 关系候选待确认（" + str(n["CANDIDATE"]) + " 条）</h3>")
    for x in src["relation_candidates"]:
        cls = " bad" if x["status"] == "UNRESOLVED" else " pending"
        body.append(card("CANDIDATE", x["candidate_no"], cls,
                         f'<span class="tag {STATUS_CLASS.get(x["status"], "t-ctx")}">{esc(x["status"])}</span>'
                         f'<span class="tag t-ctx">{esc(x["predicate"])}</span>'
                         f'<b class="v">{esc(x["subject_label"])} → {esc(x["object_label"])}</b>'
                         f'<div><span class="k">原始 ID：</span><span class="raw">{esc(x["raw_id"])}</span> · '
                         f'<span class="k">核查结论：</span>{esc(x["audit_class"])} {esc(x["class_reason"])}</div>'
                         f'<div><span class="k">端点解析：</span>{esc(x["subject_canonical"] or "未解析")} / '
                         f'{esc(x["object_canonical"] or "未解析")} — {esc(x["resolution_note"] or x["resolution_basis"])}</div>'
                         f'<div><span class="k">为何不入严格层：</span>{esc(x["why_not_strict"] or x["declared_reason"])}</div>'
                         f'<div><span class="k">处置：</span>{esc(x["disposition"])} → '
                         f'<span class="raw">{esc(x["canonical_relation_id"] or x["duplicate_of"] or "保持独立")}</span></div>'))
    body.append("<h3>7.3 数值冲突未消解（" + str(n["CONFLICT"]) + " 组）</h3>")
    for x in src["fact_conflicts"]:
        body.append(card("CONFLICT", x["conflict_id"], " bad",
                         f'<b class="v">{esc(x["sample_name"])} · {esc(x["metric_canonical"])}</b>'
                         f'<div><span class="k">不同前提：</span>{esc(x["premise"])}'
                         f' <span class="raw">强度 {esc(x["premise_strength"])}</span></div>'
                         f'<div><span class="k">条件签名：</span><span class="raw">{esc(x["condition_sigs"])}</span></div>'
                         f'<div><span class="k">冲突取值：</span>{esc(x["distinct_values"])}</div>'
                         f'<div><span class="k">涉及事实：</span><span class="raw">{esc(x["fact_ids"])}</span></div>'
                         f'<div><span class="k">数值对核对：</span>{esc(x["value_pair_checks"])}</div>'
                         f'<div><span class="k">处置：</span>{esc(x["handling"])}（不取任一值为真、不删数据）</div>'))
    parts.append(section("s7", "8. 待专家确认与未决缺口",
                         [("REVIEW", n["REVIEW"], "身份裁定"),
                          ("CANDIDATE", n["CANDIDATE"], "关系候选"),
                          ("CONFLICT", n["CONFLICT"], "数值冲突")],
                         "本面板之外还有：事实缺规范化样品身份 "
                         + str(meta["facts_without_sample_identity"])
                         + " 条、关系无原文定位 " + str(meta["relations_without_anchor"])
                         + " 条、认知类别待语义判断 " + str(meta["cognition_pending"])
                         + " 条，全部原样保留，不做猜测性归属。", "".join(body)))

    # ---- 原文元素索引
    body = []
    for key in sorted(elements, key=lambda k: (k.split("/")[0], str((elements[k] or {}).get("page")), k)):
        info = elements[key]
        eid = info["element_id"]
        cited = "、".join(f"{k2} {v2}" for k2, v2 in info["cited_by"].items() if v2)
        body.append(
            f'<article class="card" data-card="ELEMENT" id="el-{esc(eid)}">'
            f'<div><span class="cid">{esc(eid)}</span> '
            f'<span class="tag t-ctx">{esc(info["element_type"])}</span>'
            f'<span class="k">文档</span> {esc(info["document_id"])} · '
            f'<span class="k">页</span> {esc(info["page"])} · '
            f'<span class="k">字符</span> {esc(info["text_chars"])} · '
            f'<span class="k">被引</span> {esc(cited)} · '
            f'<span class="k">IR 命中</span> {"是" if info["element_found"] else "否（不伪造文本）"}</div>'
            + f'<div class="quote">{esc(info["text"])}</div></article>')
    parts.append(section("s8", "9. 原文元素证据索引",
                         [("ELEMENT", n["ELEMENT"], "元素"), ("EVID", n["EVID"], "证据行")],
                         "各面板证据芯片链接到此处的 element_id，全文只存一份。逐字引文只在原文确实存在处标注；"
                         "stage 台账 quote 为空时只给定位，不补造引文。", "".join(body)))

    # ---- 规则与闸门
    body = ["<h3>9.1 本阶段规则</h3><table><tr><th>规则</th><th>口径</th></tr>"]
    for k, v in P04_RULES.items():
        body.append(f'<tr><td class="cid">{esc(k)}</td><td>{esc(v)}</td></tr>')
    body.append("</table><h3>9.2 继承的规则集</h3>")
    for tag, rules in (("P01 实体", src["entity_registry"].get("rules") or RULES),
                       ("P02A 事实", src["p02a_registry"]["rules"]),
                       ("P02B 认知", src["p02b_registry"]["rules"]),
                       ("P03 关系", src["p03_registry"]["rules"])):
        body.append(f'<h4>{esc(tag)}</h4><table><tr><th>编号</th><th>口径</th></tr>')
        for k, v in rules.items():
            body.append(f'<tr><td class="cid">{esc(k)}</td><td>{esc(v)}</td></tr>')
        body.append("</table>")
    body.append("<h3>9.3 闸门与旧形状落红对照</h3><table><tr><th>闸门</th><th>本轮</th>"
                "<th>旧形状</th><th>变异</th></tr>")
    for x in selftest:
        body.append(f'<tr><td class="cid">{esc(x["gate"])}</td>'
                    f'<td>{"落红" if x["clean_shape_fires"] else "绿"}</td>'
                    f'<td>{"落红" if x.get("old_shape_fires") else esc(x.get("verdict"))}</td>'
                    f'<td>{esc(snip(x["mutation"], 160))}</td></tr>')
    body.append("</table>")
    if gates:
        body.append("<h3>9.4 落红明细</h3>")
        for g in gates:
            body.append(f'<div class="quote"><b>{esc(g)}</b>：{esc(json.dumps(detail.get(g), ensure_ascii=False)[:900])}</div>')
    parts.append(section("s9", "10. 规则、闸门与自检台",
                         [("RULE", n["RULE"], "规则"),
                          ("FROZEN", len(src["entity_registry"]["inputs"]), "上游冻结输入")],
                         "闸门报绿必须有旧形状落红对照；不可执行的自测项必须显式登记，不得静默通过。",
                         "".join(body)))

    navs = [("s0", "摘要"), ("s1", "输入守恒"), ("s2", "实体"), ("s3", "事实"), ("s4", "认知"),
            ("s5", "关系"), ("s6", "链条"), ("s7", "待确认"), ("s8", "原文元素"), ("s9", "规则闸门")]
    doc = ("<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
           f"<title>{DOC} 最终知识档案 v2 审查页</title><style>{HTML_CSS}</style></head><body>"
           f'<header><h1>{DOC} 单篇文献 · 规范化最终知识档案 v2（科研人员审查页）</h1>'
           f'<div class="sub">{esc(arc["document"]["title"])} ｜ {esc(arc["document"]["source_line"][:180])}…'
           f' ｜ 生成 {esc(arc["generation"]["generated_at"])} ｜ 离线，'
           f'LLM 调用 {arc["generation"]["llm_calls"]} 次 ｜ 耗时 {seconds:.1f} 秒</div></header>'
           '<nav>' + "".join(f'<a href="#{i}">{esc(t)}</a>' for i, t in navs) + "</nav><main>"
           + "".join(parts) + "</main></body></html>")
    path = OUT / HTML_NAME
    path.write_text(doc, encoding="utf-8")
    return doc


# ------------------------------------------------------------------ P04 闸门


def resolve_in(path_str: str) -> pathlib.Path:
    p = pathlib.Path(path_str)
    return p if p.is_absolute() else PILOT / p


def html_units(html_text: str) -> dict:
    """按文件字节解析每个面板声明的条数（data-declared）与实际渲染卡片数（data-card）。"""
    out = {}
    for sec in re.split(r'<section id="', html_text)[1:]:
        sid = sec.split('"', 1)[0]
        for kind, val in re.findall(r'data-declared="([A-Z_]+)">(\d+)', sec):
            out[kind] = {"section": sid, "declared": int(val),
                         "rendered": len(re.findall(f'data-card="{kind}"', sec))}
    return out


CARD_KINDS_FINAL = {"ENTITY", "FACT", "COGNITION", "RELATION", "CHAIN",
                    "REVIEW", "CANDIDATE", "CONFLICT", "ELEMENT"}


def gate_final_rows_not_conserved(ruler: list) -> list:
    """四面口径：上游注册表汇总 / P01–P03 产物文件 / P04 出口文件 / HTML 声明，任一漂移即落红。

    archive 或 html 为 None 表示该指标不在出口文件/面板里单独成行，跳过该面对比（显式记录在案）。
    """
    bad = []
    for x in ruler:
        faces = {k: v for k, v in (("registry", x["registry"]), ("product", x["product"]),
                                   ("archive", x["archive"]), ("html", x.get("html"))) if v is not None}
        if len(set(faces.values())) > 1:
            bad.append({"metric": x["metric"], **faces})
    return bad


def p04_disk_counts() -> dict:
    """从盘上回读，作为 HTML 面板读数的独立对照面（不吃内存对象）。"""
    k = json.loads((OUT / "final_knowledge_v2.json").read_text(encoding="utf-8"))
    er = json.loads((OUT / "entity_registry.json").read_text(encoding="utf-8"))
    return {
        "entities": len(k["entities"]),
        "entity_mapping_rows": len(k["entity_mapping"]),
        "sample_identity_review_rows": len(k["sample_identity_review"]),
        "facts": len(k["facts"]),
        "fact_conflict_groups": len(k["fact_conflicts"]),
        "cognition_rows": len(k["cognition"]),
        "cognition_change_rows": len(k["cognition_classification_changes"]),
        "relations": len(load_jsonl(OUT / "final_relations_v2.jsonl")),
        "evidence_rows": len(load_jsonl(OUT / "final_evidence_v2.jsonl")),
        "elements": len(k["elements"]),
        "chains": len(k["chains"]),
        "raw_relation_rows": len(load_jsonl(OUT / "raw_relations.jsonl")),
        "relation_candidate_rows": len(csv_rows(OUT / "relation_candidates.csv")),
        "fact_evidence_mapping_rows": len(csv_rows(OUT / "fact_evidence_mapping.csv")),
        "relation_evidence_mapping_rows": len(csv_rows(OUT / "relation_evidence_mapping.csv")),
        "inputs_rows": len(k["inputs"]),
        "rules": len(k["rules"]),
        "frozen_inputs": len(er["inputs"]),
    }


def gate_raw_trace_missing(bundle: dict) -> list:
    miss = []
    for e in bundle["entities"]:
        if not (e.get("member_record_ids") or e.get("member_row_uids")):
            miss.append({"layer": "ENTITY", "id": e["canonical_id"], "field": "member_record_ids"})
    for f in bundle["facts"]:
        if not (f.get("record_ids") or f.get("row_uids")):
            miss.append({"layer": "FACT", "id": f["fact_id"], "field": "record_ids/row_uids"})
    for r in bundle["relations"]:
        if not r.get("raw_relation_ids") or not r.get("raw_faces"):
            miss.append({"layer": "RELATION", "id": r["relation_id"], "field": "raw_relation_ids/raw_faces"})
    for x in bundle["cognition"]:
        if not x.get("item_id"):
            miss.append({"layer": "COGNITION", "id": x["cognition_id"], "field": "item_id"})
    return miss


def gate_sample_mixed_in_one_fact(facts: list) -> list:
    bad = []
    for f in facts:
        sids = sorted({s.get("sample_id") for s in (f.get("sources") or []) if s.get("sample_id")})
        declared = sorted(f.get("distinct_sample_ids") or [])
        if len(sids) > 1 or len(declared) > 1:
            bad.append({"fact_id": f["fact_id"], "source_sample_ids": sids,
                        "distinct_sample_ids": declared})
    return bad


def gate_strict_record_without_evidence(bundle: dict) -> list:
    bad = []
    for f in bundle["facts"]:
        strict = [s for s in (f.get("sources") or []) if str(s.get("face", "")).startswith("A:")]
        if strict and not (f.get("evidence_element_ids")
                           or any(s.get("element_ids") for s in f["sources"])):
            bad.append({"layer": "FACT", "id": f["fact_id"], "why": "严格层来源却无任何 element 锚点"})
    for r in bundle["relations"]:
        if r.get("has_strict_source") and r["status"] == "EXPLICIT" and not r.get("anchor_count"):
            bad.append({"layer": "RELATION", "id": r["relation_id"], "why": "显式关系无原文锚点"})
    return bad


def gate_evidence_owner_dangling(ev_rows: list, id_sets: dict) -> list:
    bad = []
    for x in ev_rows:
        layer = x["owner_layer"]
        if x["owner_id"] not in id_sets.get(layer, set()):
            bad.append({"evidence_uid": x["evidence_uid"], "owner_layer": layer,
                        "owner_id": x["owner_id"]})
    return bad


def gate_evidence_uid_unique(ev_rows: list) -> list:
    """R-N4：UID 是逐条回溯与去重的抓手，两行不同锚点撞同一个 UID 即判据失效。"""
    c = collections.Counter(x["evidence_uid"] for x in ev_rows)
    return [{"evidence_uid": u, "rows": n,
             "owners": sorted({f"{x['owner_layer']}:{x['owner_id']}/{x['anchor_origin']}"
                               for x in ev_rows if x["evidence_uid"] == u})}
            for u, n in c.items() if n > 1]


def gate_element_text_missing(ev_rows: list, elements: dict) -> dict:
    bad, not_found = [], []
    for x in ev_rows:
        info = elements.get(f"{x['document_id']}/{x['element_id']}")
        if info is None:
            bad.append({"evidence_uid": x["evidence_uid"], "why": "原文元素岛缺该 element_id"})
            continue
        if bool(x["element_found"]) != bool(info["element_found"]):
            bad.append({"evidence_uid": x["evidence_uid"], "why": "证据行与元素岛的 IR 命中标志不一致"})
        if info["element_found"] and not info["text"]:
            bad.append({"evidence_uid": x["evidence_uid"], "why": "IR 命中却无文本"})
        if not info["element_found"]:
            not_found.append(x["element_id"])
    return {"violations": bad, "element_not_in_ir": sorted(set(not_found))}


def gate_relation_cross_sample_in_final(relations: list) -> list:
    bad = []
    for r in relations:
        s1 = set(r["subject"].get("sample_ids") or [])
        s2 = set(r["object"].get("sample_ids") or [])
        if r["status"] == "EXPLICIT" and s1 and s2 and not (s1 & s2) \
                and not r.get("shared_anchor_element_ids"):
            bad.append({"relation_id": r["relation_id"], "subject_samples": sorted(s1),
                        "object_samples": sorted(s2)})
    return bad


def gate_status_domain_final(bundle: dict) -> list:
    bad = []
    for e in bundle["entities"]:
        if e["canonical_layer"] not in STATUS_DOMAIN_FINAL["entity_layer"]:
            bad.append({"kind": "ENTITY_LAYER", "id": e["canonical_id"], "value": e["canonical_layer"]})
    for f in bundle["facts"]:
        if f["fact_kind"] not in STATUS_DOMAIN_FINAL["fact_kind"]:
            bad.append({"kind": "FACT_KIND", "id": f["fact_id"], "value": f["fact_kind"]})
        if f["merge_status"] not in STATUS_DOMAIN_FINAL["fact_merge_status"]:
            bad.append({"kind": "FACT_MERGE", "id": f["fact_id"], "value": f["merge_status"]})
    for x in bundle["cognition"]:
        if x["category_final"] not in STATUS_DOMAIN_FINAL["cognition_category"]:
            bad.append({"kind": "COGNITION_CATEGORY", "id": x["cognition_id"], "value": x["category_final"]})
    for r in bundle["relations"]:
        if r["status"] not in STATUS_DOMAIN_FINAL["relation"]:
            bad.append({"kind": "RELATION_STATUS", "id": r["relation_id"], "value": r["status"]})
    return bad


def gate_html_claim_not_recomputed(units: dict, disk_counts: dict) -> list:
    bad = []
    for kind, x in units.items():
        if kind in CARD_KINDS_FINAL:
            if x["rendered"] != x["declared"]:
                bad.append({"kind": kind, "why": "面板声明条数≠实际渲染卡片数", **x})
        elif disk_counts.get(kind) != x["declared"]:
            bad.append({"kind": kind, "why": "面板声明条数≠磁盘复算", "disk": disk_counts.get(kind), **x})
    missing = sorted(CARD_KINDS_FINAL - set(units))
    if missing:
        bad.append({"kind": "|".join(missing), "why": "卡片面板未声明条数"})
    return bad


def gate_raw_untouched(records: list) -> dict:
    bad, unverifiable, checked = [], [], 0
    for x in records:
        p = resolve_in(x["path"])
        if not p.exists() or not p.is_file():
            unverifiable.append({"name": x["name"], "path": x["path"], "from": x["from"]})
            continue
        if sha256(p) != x["sha256"]:
            bad.append({"name": x["name"], "path": x["path"], "from": x["from"]})
        checked += 1
    return {"violations": bad, "unverifiable_path_kind": unverifiable, "checked": checked}


# ------------------------------------------------------------------ P04 自测台（旧形状落红）


def run_p04_selftest(bundle: dict, ruler: list, units: dict, disk_counts: dict,
                     sha_records: list, html_text: str, raw_red: list) -> list:
    rows = []

    def check(gate: str, mutation: str, fn) -> None:
        clean = bool(raw_red.get(gate))
        try:
            fired = bool(fn())
        except Exception as exc:  # 变异打不出红不等于闸门失效，必须显式登记
            rows.append({"gate": gate, "clean_shape_fires": clean, "old_shape_fires": False,
                         "mutation": mutation, "verdict": f"NOT_EXERCISABLE:{type(exc).__name__}:{exc}"})
            return
        rows.append({"gate": gate, "clean_shape_fires": clean, "old_shape_fires": fired,
                     "mutation": mutation,
                     "verdict": "PASS_旧形状落红" if fired and not clean else
                                ("FAIL_闸门恒绿" if not fired else "PASS_旧形状落红（本轮已红）")})

    if len(ruler) >= 2:
        m = copy.deepcopy(ruler)
        m[0]["archive"] = m[0]["archive"] - 1
        check("FINAL_ROWS_NOT_CONSERVED", f"把「{m[0]['metric']}」的出口面计数改小 1 后重算",
              lambda: gate_final_rows_not_conserved(m))
    else:
        check("FINAL_ROWS_NOT_CONSERVED", "无 ruler 行可变异", lambda: False)

    f0 = bundle["facts"][0]
    m = copy.deepcopy(bundle["facts"])
    m[0]["record_ids"] = []
    m[0]["row_uids"] = []
    check("RAW_TRACE_MISSING", f"抹掉事实 {f0['fact_id']} 的 record_ids / row_uids 原始痕迹后重算",
          lambda: gate_raw_trace_missing({**bundle, "facts": m}))

    f1 = next((f for f in bundle["facts"] if f.get("sample_id")), bundle["facts"][0])
    other = next((e["canonical_id"] for e in bundle["entities"]
                  if e["canonical_layer"] == "SAMPLE" and e["canonical_id"] != f1.get("sample_id")), "NRM-S-9999")
    m = copy.deepcopy(bundle["facts"])
    m[bundle["facts"].index(f1)]["distinct_sample_ids"] = [f1.get("sample_id") or "", other]
    check("SAMPLE_MIXED_IN_ONE_FACT",
          f"给事实 {f1['fact_id']} 追加第二个规范化样品身份 {other}（模拟跨样品混条）后重算",
          lambda: gate_sample_mixed_in_one_fact(m))

    f2 = next((f for f in bundle["facts"]
               if str((f["sources"] or [{}])[0].get("face", "")).startswith("A:")
               and any(s.get("element_ids") for s in f["sources"])), None)
    if f2:
        m = copy.deepcopy(bundle["facts"])
        row = m[bundle["facts"].index(f2)]
        row["evidence_element_ids"] = []
        for s in row["sources"]:
            s["element_ids"] = []
        check("STRICT_RECORD_WITHOUT_EVIDENCE",
              f"清空严格层事实 {f2['fact_id']} 的全部 element 锚点后重算",
              lambda: gate_strict_record_without_evidence({**bundle, "facts": m}))
    else:
        check("STRICT_RECORD_WITHOUT_EVIDENCE", "盘上无带锚点的严格层事实可变异", lambda: False)

    if bundle["evidence"]:
        m = copy.deepcopy(bundle["evidence"])
        m[0]["owner_id"] = "NRMX-9999"
        check("EVIDENCE_OWNER_DANGLING",
              f"把证据行 {bundle['evidence'][0]['evidence_uid']} 的归属 ID 换成不存在的名",
              lambda: gate_evidence_owner_dangling(m, bundle["id_sets"]))
    else:
        check("EVIDENCE_OWNER_DANGLING", "无证据行可变异", lambda: False)

    if len(bundle["evidence"]) >= 2:
        m = copy.deepcopy(bundle["evidence"])
        m[1]["evidence_uid"] = m[0]["evidence_uid"]
        check("EVIDENCE_UID_NOT_UNIQUE",
              f"把证据行 {bundle['evidence'][1]['evidence_uid']} 的 UID 撞成 {m[0]['evidence_uid']}"
              "（模拟 UID 少带锚点来源维度）后重算",
              lambda: gate_evidence_uid_unique(m))
    else:
        check("EVIDENCE_UID_NOT_UNIQUE", "证据行少于 2 行，无法造撞号", lambda: False)

    m = copy.deepcopy(bundle["evidence"])
    m[0]["element_id"] = f"{DOC}_p99_e9999"
    m[0]["document_id"] = DOC
    check("ELEMENT_TEXT_MISSING",
          f"把证据行 {bundle['evidence'][0]['evidence_uid']} 的 element_id 改成 IR 里不存在的号",
          lambda: gate_element_text_missing(m, bundle["elements"])["violations"])

    r1 = next((r for r in bundle["relations"] if r["status"] == "EXPLICIT"), None)
    if r1:
        m = copy.deepcopy(bundle["relations"])
        row = m[bundle["relations"].index(r1)]
        row["subject"]["sample_ids"] = [other]
        row["shared_anchor_element_ids"] = []
        check("RELATION_ENDPOINT_CROSS_SAMPLE_IN_FINAL",
              f"把显式关系 {r1['relation_id']} 主语样品改为 {other} 并清掉同锚点证据",
              lambda: gate_relation_cross_sample_in_final(m))
    else:
        check("RELATION_ENDPOINT_CROSS_SAMPLE_IN_FINAL", "无显式关系可变异", lambda: False)

    r0 = bundle["relations"][0]
    m = copy.deepcopy(bundle["relations"])
    m[0]["status"] = "NEEDS_REVIEW"
    check("STATUS_OUT_OF_DOMAIN_FINAL", f"把 {r0['relation_id']} 的状态写成域外值 NEEDS_REVIEW（人工终态禁用）",
          lambda: gate_status_domain_final({**bundle, "relations": m}))

    kinds = [k for k, x in units.items() if k in CARD_KINDS_FINAL]
    if kinds and html_text:
        kind = kinds[0]
        idx = html_text.rfind(f'data-card="{kind}"')
        mutated = html_text[:idx] + html_text[idx:].replace(f'data-card="{kind}"', 'data-card="XX"', 1)
        check("HTML_CLAIM_NOT_RECOMPUTED",
              f"从 HTML 里删掉最后一张 {kind} 卡片的面板标记后重算面板读数",
              lambda: gate_html_claim_not_recomputed(html_units(mutated), disk_counts))
    else:
        check("HTML_CLAIM_NOT_RECOMPUTED", "HTML 无卡片面板可变异", lambda: False)

    if sha_records:
        m = copy.deepcopy(sha_records)
        m[0]["sha256"] = "0" * 64
        check("RAW_UNTOUCHED", f"把冻结输入「{m[0]['name']}」的登记哈希换成全 0 后重算",
              lambda: gate_raw_untouched(m)["violations"])
    else:
        check("RAW_UNTOUCHED", "注册表未登记任何文件级输入哈希", lambda: False)

    return rows


# ------------------------------------------------------------------ P04 出口装配


def run_p04(c: Inputs) -> dict:
    t_start = time.monotonic()
    src = read_p04_inputs()
    entities = src["entity_registry"]["entities"]
    ent_by_id = {e["canonical_id"]: e for e in entities}
    facts = src["canonical_facts"]
    cog = src["cognition_knowledge"]
    chains = src["sample_experiment_chains"]
    ev_rows, meta = build_evidence_v2(c, src)
    elements = meta["elements"]
    rel_v2 = build_relations_v2(src["canonical_relations"], ev_rows, ent_by_id)
    owners_no_ev = meta["owners_no_evidence"]

    p033 = src["p033_final_knowledge"]
    doc_src = p033["document"]
    inputs_sha = []
    for name, p in [("entity_registry", OUT / "entity_registry.json"),
                    ("entity_mapping", OUT / "entity_mapping.csv"),
                    ("sample_identity_review", OUT / "sample_identity_review.csv"),
                    ("canonical_facts", OUT / "canonical_facts.jsonl"),
                    ("fact_evidence_mapping", OUT / "fact_evidence_mapping.csv"),
                    ("fact_conflicts", OUT / "fact_conflicts.csv"),
                    ("cognition_knowledge", OUT / "cognition_knowledge.jsonl"),
                    ("cognition_classification_changes", OUT / "cognition_classification_changes.csv"),
                    ("canonical_relations", OUT / "canonical_relations.jsonl"),
                    ("raw_relations", OUT / "raw_relations.jsonl"),
                    ("relation_evidence_mapping", OUT / "relation_evidence_mapping.csv"),
                    ("relation_candidates", OUT / "relation_candidates.csv"),
                    ("sample_experiment_chains", OUT / "sample_experiment_chains.csv"),
                    ("p03_relations_registry", OUT / "p03_relations_registry.json"),
                    ("p033_final_knowledge", FINAL_P033 / "final_knowledge.json")] + [
                    (f"ir_{d.lower()}", IR_DIR / fn) for d, fn in DOC_PAIR]:
        rows = None
        if not p.exists():
            inputs_sha.append({"name": name, "path": rel_p(p), "sha256": None, "rows": None,
                               "read_only": True, "absent": True})
            continue
        if p.suffix == ".jsonl":
            rows = len(load_jsonl(p))
        elif p.name.endswith(".csv"):
            rows = len(csv_rows(p))
        inputs_sha.append({"name": name, "path": rel_p(p), "sha256": sha256(p),
                           "rows": rows, "read_only": not str(p).startswith(str(OUT))})

    counts = {
        "entities": len(entities),
        "canonical_samples": src["entity_registry"]["counts"]["canonical_samples"],
        "canonical_non_identity_label_slots": src["entity_registry"]["counts"]["canonical_non_identity_label_slots"],
        "entity_mapping_rows": len(src["entity_mapping"]),
        "sample_identity_review_rows": len(src["sample_identity_review"]),
        "facts": len(facts),
        "facts_with_sample_identity": sum(1 for f in facts if f["sample_id"]),
        "facts_without_sample_identity": sum(1 for f in facts if not f["sample_id"]),
        "fact_evidence_mapping_rows": len(src["fact_evidence_mapping"]),
        "fact_conflict_groups": len(src["fact_conflicts"]),
        "cognition_rows": len(cog),
        "cognition_classification_changes": len(src["cognition_classification_changes"]),
        "cognition_pending": sum(1 for x in cog if x["category_status"] == "UNRESOLVED_FOR_EXPERT"),
        "relations": len(rel_v2),
        "relations_by_status": dict(collections.Counter(r["status"] for r in rel_v2)),
        "relations_pending_expert": sum(1 for r in rel_v2 if r["pending_expert"]),
        "relations_without_anchor": sum(1 for r in rel_v2 if not r["anchor_count"]),
        "raw_relation_rows": len(src["raw_relations"]),
        "relation_evidence_mapping_rows": len(src["relation_evidence_mapping"]),
        "relation_candidate_rows": len(src["relation_candidates"]),
        "chains": len(chains),
        "full_chain_samples": [x["chain_id"] for x in chains if int(x["missing_edges"]) == 0],
        "evidence_rows": len(ev_rows),
        "evidence_verbatim": sum(1 for x in ev_rows if x["verbatim"]),
        "evidence_locator_only": sum(1 for x in ev_rows if not x["verbatim"] and x["locator"]),
        "evidence_element_only": sum(1 for x in ev_rows if not x["verbatim"] and not x["locator"]),
        "elements_cited": len(elements),
        "element_text_chars": sum(v["text_chars"] for v in elements.values()),
        "owners_without_evidence": {k: len(v) for k, v in owners_no_ev.items()},
        "llm_calls": 0,
    }

    bundle = {
        "entities": entities, "entity_mapping": src["entity_mapping"],
        "sample_identity_review": src["sample_identity_review"],
        "facts": facts, "cognition": cog, "relations": rel_v2,
        "fact_conflicts": src["fact_conflicts"], "chains": chains,
        "evidence": ev_rows, "elements": elements,
        "id_sets": {"ENTITY": set(ent_by_id), "FACT": {f["fact_id"] for f in facts},
                    "COGNITION": {x["cognition_id"] for x in cog},
                    "RELATION": {r["relation_id"] for r in rel_v2}},
    }

    meta_out = {
        "elements": elements,
        "inputs_untouched": src["entity_registry"]["inputs_untouched"],
        "full_chain_samples": counts["full_chain_samples"],
        "cognition_pending": counts["cognition_pending"],
        "facts_without_sample_identity": counts["facts_without_sample_identity"],
        "relations_without_anchor": counts["relations_without_anchor"],
        "sample_slots": counts["canonical_samples"],
        "non_identity_slots": counts["canonical_non_identity_label_slots"],
    }

    archive = {
        "archive_id": f"{DOC}-final-knowledge-v2",
        "document": {
            "document_id": doc_src["document_id"], "title": doc_src["title"],
            "source_line": doc_src["source_line"], "template_id": doc_src["template_id"],
            "schema_version": doc_src["schema_version"],
            "metadata_reused_from": str((FINAL_P033 / "final_knowledge.json").relative_to(PILOT)
                                        if str(FINAL_P033).startswith(str(PILOT))
                                        else FINAL_P033 / "final_knowledge.json"),
            "metadata_note": "文献元数据只读复用 P03.3 出口，本阶段未改写",
        },
        "generation": {
            "built_by": f"P5-S02.7 FAST-P03.4 NORM-P04（{DOC} 单篇轻量规范化）",
            "method": "只读回盘 P01–P03 产物后逐条投影，不重新抽取、不调用 LLM、不改上游工件",
            "generated_at": now(), "llm_calls": 0, "offline": True,
            "upstream_stages": ["P01 实体规范化", "P02A 事实归并", "P02B 七类认知复核", "P03 关系与链条"],
        },
        "profile": src["entity_registry"].get("profile"),
        "unit": src["entity_registry"].get("unit"),
        "counts": counts,
        "rules": P04_RULES,
        "inputs": inputs_sha,
        "document_metadata": p033.get("document_metadata") or {},
        "entities": entities,
        "entity_mapping": src["entity_mapping"],
        "sample_identity_review": src["sample_identity_review"],
        "facts": facts,
        "fact_conflicts": src["fact_conflicts"],
        "cognition": cog,
        "cognition_classification_changes": src["cognition_classification_changes"],
        "relations": rel_v2,
        "chains": chains,
        "elements": elements,
        "evidence_ref": "final_evidence_v2.jsonl",
        "raw_relations_ref": "raw_relations.jsonl",
        "gaps": {
            "owners_without_evidence": owners_no_ev,
            "facts_without_sample_identity": counts["facts_without_sample_identity"],
            "relations_without_anchor": counts["relations_without_anchor"],
            "cognition_pending_semantic_class": counts["cognition_pending"],
            "chain_full_link_samples": counts["full_chain_samples"],
            "endpoint_resolution": src["p03_registry"]["counts"]["endpoint_resolution"],
            "unresolved_relation_reasons": src["p03_registry"]["counts"]["unresolved_reasons"],
            "chain_edge_status": src["p03_registry"]["counts"]["chain"]["edge_status_counts"],
        },
        "expert_review": {
            "sample_identity_review_rows": len(src["sample_identity_review"]),
            "relation_candidate_rows": len(src["relation_candidates"]),
            "fact_conflict_rows": len(src["fact_conflicts"]),
            "entities_marked": [e["canonical_id"] for e in entities if e["expert_review_needed"]],
            "cognition_marked": [x["cognition_id"] for x in cog
                                 if x["category_status"] == "UNRESOLVED_FOR_EXPERT"],
        },
    }
    dump(OUT / "final_knowledge_v2.json", archive)
    dump_jsonl(OUT / "final_relations_v2.jsonl", rel_v2)
    dump_jsonl(OUT / "final_evidence_v2.jsonl", ev_rows)

    # 出口面：读回盘上文件，不吃内存对象
    disk = p04_disk_counts()
    reg_c = {"p01": src["entity_registry"]["counts"], "p02a": src["p02a_registry"]["counts"],
             "p02b": src["p02b_registry"]["counts"], "p03": src["p03_registry"]["counts"]}
    ruler = [
        {"metric": "规范化实体", "registry": reg_c["p01"]["canonical_entities"],
         "product": len(entities), "archive": disk["entities"], "chip": "ENTITY"},
        {"metric": "实体映射行", "registry": reg_c["p01"]["mapping_rows"],
         "product": len(src["entity_mapping"]), "archive": disk["entity_mapping_rows"], "chip": "MAP"},
        {"metric": "样品身份裁定行", "registry": reg_c["p01"]["review_rows"],
         "product": len(src["sample_identity_review"]), "archive": disk["sample_identity_review_rows"],
         "chip": "REVIEW"},
        {"metric": "规范化事实", "registry": reg_c["p02a"]["canonical_facts"],
         "product": len(facts), "archive": disk["facts"], "chip": "FACT"},
        {"metric": "事实证据映射行", "registry": reg_c["p02a"]["mapping_rows"],
         "product": len(src["fact_evidence_mapping"]), "archive": None, "chip": "FACTMAP"},
        {"metric": "数值冲突组", "registry": reg_c["p02a"]["conflict_groups"],
         "product": len(src["fact_conflicts"]), "archive": disk["fact_conflict_groups"], "chip": "CONFLICT"},
        {"metric": "七类认知行", "registry": reg_c["p02b"]["cognition_rows_out"],
         "product": len(cog), "archive": disk["cognition_rows"], "chip": "COGNITION"},
        {"metric": "认知分类变更登记", "registry": len(src["p02b_registry"]["changes"]),
         "product": len(src["cognition_classification_changes"]),
         "archive": disk["cognition_change_rows"], "chip": "CHANGED"},
        {"metric": "规范化关系", "registry": reg_c["p03"]["canonical_relations"],
         "product": len(src["canonical_relations"]), "archive": disk["relations"], "chip": "RELATION"},
        {"metric": "原始关系行", "registry": reg_c["p03"]["raw_relations"]["total"],
         "product": len(src["raw_relations"]), "archive": disk["raw_relation_rows"], "chip": "RAWREL"},
        {"metric": "关系证据映射行", "registry": reg_c["p03"]["mapping_rows"],
         "product": len(src["relation_evidence_mapping"]), "archive": None, "chip": "RELMAP"},
        {"metric": "关系候选行", "registry": reg_c["p03"]["raw_relations"]["B:candidate"],
         "product": len(src["relation_candidates"]), "archive": None, "chip": "CANDIDATE"},
        {"metric": "样品链条行", "registry": reg_c["p03"]["chain"]["samples"],
         "product": len(chains), "archive": disk["chains"], "chip": "CHAIN"},
        {"metric": "引用原文元素", "registry": p033["counts"]["elements_cited"],
         "product": len(elements), "archive": disk["elements"], "chip": "ELEMENT"},
    ]

    sha_records = []
    for tag, key in (("P01", "entity_registry"), ("P03", "p03_registry")):
        for x in src[key].get("inputs") or []:
            sha_records.append({"name": x["name"], "path": x["path"], "sha256": x["sha256"], "from": tag})

    red = {
        "FINAL_ROWS_NOT_CONSERVED": [],
        "RAW_TRACE_MISSING": gate_raw_trace_missing(bundle),
        "SAMPLE_MIXED_IN_ONE_FACT": gate_sample_mixed_in_one_fact(facts),
        "STRICT_RECORD_WITHOUT_EVIDENCE": gate_strict_record_without_evidence(bundle),
        "EVIDENCE_OWNER_DANGLING": gate_evidence_owner_dangling(ev_rows, bundle["id_sets"]),
        "EVIDENCE_UID_NOT_UNIQUE": gate_evidence_uid_unique(ev_rows),
        "ELEMENT_TEXT_MISSING": gate_element_text_missing(ev_rows, elements)["violations"],
        "RELATION_ENDPOINT_CROSS_SAMPLE_IN_FINAL": gate_relation_cross_sample_in_final(rel_v2),
        "STATUS_OUT_OF_DOMAIN_FINAL": gate_status_domain_final(bundle),
        "HTML_CLAIM_NOT_RECOMPUTED": [],
        "RAW_UNTOUCHED": gate_raw_untouched(sha_records)["violations"],
    }
    detail = {
        "FINAL_ROWS_NOT_CONSERVED": {"ruler": ruler},
        "ELEMENT_TEXT_MISSING": {"element_not_in_ir":
                                 gate_element_text_missing(ev_rows, elements)["element_not_in_ir"]},
        "RAW_UNTOUCHED": gate_raw_untouched(sha_records),
        "EVIDENCE_FACE": {"rows": len(ev_rows), "verbatim": counts["evidence_verbatim"],
                          "locator_only": counts["evidence_locator_only"],
                          "element_only": counts["evidence_element_only"],
                          "anchor_origin_breakdown":
                              dict(collections.Counter(x["anchor_origin"] for x in ev_rows))},
        "GAP_REGISTER": archive["gaps"],
    }
    gates = sorted(k for k, v in red.items() if v)

    html_text = build_final_html_v2(src, archive, ev_rows, meta_out, gates, detail, [], seconds=0.0)
    units = html_units(html_text)
    # 面板读数的对照面一律来自盘上回读，不用生成 HTML 时的同一个内存计数（否则闸门恒绿）
    disk_counts_html = {
        "ENTITY": disk["entities"], "FACT": disk["facts"], "COGNITION": disk["cognition_rows"],
        "RELATION": disk["relations"], "CHAIN": disk["chains"],
        "REVIEW": disk["sample_identity_review_rows"], "CANDIDATE": disk["relation_candidate_rows"],
        "CONFLICT": disk["fact_conflict_groups"], "ELEMENT": disk["elements"],
        "MAP": disk["entity_mapping_rows"], "FACTMAP": disk["fact_evidence_mapping_rows"],
        "RELMAP": disk["relation_evidence_mapping_rows"], "RAWREL": disk["raw_relation_rows"],
        "CHANGED": disk["cognition_change_rows"], "EVID": disk["evidence_rows"],
        "RULE": disk["rules"], "FROZEN": disk["frozen_inputs"], "INPUT": disk["inputs_rows"],
    }
    red["HTML_CLAIM_NOT_RECOMPUTED"] = gate_html_claim_not_recomputed(units, disk_counts_html)
    for x in ruler:
        x["html"] = units.get(x["chip"], {}).get("declared")
    red["FINAL_ROWS_NOT_CONSERVED"] = gate_final_rows_not_conserved(ruler)
    gates = sorted(k for k, v in red.items() if v)

    selftest = run_p04_selftest(bundle, ruler, units, disk_counts_html, sha_records,
                                html_text, red)
    # 第二遍：把闸门与自测台渲进面板，并按最终文件字节复算第 9 道闸门
    html_text = build_final_html_v2(src, archive, ev_rows, meta_out, gates, detail, selftest,
                                    seconds=time.monotonic() - t_start)
    units = html_units(html_text)
    red["HTML_CLAIM_NOT_RECOMPUTED"] = gate_html_claim_not_recomputed(
        units, {k: v for k, v in disk_counts_html.items() if k in units})
    gates = sorted(k for k, v in red.items() if v)
    st_red = [x["gate"] for x in selftest if x["verdict"].startswith("FAIL")]
    nt_ex = [x["gate"] for x in selftest if x["verdict"].startswith("NOT_EXERCISABLE")]
    production = [g for g in red]
    undeclared = sorted({x["gate"] for x in selftest} - set(production))
    no_mutant = sorted(set(production) - {x["gate"] for x in selftest})
    if st_red or nt_ex or undeclared or no_mutant:
        gates = sorted(set(gates) | {"SELFTEST_GATE_COVERAGE"})
        detail["SELFTEST_GATE_COVERAGE"] = {"selftest_red": st_red, "not_exercisable": nt_ex,
                                           "production_only": no_mutant, "selftest_only": undeclared,
                                           "declared_production_gates": production}
    archive["gates"] = gates
    archive["gates_checked"] = sorted(red)
    archive["counts"]["gate_rows_checked"] = len(red)
    archive["gate_detail"] = detail
    archive["gate_selftest"] = selftest
    archive["counts"]["gate_rows_red"] = len(gates)
    archive["counts"]["gate_selftest_summary"] = {
        "rows": len(selftest), "PASS_旧形状落红": sum(1 for x in selftest if x["verdict"].startswith("PASS")),
        "FAIL_闸门恒绿": len(st_red), "NOT_EXERCISABLE": len(nt_ex)}
    archive["html_panels"] = units
    dump(OUT / "final_knowledge_v2.json", archive)

    return {"counts": counts, "gates": gates, "detail": detail, "selftest": selftest,
            "registry": archive, "ruler": ruler, "src": src, "meta": meta_out,
            "evidence_rows": ev_rows}


HTML_CARD_FACE = {
    "ENTITY": "entities", "FACT": "facts", "COGNITION": "cognition_rows",
    "RELATION": "relations", "CHAIN": "chains", "REVIEW": "sample_identity_review_rows",
    "CANDIDATE": "relation_candidate_rows", "CONFLICT": "fact_conflict_groups",
    "ELEMENT": "elements",
}


def write_final_report_v2(res: dict, c: Inputs, seconds: float) -> int:
    """P04 报告：数字一律按落盘工件回读重算，再与出口 counts / 上游注册表逐条对账。

    返回对账不一致项数（须为 0）；不为 0 说明汇总口径与逐行数据漂移。
    """
    k = json.loads((OUT / "final_knowledge_v2.json").read_text(encoding="utf-8"))
    rels = load_jsonl(OUT / "final_relations_v2.jsonl")
    ev = load_jsonl(OUT / "final_evidence_v2.jsonl")
    raw = load_jsonl(OUT / "raw_relations.jsonl")
    disk = p04_disk_counts()
    hp = OUT / HTML_NAME
    html_text = hp.read_text(encoding="utf-8") if hp.exists() else ""
    units = html_units(html_text)
    n_sections = len(re.findall(r'<section id="', html_text))

    kc = k["counts"]
    ent, facts, cog, chn = k["entities"], k["facts"], k["cognition"], k["chains"]
    elements = k["elements"]
    src = res["src"]
    rg = {"p01": src["entity_registry"]["counts"], "p02a": src["p02a_registry"]["counts"],
          "p02b": src["p02b_registry"]["counts"], "p03": src["p03_registry"]["counts"]}
    p033_cited = src["p033_final_knowledge"]["counts"]["elements_cited"]

    verbatim_ev = sum(1 for x in ev if x["verbatim"])
    locator_ev = sum(1 for x in ev if not x["verbatim"] and x["locator"])
    elemonly_ev = sum(1 for x in ev if not x["verbatim"] and not x["locator"])
    pending_cog = sum(1 for x in cog if x["category_status"] == "UNRESOLVED_FOR_EXPERT")
    pending_rel = sum(1 for x in rels if x["pending_expert"])
    no_anchor_rel = sum(1 for x in rels if not x["anchor_count"])
    with_sample = sum(1 for x in facts if x["sample_id"])

    checks = []

    def ck(name, recomputed, arc=None, upstream=None):
        faces = {"报告重算": recomputed}
        for tag, val in (("出口 counts", arc), ("上游注册表", upstream)):
            if val is not None:
                faces[tag] = val
        checks.append({"metric": name, "faces": faces,
                       "agree": len(set(faces.values())) == 1})

    ck("规范化实体", len(ent), kc["entities"], rg["p01"]["canonical_entities"])
    ck("实体映射行", len(k["entity_mapping"]), kc["entity_mapping_rows"], rg["p01"]["mapping_rows"])
    ck("样品身份待裁定行", len(k["sample_identity_review"]), kc["sample_identity_review_rows"],
       rg["p01"]["review_rows"])
    ck("规范化事实", len(facts), kc["facts"], rg["p02a"]["canonical_facts"])
    ck("带样品身份的事实", with_sample, kc["facts_with_sample_identity"],
       rg["p02a"]["facts_with_sample_identity"])
    ck("事实证据映射行", disk["fact_evidence_mapping_rows"], kc["fact_evidence_mapping_rows"],
       rg["p02a"]["mapping_rows"])
    ck("数值冲突组", len(k["fact_conflicts"]), kc["fact_conflict_groups"],
       rg["p02a"]["conflict_groups"])
    ck("七类认知行", len(cog), kc["cognition_rows"], rg["p02b"]["cognition_rows_out"])
    ck("认知分类变更登记", len(k["cognition_classification_changes"]),
       kc["cognition_classification_changes"], rg["p02b"]["change_rows"])
    ck("待语义裁定的认知行", pending_cog, kc["cognition_pending"], rg["p02b"]["unresolved_for_expert"])
    ck("规范化关系", len(rels), kc["relations"], rg["p03"]["canonical_relations"])
    ck("原始关系行", len(raw), kc["raw_relation_rows"], rg["p03"]["raw_relations"]["total"])
    ck("关系证据映射行", disk["relation_evidence_mapping_rows"], kc["relation_evidence_mapping_rows"],
       rg["p03"]["mapping_rows"])
    ck("关系候选行", disk["relation_candidate_rows"], kc["relation_candidate_rows"],
       rg["p03"]["raw_relations"]["B:candidate"])
    ck("待专家确认关系", pending_rel, kc["relations_pending_expert"])
    ck("无原文锚点的关系", no_anchor_rel, kc["relations_without_anchor"],
       rg["p03"]["relations_without_anchor"] if "relations_without_anchor" in rg["p03"] else None)
    ck("样品链条行", len(chn), kc["chains"], rg["p03"]["chain"]["samples"])
    ck("满链样品（缺环 0）", sum(1 for x in chn if int(x["missing_edges"]) == 0),
       len(kc["full_chain_samples"]))
    ck("证据行（去重后）", len(ev), kc["evidence_rows"])
    ck("逐字引文证据行", verbatim_ev, kc["evidence_verbatim"])
    ck("仅定位证据行", locator_ev, kc["evidence_locator_only"])
    ck("仅 element_id 证据行", elemonly_ev, kc["evidence_element_only"])
    ck("引用原文元素", len(elements), kc["elements_cited"], p033_cited)
    ck("原文字符总量", sum(v["text_chars"] for v in elements.values()), kc["element_text_chars"])
    ck("闸门落红项", len(k["gates"]), kc["gate_rows_red"])
    ck("闸门评估项", len(k["gates_checked"]), len(k["gate_selftest"]))
    for kind, dkey in sorted(HTML_CARD_FACE.items()):
        x = units.get(kind)
        ck(f"HTML「{kind}」卡片数", (x or {}).get("rendered"), disk[dkey])

    layer_c = collections.Counter(e["canonical_layer"] for e in ent)
    ent_rows = sum(len(set(e.get("member_record_ids") or [])) for e in ent)
    ent_alias = sum(len(e.get("alias_names") or []) for e in ent)
    ent_merged = sum(1 for e in ent if len(e.get("member_record_ids") or []) > 1)
    ent_review = sum(1 for e in ent if e.get("expert_review_needed"))
    src_rows = sum(len(f.get("sources") or []) for f in facts)
    src_records = sum(len(set(f.get("record_ids") or [])) for f in facts)
    multi_src = sum(1 for x in facts if int(x.get("source_count") or 0) > 1)
    ms_c = collections.Counter(x["merge_status"] for x in facts)
    fk_c = collections.Counter(x["fact_kind"] for x in facts)
    vs_c = collections.Counter(x["value_status"] for x in facts)
    mixed = [x for x in facts if len(set(s.get("sample_id") for s in (x.get("sources") or [])
                                         if s.get("sample_id"))) > 1
             or len(x.get("distinct_sample_ids") or []) > 1]
    cat_c = collections.Counter(x["category_final"] for x in cog)
    sts_c = collections.Counter(x["category_status"] for x in cog)
    changed_pairs = collections.Counter(
        f'{x["category_before"] or "—"} → {x["category_after"] or "—"}'
        for x in k["cognition_classification_changes"])
    rel_c = collections.Counter(x["status"] for x in rels)
    face_c = collections.Counter("".join(sorted(t[0] for t in x["source_faces"])) for x in rels)
    rel_raw_ids = {i for x in rels for i in (x.get("raw_relation_ids") or [])}
    anchor_sum = sum(x["anchor_count"] for x in rels)
    edge_c = {eid: collections.Counter(x[f"{eid}_status"] for x in chn) for eid, _z, _r in EDGES}
    origin_c = collections.Counter(x["anchor_origin"] for x in ev)
    uid_dup = len(ev) - len({x["evidence_uid"] for x in ev})
    owners_with_ev = collections.defaultdict(set)
    for x in ev:
        owners_with_ev[x["owner_layer"]].add(x["owner_id"])
    owners_no_ev = {kk: sum(1 for i in ids if i not in owners_with_ev[kk]) for kk, ids in (
        ("ENTITY", [e["canonical_id"] for e in ent]), ("FACT", [f["fact_id"] for f in facts]),
        ("COGNITION", [x["cognition_id"] for x in cog]),
        ("RELATION", [r["relation_id"] for r in rels]))}
    el_found = sum(1 for v in elements.values() if v["element_found"])
    el_doc = collections.Counter(v["document_id"] or "（未标文档）" for v in elements.values())
    review_cls = collections.Counter(x["issue_class"] for x in k["sample_identity_review"])
    cand_disp = collections.Counter(x["disposition"] for x in src["relation_candidates"])
    premise_c = collections.Counter(x["premise_strength"] for x in k["fact_conflicts"])
    sha_records = []
    for tag, key in (("P01", "entity_registry"), ("P03", "p03_registry")):
        for x in src[key].get("inputs") or []:
            sha_records.append({"name": x["name"], "path": x["path"], "sha256": x["sha256"],
                                "from": tag})
    untouched = gate_raw_untouched(sha_records)
    ck("零证据归属记录", sum(owners_no_ev.values()), sum(kc["owners_without_evidence"].values()))
    ck("出口引用的原始关系数", len(rel_raw_ids), len({x["raw_id"] for x in raw}))
    n_disagree = sum(1 for x in checks if not x["agree"])

    L = [f"# {DOC} 单篇文献轻量规范化 — 最终知识档案 v2 报告", ""]
    L.append(f"耗时 {seconds:.1f} 秒。离线运行，LLM 调用 **0** 次；未重新抽取全文，"
             "未重跑历史评价台架；P01–P03 产物与上游原始抽取结果、P4/S01/历史 Run 全部只读。"
             f"写入范围仅 `{OUT_REL}`；未 commit、未 push。")
    L.append("")
    L.append("## 1. 做了什么")
    L.append("")
    L.append(f"- 只读回盘 P01（实体规范化）、P02A（事实归并）、P02B（七类认知复核）、"
             f"P03（关系与样品链条）的落盘产物，逐条投影成单一出口档案 "
             f"`final_knowledge_v2.json`（实体 {len(ent)} / 事实 {len(facts)} / "
             f"认知 {len(cog)} / 关系 {len(rels)} / 链条 {len(chn)}）。")
    L.append(f"- 建四层证据并集 `final_evidence_v2.jsonl`（{len(ev)} 行，按 "
             f"(归属层, 归属 ID, element_id, 锚点来源) 去重），"
             f"并把 {len(elements)} 个原文元素全文集中到档案的 `elements` 岛，"
             "卡片只引用 element_id，不重复存正文。")
    L.append(f"- 关系出口 `final_relations_v2.jsonl`（{len(rels)} 行）：状态沿用 P03 判定，"
             "每行带原始关系 ID、原始端点写法、来源面、样品身份、证据 UID。")
    L.append(f"- 生成科研人员逐条可查的审查页 `{HTML_NAME}`："
             f"{n_sections} 个面板、{sum(x['rendered'] for x in units.values())} 张卡片，"
             "每条记录可查原始记录 ID、规范化 ID、原文证据、element_id、页码/定位、"
             "关系状态与规范化处理说明。")
    L.append(f"- 跑 {len(k['gates_checked'])} 道出口闸门 + 自测台（每道闸门配一次旧形状变异，"
             "证明闸门有判别力）。")
    L.append("")
    L.append("## 2. 数字对账（报告重算 vs 出口 counts vs 上游注册表）")
    L.append("")
    L.append("| 指标 | 数值面 | 一致 |")
    L.append("|---|---|---|")
    for x in checks:
        faces = " = ".join(f"{mdc(t)}={v}" for t, v in x["faces"].items())
        L.append(f"| {mdc(x['metric'])} | {mdc(faces)} | {'✓' if x['agree'] else '✗ 不一致'} |")
    L.append("")
    L.append(f"- 对账不一致 **{n_disagree}** 项。")
    L.append("")
    L.append("## 3. 输入守恒：上游文件未被改动")
    L.append("")
    L.append(f"- P04 登记输入 {len(k['inputs'])} 件（逐件 SHA256 见档案 `inputs`），其中 "
             f"{sum(1 for x in k['inputs'] if x['read_only'])} 件位于本目录之外，标记为只读。")
    L.append(f"- 逐件回算 SHA256 与上游注册表登记值比对：核对 {untouched['checked']} 件，"
             f"漂移 {len(untouched['violations'])} 件，路径不可核 {len(untouched['unverifiable_path_kind'])} 件"
             + ("。" if not untouched["unverifiable_path_kind"]
                else f"：{mdc(untouched['unverifiable_path_kind'])}"))
    L.append(f"- P01 注册表登记的输入未改动数：{res['meta']['inputs_untouched']}。")
    L.append("")
    L.append("## 4. 逐条保留与原始痕迹")
    L.append("")
    L.append(f"- 实体：{len(ent)} 条规范化实体覆盖原始记录 {ent_rows} 条（去重后），"
             f"其中 {ent_merged} 条由多条原始记录归并而来，别名面 {ent_alias} 个。")
    L.append(f"- 事实：{len(facts)} 条规范化事实来自 {src_rows} 个来源行 / {src_records} 个原始 record_id；"
             f"多来源归并 {multi_src} 条。")
    L.append(f"- 认知：{len(cog)} 条全部带上游 item_id；关系：{len(rels)} 条全部带 raw_relation_ids，"
             f"累计覆盖原始关系 {len(rel_raw_ids)} 个 raw_id（盘上原始关系行 {len(raw)} 条，"
             f"未被出口引用的 {len({x['raw_id'] for x in raw}) - len(rel_raw_ids)} 条）。")
    trace_missing = gate_raw_trace_missing({"entities": ent, "facts": facts,
                                            "relations": rels, "cognition": cog})
    L.append(f"- 原始痕迹缺失（出口工件重跑 RAW_TRACE_MISSING 的明细行数）：{len(trace_missing)}"
             + (f"：{mdc(json.dumps(trace_missing[:3], ensure_ascii=False))}" if trace_missing else "")
             + "。")
    L.append(f"- 一条事实只归属一个规范化样品：违反条数 **{len(mixed)}**。")
    L.append("")
    L.append("## 5. 证据面")
    L.append("")
    L.append("| 锚点来源 | 行数 |")
    L.append("|---|---|")
    for kk, vv in origin_c.most_common():
        L.append(f"| {mdc(kk)} | {vv} |")
    L.append("")
    L.append(f"- 逐字引文 {verbatim_ev} 行 / 仅定位 {locator_ev} 行 / 仅 element_id {elemonly_ev} 行；"
             f"evidence_uid 重复 {uid_dup} 个（去重键生效）。")
    L.append(f"- 无任何证据行的归属记录：" + "，".join(f"{kk} {vv}" for kk, vv in owners_no_ev.items())
             + "（逐条登记在档案 `gaps.owners_without_evidence`，不补造证据）。")
    L.append(f"- 原文元素：{len(elements)} 个，命中 IR {el_found} 个，未命中 "
             f"{len(elements) - el_found} 个；按文档分布 "
             + "、".join(f"{mdc(t)} {n}" for t, n in el_doc.most_common()) + "。")
    L.append("")
    L.append("## 6. 科学知识整理效果")
    L.append("")
    L.append("### 6.1 实体")
    L.append("")
    L.append("| 规范化层 | 条数 |")
    L.append("|---|---|")
    for kk, vv in layer_c.most_common():
        L.append(f"| {mdc(kk)} | {vv} |")
    L.append("")
    L.append(f"- 规范化样品身份 {kc['canonical_samples']} 个，"
             f"非单一样品身份标签槽位 {kc['canonical_non_identity_label_slots']} 个；"
             f"标记需专家复核的实体 {ent_review} 条。")
    L.append("")
    L.append("### 6.2 事实")
    L.append("")
    L.append("| 归并状态 | 条数 |")
    L.append("|---|---|")
    for kk, vv in ms_c.most_common():
        L.append(f"| {mdc(kk)} | {vv} |")
    L.append("")
    L.append("| 事实类型 | 条数 |")
    L.append("|---|---|")
    for kk, vv in fk_c.most_common():
        L.append(f"| {mdc(kk)} | {vv} |")
    L.append("")
    L.append("| 数值状态 | 条数 |")
    L.append("|---|---|")
    for kk, vv in vs_c.most_common():
        L.append(f"| {mdc(kk)} | {vv} |")
    L.append("")
    L.append(f"- 无样品身份归属的事实 {kc['facts_without_sample_identity']} 条，"
             "在审查页 s3 单列为「待确认样品」组，不并入他样。")
    L.append("")
    L.append("### 6.3 七类认知分类")
    L.append("")
    L.append("| 终判类别 | 条数 |")
    L.append("|---|---|")
    for kk in sorted(cat_c, key=lambda t: (-cat_c[t], t)):
        L.append(f"| {mdc(kk)} | {cat_c[kk]} |")
    L.append("")
    L.append("| 判定状态 | 条数 |")
    L.append("|---|---|")
    for kk, vv in sts_c.most_common():
        L.append(f"| {mdc(kk)} | {vv} |")
    L.append("")
    L.append("| 变更（before → after） | 条数 |")
    L.append("|---|---|")
    for kk, vv in changed_pairs.most_common():
        L.append(f"| {mdc(kk)} | {vv} |")
    L.append("")
    L.append(f"- 认知分类变更登记 {len(k['cognition_classification_changes'])} 条，"
             f"待专家语义裁定 {pending_cog} 条（原判定与逐字标记均保留在卡片内）。")
    L.append("")
    L.append("### 6.4 关系")
    L.append("")
    L.append("| 状态 | 条数 |")
    L.append("|---|---|")
    for kk in ("EXPLICIT", "CONTEXTUAL", "WEAK", "CANDIDATE", "UNRESOLVED"):
        L.append(f"| {mdc(kk)} | {rel_c.get(kk, 0)} |")
    L.append("")
    L.append("| 来源面组合 | 条数 |")
    L.append("|---|---|")
    for kk, vv in face_c.most_common():
        L.append(f"| {mdc(kk)} | {vv} |")
    L.append("")
    L.append(f"- 严格层来源关系 {sum(1 for x in rels if x['has_strict_source'])} 条，"
             f"带逐字锚点 {sum(1 for x in rels if x['verbatim_anchor'])} 条，"
             f"锚点行合计 {anchor_sum}；待专家确认 {pending_rel} 条；"
             f"无锚点 {no_anchor_rel} 条（原因在 s5 卡片逐条给出）。")
    L.append("- 因果读法：只有作者直接陈述因果的关系写为因果，其余标注为共现/相关，"
             "不把相关当因果（档案 `relations[].causal_reading`）。")
    L.append("")
    L.append("### 6.5 样品—制备—表征—反应条件—性能—观点链条")
    L.append("")
    L.append("| 环节 | EXPLICIT | CONTEXTUAL | CANDIDATE | 缺环 |")
    L.append("|---|---|---|---|---|")
    for eid, zh, _r in EDGES:
        cc = edge_c[eid]
        L.append(f"| {eid} {mdc(zh)} | {cc.get('EXPLICIT', 0)} | {cc.get('CONTEXTUAL', 0)} | "
                 f"{cc.get('CANDIDATE', 0)} | {cc.get('MISSING', 0)} |")
    L.append("")
    L.append(f"- 链条覆盖 {len(chn)} 个规范化样品，满链样品 "
             f"{sum(1 for x in chn if int(x['missing_edges']) == 0)} 个："
             f"{'、'.join(kc['full_chain_samples']) or '（无）'}；"
             f"显式环合计 {sum(int(x['explicit_edges']) for x in chn)}，"
             f"缺环合计 {sum(int(x['missing_edges']) for x in chn)}。")
    L.append(f"- 断链归因逐样品写在 s6 卡片（`E*_gap` 列），缺证据即记缺环，不用常识补造。")
    L.append("")
    L.append("## 7. 待科研人员确认（未猜测、未合并）")
    L.append("")
    L.append(f"- 样品身份裁定 {len(k['sample_identity_review'])} 行："
             + "；".join(f"{mdc(t)} {n}" for t, n in review_cls.most_common()))
    L.append(f"- 关系候选 {disk['relation_candidate_rows']} 行："
             + "；".join(f"{mdc(t)} {n}" for t, n in cand_disp.most_common()))
    L.append(f"- 数值冲突组 {len(k['fact_conflicts'])} 组（前提强度："
             + "；".join(f"{mdc(t)} {n}" for t, n in premise_c.most_common())
             + "）——同值不同前提不判冲突，按 PI 要求保留原始数值与单位并记录标准化表达。")
    L.append(f"- 需专家复核实体 {ent_review} 条 / 待裁定认知 {pending_cog} 条 / "
             f"待确认关系 {pending_rel} 条 / 无样品身份事实 {kc['facts_without_sample_identity']} 条。")
    L.append("")
    L.append("## 8. 未解决问题与限制")
    L.append("")
    for gap, val in k["gaps"].items():
        L.append(f"- **{mdc(gap)}**：{mdc(json.dumps(val, ensure_ascii=False))[:300]}")
    L.append("- 上游继承：P03 端点解析未把候选/未决层端点全部落到规范化 ID"
             "（见 `gaps.endpoint_resolution`），P04 不代为指派样品或端点。")
    L.append("- 本阶段未做全文重新抽取，因此原文覆盖缺口与 P03.2 判定一致，"
             "定向补抽仍待 PI 授权（不在本次范围）。")
    L.append("")
    L.append("## 9. 出口闸门与旧形状落红对照")
    L.append("")
    L.append(f"- 落红闸门 **{len(k['gates'])}** 道"
             + ("（无）。" if not k["gates"] else f"：{'、'.join(mdc(x) for x in k['gates'])}。"))
    if k["gates"]:
        L.append(f"- 落红明细：{mdc(json.dumps(k['gate_detail'], ensure_ascii=False))[:600]}")
    L.append("")
    L.append("| 闸门 | 干净形状 | 旧形状 | 变异对照 |")
    L.append("|---|---|---|---|")
    for x in res["selftest"]:
        L.append(f"| {mdc(x['gate'])} | {'落红' if x['clean_shape_fires'] else '绿'} | "
                 f"{'落红' if x.get('old_shape_fires') else '未落红'} | {mdc(x['mutation'])[:110]} |")
    L.append("")
    L.append(f"- 自测台汇总：{mdc(json.dumps(kc['gate_selftest_summary'], ensure_ascii=False))}")
    L.append("")
    L.append("## 10. 审查页面板读数（按 HTML 文件字节复算）")
    L.append("")
    L.append("| 面板 | 声明 | 实际卡片 | 磁盘复算 |")
    L.append("|---|---|---|---|")
    for kind, x in sorted(units.items()):
        L.append(f"| s{x['section']} · {mdc(kind)} | {x['declared']} | {x['rendered']} | "
                 + (str(disk[HTML_CARD_FACE[kind]]) if kind in HTML_CARD_FACE else "—") + " |")
    L.append("")
    L.append(f"- 规则集：{'；'.join(f'`{t}` {mdc(v)}' for t, v in k['rules'].items())}")
    L.append("")
    L.append("## 11. 输出文件（行数/字节按落盘文件重算）")
    L.append("")
    for fn, n in (("final_knowledge_v2.json", None),
                  ("final_relations_v2.jsonl", len(rels)),
                  ("final_evidence_v2.jsonl", len(ev)),
                  (HTML_NAME, None)):
        p = OUT / fn
        if p.exists():
            L.append(f"- `{OUT_REL}{fn}` — "
                     + ("出口档案" if n is None else f"{n} 行")
                     + f"，{p.stat().st_size:,} 字节")
    L.append("")
    L.append("## 12. 原始数据是否保持不变")
    L.append("")
    L.append("- 是。P04 只写本目录内的 5 个出口工件；"
             "上游 P01–P03 产物、P03.1/P03.2 历史 Run、P03.3 出口、document_ir、P4/S01 未改动"
             f"（回算 SHA256 漂移 {len(untouched['violations'])} 件）。")
    L.append("- 未修改 Schema / Profile / Runtime Registry / 原始抽取结果；"
             "未删除测试、未降低断言、未放宽判据；未 commit、未 push。")
    L.append("")
    (OUT / "FINAL_NORMALIZATION_REPORT.md").write_text("\r\n".join(L) + "\r\n", encoding="utf-8")
    return n_disagree


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", default="p01")
    args = ap.parse_args()
    t0 = time.monotonic()
    OUT.mkdir(parents=True, exist_ok=True)
    c = Inputs()
    if args.stage == "p01":
        res = run_p01(c)
        secs = time.monotonic() - t0
        write_p01_report(res, c, secs)
        print(json.dumps({"stage": "p01", "seconds": round(secs, 1),
                          "counts": res["counts"], "gates": res["gates"],
                          "gate_selftest": res["registry"]["gate_selftest"]},
                         ensure_ascii=False, indent=1))
        return 1 if res["gates"] else 0
    if args.stage == "p02":
        p01 = run_p01(c)
        a = run_p02a(c, p01)
        b = run_p02b(c, p01, a)
        secs = time.monotonic() - t0
        write_p02_report(a, b, c, secs)
        for tag, res in (("p02a", a), ("p02b", b)):
            print(json.dumps({"stage": tag, "seconds": round(secs, 1),
                              "counts": res["counts"], "gates": res["gates"],
                              "gate_detail": res["detail"]},
                             ensure_ascii=False, indent=1))
            print(f"--- {tag.upper()} 闸门旧形状落红对照 ---")
            for x in res["selftest"]:
                print(f"{x['gate']:34s} {x['verdict']}")
        return 1 if (a["gates"] or b["gates"]) else 0
    if args.stage == "p03":
        p01 = run_p01(c)
        a = run_p02a(c, p01)
        b = run_p02b(c, p01, a)
        res = run_p03(c, p01, a, b)
        secs = time.monotonic() - t0
        n_disagree = write_p03_report(res, c, secs)
        print(json.dumps({"stage": "p03", "seconds": round(secs, 1),
                          "counts": res["counts"], "gates": res["gates"],
                          "gate_detail": res["detail"],
                          "report": f"{OUT_REL}P03_REPORT.md",
                          "report_vs_registry_disagree": n_disagree},
                         ensure_ascii=False, indent=1))
        print("--- P03 闸门旧形状落红对照 ---")
        for x in res["selftest"]:
            print(f"{x['gate']:34s} {x['verdict']}")
        return 1 if (res["gates"] or n_disagree) else 0
    if args.stage == "p04":
        p01 = run_p01(c)
        a = run_p02a(c, p01)
        b = run_p02b(c, p01, a)
        run_p03(c, p01, a, b)
        res = run_p04(c)
        secs = time.monotonic() - t0
        n_disagree = write_final_report_v2(res, c, secs)
        print(json.dumps({"stage": "p04", "seconds": round(secs, 1),
                          "counts": res["registry"]["counts"], "gates": res["registry"]["gates"],
                          "gate_detail": res["registry"]["gate_detail"],
                          "html_panels": res["registry"]["html_panels"],
                          "report": rel_p(OUT / "FINAL_NORMALIZATION_REPORT.md"),
                          "report_vs_counts_disagree": n_disagree},
                         ensure_ascii=False, indent=1))
        print("--- P04 闸门旧形状落红对照 ---")
        for x in res["selftest"]:
            print(f"{x['gate']:40s} {x['verdict']}")
        return 1 if (res["registry"]["gates"] or n_disagree) else 0
    raise SystemExit(f"stage {args.stage} 尚未实现")


if __name__ == "__main__":
    raise SystemExit(main())
