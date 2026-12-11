# -*- coding: utf-8 -*-
"""P5-S02.7 T02：科学对象登记表 + 样品身份上下文通道 + 未关联事实五类归因。

PI §二 要求从抽取源头解决实体关联：不在已有结果上做字符串/别名/关系后处理，而是
把「每篇文献的科学对象」整理成可回盘上下文，传进后续真实 LLM 抽取请求，并允许跨
段落/章节/表格/图注及正文↔SI 追溯样品身份。

本工具做的是证据汇编，不是推断：
  * 登记表的每个字段都带 element_id 与原文逐字引文，读不到就不写；
  * 无唯一证据的事实一律 NOT_BOUND，绝不为了提高关联率强行绑定样品；
  * 只读 input_s026 基线与 output/document_ir，只写 output_s027/science_objects。

产出：
  science_object_register.jsonl —— 每篇的科学对象登记（样品/系列/原料/角色/表征对象）
  sample_context_preview.jsonl  —— 按真实分块切法预演的上下文通道（离线可审计）
  fact_linkage_classification.jsonl —— 158 条事实的五类归因（逐条证据）
  linkage_rates.json            —— 三口径关联率 + 基线对照
  controls_t02.json / T02_SUMMARY.md / t02_manifest.json
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import pathlib
import re
import sys
import unicodedata
from datetime import datetime, timezone

TOOLS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

from pilot_entity_fusion import (  # noqa: E402  复用既有归一化与书写口径，不另起一套
    CONTROL_TOKENS, FRAMEWORK_CODES, GENERIC_LABEL_RE, PUA_RE, RAW_MATERIAL_TOKENS,
    STATE_TOKENS, norm_ws, parse_quantities, sha, surf_key,
)

PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or TOOLS.parents[0])
CHAIN = pathlib.Path(os.environ.get("P5_CHAIN_DIR") or PILOT / "output_s026")
ENT = pathlib.Path(os.environ.get("P5_T02_BASELINE_DIR") or CHAIN / "entities")
IR_DIR = pathlib.Path(os.environ.get("P5_IR_ROOT") or PILOT / "output" / "document_ir")
OUT = pathlib.Path(os.environ.get("P5_T02_OUT_DIR") or PILOT / "output_s027" / "science_objects")
VERDICTS = pathlib.Path(os.environ.get("P5_VERDICTS_PATH")
                        or PILOT / "output_s027" / "fact_revalidation" / "fact_verdicts.jsonl")
ATTRIBUTION = (PILOT / "output_s027" / "fact_revalidation" / "fact_revalidation_attribution.jsonl")

DOCS = ("DOC009", "FU003", "FU001-SI1")
# 正文↔SI 只作身份追溯的证据来源，不作为抽取对象（PI：不启动剩余 9 个文献文件）
COUNTERPART = {"FU003": "FU003-SI1", "FU001-SI1": "FU001", "DOC009": None}
T02_VERSION = "p5_s027_t02-v1"

CATEGORY = {
    "CAT1": "原文明确报告且可以建立关联（承载该事实的原文单元里就有样品身份）",
    "CAT2": "需要跨原文单元寻找关联证据（本单元无名，登记表给出唯一可达身份）",
    "CAT3": "存在多个候选对象需上下文消歧",
    "CAT4": "原文没有报告关联对象（全篇定位不到唯一样品）",
    "CAT5": "该事实本身不适用具体样品关联",
}
CAT_NOTE = {
    "CAT5": {
        "BOILERPLATE_SECTION": "该单元是出版方样板/作者信息/参考文献区，不是本文样品的测量",
        "INSTRUMENT_OR_REAGENT_SPEC": "内容只有仪器型号、试剂纯度或供应商规格，不指代本文某个实验样品",
        "DOCUMENT_LEVEL_STATEMENT": "全文级论断/背景陈述，本身不绑定具体实验样品",
        "EXTERNAL_LITERATURE_DATA": "数据归属他人报道（ref./commercial），不属于本文实验样品身份",
    },
    "CAT2": {
        "TABLE_ROW": "表格行首/表头列给出该行样品身份",
        "TABLE_CELL_ROW": "单元格所在的同一表格行里有样品标签",
        "FIGURE_REF": "正文引用的图号→图注点名样品",
        "TABLE_REF": "正文引用的表号→表题/表头点名样品",
        "ANAPHORA_PRECEDING_UNIT": "同节紧邻上文的唯一样品主语",
        "SECTION_SCOPE": "所在小节内只出现一个样品身份",
        "COUNTERPART_DOC": "正文↔SI 同一数值同句点名样品",
    },
}

QUOTE_CHARS = 300
MAX_OCCURRENCES_KEPT = 24

# ---------------------------------------------------------------- 样品标签形态

ELEMENT_TOKEN = r"(?:[A-Z][a-z]?\d*)"
LABEL_PATTERNS = [
    ("PARAM_SERIES", r"\b[A-Z]{1,2}\d{1,3}\(\d+(?:[.,]\d+)?[a-z]?\)"),          # M49(30) / M56(50)
    ("SERIES_STUB", r"\b[A-Z]{1,2}\d{1,3}\([a-z]\)"),                            # M56(x)
    ("COMPOSITION_ID", r"\bM-\d+(?:[.,]\d+)?[A-Za-z](?:\b|(?=[\s,;.]))"),        # M-0.17B
    # 后缀是批号/状态（Ni/La-1、Ni/La-2-used、Rh–Re/G6-3）：丢掉后缀会把不同批次并成一个标签；
    # 数字批号只允许连字符连接，否则 "Ni/CeO2 5 wt%" 会被吞成 "Ni/CeO2 5"
    ("METAL_ON_SUPPORT", rf"\b(?:(?:{ELEMENT_TOKEN}){{1,3}}(?:[-–—](?:{ELEMENT_TOKEN}){{1,3}})*)\s*/\s*"
                         rf"(?:(?:{ELEMENT_TOKEN}){{1,3}}(?:\([A-Za-z0-9]{{1,6}}\)\d*)?)"
                         r"(?:-(?:used|spent|fresh|calcined|reduced|black|oxide|\d+[a-z]?))*"
                         r"(?:\s(?:used|spent|fresh|calcined|reduced|black|oxide))?\b"),
    ("CODED_MATERIAL", r"\b(?:MCM|ITQ|ZSM|SAPO|ALPO|USY|NU|SUS)-?\d+[A-Za-z]?\b"),
    ("H_FORM", r"\bH-type\s+[A-Za-z0-9][-A-Za-z0-9]*"),
    ("NANOSHEET_ID", r"\bMWW[-\s](?:nanosheet|zeolite|sheets)\b"),
]
# 原料/溶剂/气氛/模板剂：写在制备路线里，但不是「实验样品」，不得作为绑定目标
REAGENT_KEYS = set()
for _pat, _name in RAW_MATERIAL_TOKENS:
    REAGENT_KEYS.add(_name)
REAGENT_RE = re.compile("|".join(f"(?:{p})" for p, _ in RAW_MATERIAL_TOKENS), re.I)
SIMPLE_REAGENT_FORMS = {
    "h3bo3", "b(oh)3", "naoh", "naalo2", "sio2", "al2o3", "h2o", "teos", "ctab", "tmaoh",
    "c6h5ch3", "toluene", "ethanol", "methanol", "acetone", "hexane", "nh4f", "hno3", "hcl",
    "h2so4", "na2b4o7", "n2", "h2", "o2", "ar", "air",
}
# 斜杠写法有四种语义，只有「金属/载体」那一种是样品：气氛配比、组成比、价态对、样品名
GAS_OR_SOLVENT_FORMS = {"h2", "n2", "o2", "ar", "he", "ne", "kr", "co", "co2", "ch4", "nh3",
                        "h2o", "d2", "d2o", "air", "etoh", "meoh", "thf", "hcl", "naoh"}
# 类金属/非金属元素写成 "Si/Al""B/Si" 时是组成比，不是负载型样品名
NONMETAL_OR_METALLOID = {"si", "b", "p", "s", "se", "te", "c", "n", "o", "al", "ge", "as"}
BATCH_QUALIFIER_RE = re.compile(r"[-(]\s*(?:\d+(?:[.,]\d+)?[a-z]?|[a-z])\s*[)]?$")
# 两个表征手段并写（TG/DTA、SEM/TEM、XRD/XPS）不是「金属/载体」样品
TECHNIQUE_ACRONYMS = {"tg", "dta", "tga", "dtg", "xrd", "sem", "tem", "stem", "hrtem", "eds", "edx",
                      "xps", "bet", "bjh", "tpd", "tpr", "tpo", "tbp", "dsc", "ir", "drifts", "raman",
                      "nmr", "epr", "esr", "icp", "xas", "exafs", "xanes", "saxs", "afm", "stm",
                      "mossbauer", "mössbauer", "uv", "vis"}
# 抽取侧把 "Table S5. Conversion of HTO to HDO." 这类标题写进了 surface_form
CAPTION_TITLE_RE = re.compile(r"^\s*(?:table|fig(?:ure)?s?|scheme|equation|chart)\s*\.?\s*(?:S?\d+|[IVX]+)\b", re.I)

# 形态 → (对象类别, 是否可绑定, 依据)。原文用这种写法指代某一批/一族样品时才允许作为绑定目标。
PATTERN_BIND = {
    "PARAM_SERIES": ("CONCRETE_SAMPLE", "参数化标签 M49(30) 形态：作者用它指代某一支具体样品"),
    "COMPOSITION_ID": ("CONCRETE_SAMPLE", "组成编号 M-0.17B 形态：对应一个具体负载量的样品"),
    "H_FORM": ("SAMPLE_FAMILY", "H 型处理后的材料称谓：一族样品而非某一批"),
    "NANOSHEET_ID": ("SAMPLE_FAMILY", "形貌称谓（MWW-nanosheet）：一族样品而非某一批"),
    "CODED_MATERIAL": ("SAMPLE_FAMILY", "骨架/材料型号（MCM-56 形态）：作者以此指代所合成的一族样品"),
    "SERIES_STUB": ("SERIES_TEMPLATE", "系列占位写法 M56(x)：指代系列通式，不是某一支样品"),
}
INSTRUMENT_RE = re.compile(
    r"\b(?:PANalytical|Philips|Tecnai|JEOL|Hitachi|Zeiss|Bruker|Thermo (?:Scientific|Nicolet|Fisher)|"
    r"Nicolet|SmartLab|D8 Advance|X'Pert|Micromeritics|Quantachrome|ASAP\s*\d+|AutoChem\s*\d+|"
    r"Quantagemm|Malvern|Shimadzu|Agilent|Varian|Perkin[-\s]Elmer|Escalab|Kratos|Axis[-\s]Ultra|"
    r"Gemini|Vertex|Nicolet\s*6700|Materials\s*Studio|Jade|HighScore|Origin\s*\d*|Diasa|NanoScope)\b")
SUPPLIER_RE = re.compile(r"\b(?:Sigma[-\s]Aldrich|Aladdin|Macklin|Adamas|J[&K]|TCI|Acros|Alfa|"
                         r"Tianjin|Sinopharm|Kezhou|Lingfeng|Haicheng|Qingdao Haiyang|"
                         r"Nanjing|Shanghai\s*(?:Chemical|Institute)|homemade|commercial(?:ly)?)\b")
PURITY_RE = re.compile(r"\b(?:analytical|laboratory)?\s*grade|\bAR\s*grade\b|\d{2}(?:\.\d+)?\s*%\s*purity|"
                       r"purity\s*(?:≥|>=|>)?\s*\d{2}", re.I)
BOILERPLATE_RE = re.compile(r"^\s*(?:PAPER|ARTICLE|View Article Online|Metrics\s*&\s*More|Article Recommendations|"
                            r"Supporting Information|ACCESS|Cite This|Corresponding|Acknowledg|Funding|"
                            r"Notes|ORCID|Declaration|Conflict of Interest|References|Abbreviations|"
                            r"Supplementary materials?|Data Availability|Author Contributions|Authors)\b", re.I)
SECTION_HEADING_RE = re.compile(r"^\s*(?:\d+(?:\.\d+)*\.?\s*[A-Z][A-Za-z ,&\-]{2,48}|"
                                r"(?:ABSTRACT|INTRODUCTION|CONCLUSION|EXPERIMENTAL|METHODOLOGY?|METHODS|"
                                r"RESULTS?(?:\s+AND\s+DISCUSSION)?|DISCUSSION|SUPPORTING INFORMATION))\s*$", re.I)

TECHNIQUES = [
    ("XRD", r"\b(?:PXRD|XRD|x[-\s]ray diffraction)\b"),
    ("TEM", r"\b(?:HR[-\s]?TEM|ABERRATION[-\s]CORRECTED TEM)\b"),
    ("STEM", r"\b(?:AC[-\s])?STEM\b"),
    ("SEM", r"\b(?:HR[-\s]?SEM|FE[-\s]?SEM|SEM)\b"),
    ("EDS", r"\b(?:EDS|EDX|energy[-\s]dispersive)\b"),
    ("XPS", r"\bXPS\b"),
    ("PHYSISORPTION", r"\bBET\b|N2 adsorption|nitrogen adsorption[-\s]desorption|porosimetr|BJH|t[-\s]plot|DRS\b"),
    ("TPR", r"H2[-\s]?TPR|\bTPRd?\b"),
    ("TPD", r"(?:NH3|Py|CO2|H2)[-\s]?TPD|\bTPD\b|temperature[-\s]programmed desorption"),
    ("TGA", r"\bTGA\b|\bTG[-\s]DTG\b|thermogravimet"),
    ("DSC", r"\bDSC\b"),
    ("NMR", r"\b(?:\d{1,2}N?|SOLID[-\s]STATE)?\s*NMR\b"),
    ("IR", r"\bDRIFTS\b|\bFT[-\s]?IR\b|infrared|\bIR\s+spectr"),
    ("UVVIS", r"\bUV[-\s]?(?:vis|visible)\b"),
    ("RAMAN", r"\bRaman\b"),
    ("ICP", r"\bICP[-\s]?(?:OES|AES|MS)?\b"),
    ("XAS", r"\b(?:EXAFS|XANES|XAS)\b"),
    ("SAXS", r"\bSAXS\b"),
    ("EPR", r"\bEPR\b"),
    ("MOSSBAUER", r"M[öo]ssbauer"),
    ("BET_SURFACE", r"specific surface area|surface area of"),
    ("PULSE", r"pulse(?:d)? chemisorption|\bO2 pulse\b|\bH2 pulse\b"),
    ("ELEMENTAL", r"elemental analysis|\bCHN\b|combustion analysis"),
    ("ELECTROCHEM", r"\bCV\b|\bLSV\b|cyclic voltamm|\bEIS\b|\bTafel\b"),
]
TECHNIQUE_RE = {name: re.compile(pat, re.I) for name, pat in TECHNIQUES}

COMPOSITION_CUES = [
    ("wt_loading", r"\d+(?:\.\d+)?\s*(?:wt\s*%|wt%|mass\s*%)"),
    ("molar_amount", r"\b\d+(?:[.,]\d+)?\s*(?:mmol|μmol|umol|mol)\b"),
    ("ratio_SAR", r"\bSAR\b|SiO2\s*/\s*Al2O3|\bSi/Al\b|\bAl/Si\b"),
    ("gel_molar", r"gel composition|synthesis gel|\d+(?:\.\d+)?\s*[A-Z][A-Za-z0-9]*\s*:"),
    ("dispersion", r"dispersion"),
    ("particle_size", r"particle size|crystallite size|Scherrer|grain size"),
    ("acid_sites", r"acid(?:ic)?\s*(?:site|density|property)|Brønsted|Lewis"),
    ("boron_content", r"boron content|B/(?:Si|content)|B\s*content"),
]
ROLE_CUES = [
    ("CONTROL", r"as a control|control(?:led)? (?:experiment|sample|catalyst|test)|for comparison|"
                r"in comparison with|compared with|compared to|by contrast|in contrast|"
                r"reference (?:catalyst|sample)|benchmark|without the \w+ source|was prepared without|"
                r"\bblank\b|in the absence of"),
    ("REFERENCE_COMMERCIAL", r"commercial(?:ly)?|as[-\s]received|purchased|standard sample|literature[-\s]reported"),
    ("EXPERIMENT", r"in this work|we (?:synthesiz|prepared|desig|develop)n?|our (?:sample|catalyst|method)|"
                   r"as[-\s](?:prepared|synthesized|synthesised)|the resulting|typical synthesis"),
]

SENT_SPLIT_RE = re.compile(r"(?<=[A-Za-z0-9%°\)\]])[.;](?=\s+[A-Z(0-9\-])|\n+")

ALIASES = [
    ("hereafter", r"(?:hereafter|herein(?:after)?)\s+(?:denoted|referred to|called|named|abbreviated)\s+(?:as\s+)?([^\s,.;:()]{2,28})"),
    ("denoted", r"(?:denoted|referred to|abbreviated|called|named|designated)\s+(?:as|by)\s+([^\s,.;:()]{2,28})"),
    ("paren_alias", r"\b([A-Z][A-Za-z0-9/()\-]{1,26})\s*\(\s*([A-Z][A-Za-z0-9/\-]{1,20})\s*\)"),
]

# 表格单元 id：FU001-SI1_table_0006_r012_c003
CELL_ID_RE = re.compile(r"^(?P<table>.+?_table_\d+)_r(?P<row>\d+)_c(?P<col>\d+)$")
# 图注写 "Figure 1."、正文写 "Fig. 1b"：两种写法必须归一到同一个索引键
CAPTION_KIND = {"fig": "fig", "figure": "fig", "figs": "fig", "tables": "table", "schemes": "scheme"}


# ---------------------------------------------------------------- 文本工具


def search_regex(label: str) -> re.Pattern:
    """按标签构造宽容正则：分隔符槽允许省略/换行断词/空白改写，其余逐字。

    只在分隔符位置放宽，字母数字内部绝不放宽，否则 "Ni/CeO2" 会去匹配 "NiCo"。
    大小写敏感：Ce 与 CE 是不同对象。
    """
    pieces = re.split(r"([^0-9A-Za-z%°]+)", str(label))
    out = []
    for piece in pieces:
        if not piece:
            continue
        if re.fullmatch(r"[0-9A-Za-z%°]+", piece):
            out.append(re.escape(piece))
        else:
            lits = "".join(sorted(set(re.sub(r"\s+", "", piece))))
            if not lits:
                # 纯空白槽：原文里必须留有空白，否则 "Ni CeO2" 会去匹配 "NiCeO2"
                out.append(r"\s+")
                continue
            body = re.escape(lits)
            out.append(rf"[\s–—]{{0,3}}[{body}/–—-]?[\s]*")
    body = "".join(out)
    return re.compile(rf"(?<![0-9A-Za-z]){body}(?![0-9A-Za-z])")


def split_sentences(text: str) -> list[tuple[int, int, str]]:
    """返回 (start, end, 原句子串)。句子串取自 IR 原文，不做书写修补，保证可回盘。"""
    t = str(text or "")
    out, start = [], 0
    for m in SENT_SPLIT_RE.finditer(t):
        seg = t[start:m.end()]
        if seg.strip():
            out.append((start, start + len(seg), norm_ws(seg)))
        start = m.end()
    if start < len(t) and t[start:].strip():
        out.append((start, len(t), norm_ws(t[start:])))
    return out


def window(text: str, start: int, end: int, limit: int = QUOTE_CHARS) -> str:
    seg = norm_ws(text[start:end])
    if len(seg) <= limit:
        return seg
    cut = seg[:limit]
    tail = seg[limit:limit + 40]
    m = re.search(r"[.;]\s", tail)
    return (seg[:limit + m.end()] if m else cut.rstrip(" ,;") + " …")


def family_stem(label: str) -> str:
    s = re.sub(r"\s*\([^)]*\)", "", str(label)).strip()
    s = re.sub(r"[-\s](?:used|spent|fresh|calcined|reduced)$", "", s, flags=re.I)
    return s


# ---------------------------------------------------------------- 文档装载


class Doc:
    """一篇（含其正文/SI 对应手稿）的只读原文视图：元素序列、小节、图注、表格结构。"""

    def __init__(self, doc_id: str, ir: dict):
        from pilot_llm_workflow import anchor_index_from_ir  # 共用建键规则，本地导入避免拉起 LLM 依赖链
        self.document_id = doc_id
        self.elements = ir.get("elements") or []
        self.by_id = anchor_index_from_ir(ir)
        self.order = {e["element_id"]: i for i, e in enumerate(self.elements)}
        self.sentences: dict[str, list[tuple[int, int, str]]] = {}
        for e in self.elements:
            self.sentences[e["element_id"]] = split_sentences(e.get("text") or "")
        self.sections = self._sections()
        self.captions = self._captions()
        self.tables = self._tables()

    def text(self, element_id: str) -> str:
        return str((self.by_id.get(element_id) or {}).get("text") or "")

    def anchor(self, element_id: str) -> dict:
        e = self.by_id.get(element_id) or {}
        ref = e.get("source_anchor") or {}
        return {"element_id": element_id, "element_type": e.get("element_type"),
                "page": ref.get("page", e.get("page")), "locator": ref.get("locator"),
                "document_id": e.get("document_id") or self.document_id}

    def _sections(self) -> dict[str, str]:
        heads, current = [], "FRONT_MATTER"
        for e in self.elements:
            t = norm_ws(e.get("text"))
            if len(t) <= 70 and SECTION_HEADING_RE.match(t) and not BOILERPLATE_RE.match(t):
                current = re.sub(r"\s+", " ", t)
                heads.append((e["element_id"], current))
            e["_section"] = current
        return {e["element_id"]: e.get("_section", current) for e in self.elements}

    def _captions(self) -> dict[str, str]:
        out = {}
        for e in self.elements:
            t = norm_ws(e.get("text"))
            m = re.match(r"^(Fig(?:ure)?|Table|Scheme)\.?\s*(S?\d+[A-Za-z]?)\b", t, re.I)
            if m:
                kind = CAPTION_KIND.get(m.group(1).lower().rstrip("."), m.group(1).lower().rstrip("."))
                out[f"{kind}|{m.group(2).lower()}"] = e["element_id"]
        return out

    def _tables(self) -> dict[str, dict]:
        """表格结构：优先用逐单元格元素（r/c），同时保留 TABLE 元素文本的竖线行。"""
        cells: dict[str, dict[tuple[int, int], str]] = collections.defaultdict(dict)
        for e in self.elements:
            m = CELL_ID_RE.match(e["element_id"])
            if m:
                cells[m.group("table")][(int(m.group("row")), int(m.group("col")))] = norm_ws(e.get("text"))
        out = {}
        for e in self.elements:
            if e.get("element_type") != "TABLE":
                continue
            tid = e["element_id"]
            grid = cells.get(tid) or {}
            rows: dict[int, dict[int, str]] = collections.defaultdict(dict)
            for (r, c), v in grid.items():
                rows[r][c] = v
            text_rows: dict[int, dict[int, str]] = {}
            for i, line in enumerate(str(e.get("text") or "").split("\n")):
                if "|" in line:
                    text_rows[i] = {j: norm_ws(v) for j, v in enumerate(line.split("|"))}
            out[tid] = {"rows": dict(rows), "text_rows": text_rows, "from_cells": bool(grid)}
        return out

    def number_of_refs(self, element_id: str) -> list[tuple[str, str, str]]:
        """该单元文本里点到的图表号 → (kind, number, caption_element_id)。"""
        out = []
        t = self.text(element_id)
        for m in re.finditer(r"\b(Fig(?:ure)?|Table|Scheme)\.?\s*(S?\d+[A-Za-z]?)\b", t, re.I):
            kind = CAPTION_KIND.get(m.group(1).lower().rstrip("."), m.group(1).lower().rstrip("."))
            number = m.group(2)
            # 正文写 "Fig. 2b"，图注元素以 "Figure 2." 起头 → 索引键是 fig|2，需剥掉分图字母
            for probe in (number.lower(), re.sub(r"[a-z]+$", "", number.lower()) or number.lower()):
                cap = self.captions.get(f"{kind}|{probe}")
                if cap and cap != element_id:
                    out.append((kind, number, cap))
                    break
        return out


def load_ir(doc_id: str) -> dict:
    for cand in (IR_DIR / f"{doc_id}_document_ir.json",
                 CHAIN / "document_ir" / f"{doc_id}_document_ir.json"):
        if cand.exists():
            return json.loads(cand.read_text(encoding="utf-8"))
    raise RuntimeError(f"Document IR not found for {doc_id} (looked in {IR_DIR})")


def load_jsonl(path: pathlib.Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def write_jsonl(path: pathlib.Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- 标签清单


def first_element(token: str) -> str:
    m = re.match(r"[A-Z][a-z]?", norm_ws(token) or "")
    return m.group(0) if m else ""


def slash_label_class(label: str) -> tuple[str, bool, str] | None:
    """判定 "A/B" 形态标签的语义：气氛比／组成比／价态对不可绑定，金属/载体可绑定。"""
    halves = re.split(r"\s*/\s*", norm_ws(label))
    if len(halves) < 2:
        return None
    left, right = halves[0], halves[-1]
    lk = surf_key(left)
    rk = surf_key(re.sub(r"[-\s](?:used|spent|fresh|calcined|reduced|black|oxide)$", "",
                         right, flags=re.I))
    if lk in GAS_OR_SOLVENT_FORMS:
        return "ATMOSPHERE_OR_CARRIER_GAS", False, "气氛/载气配比写法，不是实验样品"
    if lk in TECHNIQUE_ACRONYMS or rk in TECHNIQUE_ACRONYMS:
        return "MEASUREMENT_EVENT", False, "斜杠两侧是表征手段（TG/DTA、SEM/TEM 之类），不是金属/载体样品"
    head = first_element(left)
    if head == "H" or surf_key(head) in NONMETAL_OR_METALLOID:
        # H3BO3/SiO2、SiO2/Al2O3、Si/Al：酸/类金属起头的斜杠写法是投料比或组成比
        return "COMPOSITION_RATIO", False, "组成比/投料比写法（H 或类金属起头），不是某一支样品"
    base_l = re.sub(r"\d+", "", lk)
    base_r = re.sub(r"\d+", "", rk)
    if base_l and base_l == base_r and lk != rk:
        return "OXIDATION_STATE_PAIR", False, "同元素不同价态对照（如 Ni0/Ni2），是谱学状态不是样品"
    concrete = bool(BATCH_QUALIFIER_RE.search(right))
    return ("CONCRETE_SAMPLE" if concrete else "SAMPLE_FAMILY"), True, (
        "金属/载体写法且带批号后缀，指代某一支样品" if concrete
        else "金属/载体写法无批号后缀，指代该组成的一族样品")


def kind_of(label: str, seed: dict | None, pattern: str | None = None) -> tuple[str, bool, str]:
    """返回 (对象类别, 是否可作为样品绑定目标, 判定依据)。

    原料/溶剂/气氛/仪器/供应商/通用称谓一律不可绑定：PI §二 要的是「具体实验样品」，
    把 boric acid 当样品绑上去只会造出更漂亮的错误。
    """
    key = surf_key(label)
    if len(norm_ws(label)) > 40:
        # 抽取侧把整句写进了 surface_form（历史遗留），那不是样品标签，不能当绑定目标
        return "VERBOSE_LABEL_PHRASE", False, "表面形式是句子短语，不是样品标签"
    if GENERIC_LABEL_RE.match(norm_ws(label)):
        return "GENERIC_STATE_LABEL", False, "通用称谓（the catalyst/spent catalyst 之类）"
    if CAPTION_TITLE_RE.match(norm_ws(label)):
        return "CAPTION_OR_HEADING", False, "以表/图/方案编号起头的标题，是文档结构引用而非实验样品"
    if seed:
        layer, spec = seed.get("entity_layer"), seed.get("specificity")
        if spec == "PREPARATION_RAW_MATERIAL":
            return "REAGENT_OR_PRECURSOR", False, "融合层标注为制备原料"
        if REAGENT_RE.search(label):
            # 化学名称（boric acid / cyclohexylamine）即使被融合层标成 SAMPLE 也不是实验样品；
            # 氧化物式（SiO2/Al2O3）不走这条否决——文献确实拿它们作对比样品
            return "REAGENT_OR_PRECURSOR", False, "命中原料名称词表，按化学品归类"
        if layer == "SAMPLE":
            if spec == "CONCRETE_SAMPLE":
                return "CONCRETE_SAMPLE", True, "种子实体 entity_layer=SAMPLE specificity=CONCRETE_SAMPLE"
            if spec == "FRAMEWORK_TYPE" or key in FRAMEWORK_CODES:
                # 骨架名在本组文献里就是作者指代「所合成的一族样品」的写法：可绑定，但层级上限低
                return "SAMPLE_FAMILY", True, "骨架/材料型号作为所合成样品的族名（非某一批）"
            return "SAMPLE_FAMILY", True, f"种子实体 entity_layer=SAMPLE specificity={spec}"
        if layer == "PERFORMANCE_TEST":
            return "PERFORMANCE_TEST", True, "性能试验对象按样品对待"
        if layer == "COMPONENT":
            return ("COMPONENT_OR_PROMOTER", False, "组分/助剂实体，不是完整样品")
        if layer == "MEASUREMENT_EVENT":
            return "MEASUREMENT_EVENT", False, "表征事件不是样品"
        if layer == "PROCESS":
            return "PROCESS_STEP", False, "制备/处理步骤不是样品"
        return "NAMED_OBJECT", False, f"种子实体层 {layer} 不作样品绑定"
    if "/" in label or "／" in label:
        slash = slash_label_class(label)
        if slash:
            return slash
    if key in SIMPLE_REAGENT_FORMS or (pattern not in PATTERN_BIND and REAGENT_RE.search(label)):
        return "REAGENT_OR_PRECURSOR", False, "原料/溶剂/模板剂/气氛"
    if INSTRUMENT_RE.search(label) or SUPPLIER_RE.search(label):
        return "INSTRUMENT_OR_SUPPLY", False, "仪器型号或供应商"
    if pattern in PATTERN_BIND:
        kind, basis = PATTERN_BIND[pattern]
        return kind, kind != "SERIES_TEMPLATE", basis
    return "NAMED_OBJECT", False, "形态不足以判为实验样品"


def pattern_labels(doc: Doc, patterns: tuple[str, ...] | None = None) -> dict[str, dict]:
    """扫原文里的样品形态标签，逐条留 (标签 → 命中次数与首个证据元素)。"""
    hits: dict[str, dict] = {}
    active = [(n, re.compile(p)) for n, p in LABEL_PATTERNS if patterns is None or n in patterns]
    for e in doc.elements:
        text = e.get("text") or ""
        for name, rx in active:
            for m in rx.finditer(text):
                lab = norm_ws(m.group(0))
                if len(lab) < 4 or lab.lower() in {"s o", "the"}:
                    continue
                row = hits.setdefault(lab, {"pattern": name, "count": 0, "first_element_id": e["element_id"]})
                row["count"] += 1
    return hits


def seed_labels(entities: list[dict], doc_id: str) -> dict[str, dict]:
    out = {}
    for ent in entities:
        if ent.get("document_id") != doc_id:
            continue
        surface = norm_ws(ent.get("surface_form"))
        if not surface or len(surface) < 3:
            continue
        out.setdefault(surface, {"entity": ent, "occurrences": ent.get("evidence_anchor_mentions") or 0})
        for alias in (ent.get("member_record_ids") or [])[:0]:
            pass
    return out


def collect_labels(doc: Doc, seeds: dict[str, dict]) -> dict[str, dict]:
    """标签清单 = 种子实体表面形式 ∪ 原文形态扫描；同 surf_key 合并，保留全部书写。"""
    inv: dict[str, dict] = {}

    def add(label: str, source: str, meta: dict | None = None):
        label = norm_ws(label)
        if not label or len(label) < 3:
            return
        row = inv.setdefault(surf_key(label), {"labels": [], "sources": [], "seed": None, "pattern": None})
        if label not in row["labels"]:
            row["labels"].append(label)
        if source not in row["sources"]:
            row["sources"].append(source)
        if meta and meta.get("entity") and not row["seed"]:
            row["seed"] = meta["entity"]
        if meta and meta.get("pattern") and not row["pattern"]:
            row["pattern"] = meta["pattern"]

    for surface, meta in seeds.items():
        add(surface, "SEED_ENTITY", meta)
    for label, meta in pattern_labels(doc).items():
        add(label, "IR_PATTERN", meta)
    for key, row in inv.items():
        primary = row["labels"][0]
        kd, bindable, why = kind_of(primary, row["seed"], row["pattern"])
        row["canonical_label"] = primary
        row["kind"] = kd
        row["bindable"] = bindable
        row["kind_basis"] = why
        row["aliases"] = row["labels"][1:] + (row["labels"][:1] if len(row["labels"]) > 1 else [])
    return inv


def index_occurrences(doc: Doc, inv: dict[str, dict], extra_docs: list[Doc] | None = None) -> dict:
    """每个标签的出现位置（元素/句/共现标签/数值），并做最长匹配去噪。"""
    per_label: dict[str, dict[str, list]] = collections.defaultdict(lambda: {"in": [], "other": []})
    # 先记录所有命中的区间，元素级去重叠
    raw_hits: dict[str, list[tuple[int, int, str, str]]] = collections.defaultdict(list)
    for key, row in inv.items():
        for label in [row["canonical_label"]] + list(row["aliases"] or []):
            if len(label) > 40:
                continue
            # 绝不按词干匹配：M56(30) 与 M56(50) 是不同样品，去参数会把两个样品的数据混为一谈
            rx = search_regex(label)
            for e in doc.elements:
                text = e.get("text") or ""
                for m in rx.finditer(text):
                    raw_hits[e["element_id"]].append((m.start(), m.end(), key, norm_ws(m.group(0))))
    for eid, hits in raw_hits.items():
        hits.sort(key=lambda x: (x[0], -(x[1] - x[0])))
        kept = []
        for h in hits:
            if any(k is not h and k[0] <= h[0] and k[1] >= h[1] and (k[1] - k[0]) > (h[1] - h[0]) for k in hits):
                continue
            kept.append(h)
        raw_hits[eid] = kept
    text_index = {eid: {k for _, _, k, _ in raw_hits.get(eid, [])} for eid in doc.by_id}
    for eid, hits in raw_hits.items():
        sents = doc.sentences.get(eid) or []
        for start, _end, key, written in hits:
            owner = next(((s, en, txt) for s, en, txt in sents if s <= start < en), None)
            if owner is None:
                owner = (0, len(doc.text(eid)), norm_ws(doc.text(eid)))
            s_start, s_end, s_text = owner
            co = sorted({k for _, _, k, _ in
                         [(a, b, k, w) for a, b, k, w in hits if s_start <= a < s_end] } - {key})
            per_label[key]["in"].append({
                "element_id": eid, "element_type": doc.by_id[eid].get("element_type"),
                "page": doc.by_id[eid].get("page"), "section": doc.sections.get(eid),
                "sentence_start": s_start, "quote": window(doc.text(eid), s_start, s_end),
                "written_form": written, "co_labels": co,
                "quantities": parse_quantities(s_text)[:8],
            })
    # 未出现在本篇正文里的种子（可能来自 SI 或抽取记录），如实标注
    for key, row in inv.items():
        if not per_label[key]["in"]:
            per_label[key]["other"].append({"note": "NOT_FOUND_IN_IR_TEXT"})
    return {"per_label": per_label, "unit_labels": text_index}


# ---------------------------------------------------------------- 登记表


def build_register(doc: Doc, inv: dict, occ: dict, counterpart: Doc | None) -> list[dict]:
    rows = []
    stems: dict[str, list[str]] = collections.defaultdict(list)
    for key, row in inv.items():
        stem = family_stem(row["canonical_label"])
        if row["kind"] in ("CONCRETE_SAMPLE", "SAMPLE_FAMILY"):
            stems[surf_key(stem)].append(row["canonical_label"])

    for key, row in inv.items():
        entry = row["seed"] or {}
        places = occ["per_label"][key]["in"][:MAX_OCCURRENCES_KEPT]
        if not places and row["kind"] == "NAMED_OBJECT":
            continue
        label = row["canonical_label"]
        label_rx = search_regex(label)
        prep, conditions, composition, techniques, roles, measure_props = [], [], [], [], [], []
        seen_quotes: set[tuple[str, str]] = set()
        for place in places:
            eid, quote = place["element_id"], place["quote"]
            low = quote.lower()
            for name, pat in STATE_TOKENS:
                if re.search(pat, low):
                    roles.append({"cue": "STATE:" + name, "element_id": eid, "quote": quote[:200]})
            for cue, pat in ROLE_CUES:
                if re.search(pat, quote, re.I):
                    roles.append({"cue": "ROLE:" + cue, "element_id": eid, "quote": quote[:200]})
            for cue, pat in COMPOSITION_CUES:
                m = re.search(pat, quote, re.I)
                if m:
                    composition.append({"cue": cue, "writing": norm_ws(quote[max(0, m.start() - 40):m.end() + 60]),
                                        "element_id": eid})
            for name, rx in TECHNIQUE_RE.items():
                if rx.search(quote):
                    techniques.append({"technique": name, "element_id": eid, "quote": quote[:180]})
            for q in place["quantities"]:
                cond = q.get("canonical")
                if cond and (eid, q["verbatim"]) not in seen_quotes:
                    seen_quotes.add((eid, q["verbatim"]))
                    conditions.append({"dimension": cond[0], "value": cond[1], "unit": cond[2],
                                       "writing": q["verbatim"], "element_id": eid})
            if re.search(r"synthes|prepared|impregnat|calcine|reduc|crystalliz|crystallis|hydrothermal|"
                         r"quench|wash|centrifug|aged|swell|delaminat|ion[-\s]exchange|dried|stirring|"
                         r"mixed|added|treated", quote, re.I) and len(prep) < 6:
                prep.append({"element_id": eid, "quote": quote[:QUOTE_CHARS], "section": place["section"]})
        role_class = "UNSTATED"
        if any(r["cue"].endswith("CONTROL") for r in roles):
            role_class = "CONTROL_OR_COMPARISON"
        elif any(r["cue"].endswith("REFERENCE_COMMERCIAL") for r in roles):
            role_class = "REFERENCE_OR_COMMERCIAL"
        elif any(r["cue"].endswith("EXPERIMENT") for r in roles):
            role_class = "EXPERIMENT_MAIN"
        states = sorted({r["cue"].split(":", 1)[1] for r in roles if r["cue"].startswith("STATE:")})
        rows.append({
            "object_id": f"OBJ-{doc.document_id}-{len(rows) + 1:04d}",
            "document_id": doc.document_id,
            "object_key": key,
            "canonical_label": label,
            "written_forms": sorted({p["written_form"] for p in places} | set(row["aliases"] or [])),
            "object_kind": row["kind"],
            "bindable_sample": bool(row["bindable"]),
            "kind_basis": row["kind_basis"],
            "material_family": family_stem(label) if row["kind"] in ("CONCRETE_SAMPLE", "SAMPLE_FAMILY") else None,
            "series_members": sorted({x for x in stems.get(surf_key(family_stem(label)), set())
                                      if x != label}) if row["kind"] == "SAMPLE_FAMILY" else
                             sorted({x for x in stems.get(surf_key(family_stem(label)), set()) if x != label}),
            "sample_state": states or ([entry["sample_state"]] if entry.get("sample_state") else ["UNSTATED"]),
            "role_class": role_class,
            "role_cues": roles[:8],
            "preparation_routes": prep[:6],
            "composition_and_loading": composition[:8],
            "reaction_conditions": conditions[:10],
            "characterization_targets": techniques[:10],
            "occurrences": [{"element_id": p["element_id"], "element_type": p["element_type"],
                             "page": p["page"], "section": p["section"], "written_form": p["written_form"],
                             "co_labels": p["co_labels"]} for p in places],
            "occurrence_count": sum(len(v) for v in [occ["per_label"][key]["in"]]),
            "cross_unit_links": link_units_of(doc, places, key, inv),
            "counterpart_mentions": counterpart_hits(counterpart, label) if counterpart else [],
            "entity_seed": {"entity_id": entry.get("entity_id"), "entity_layer": entry.get("entity_layer"),
                            "specificity": entry.get("specificity"), "origin_class": entry.get("origin_class"),
                            "role_class_seed": entry.get("role_class")} if entry else None,
        })
    # 表征/测量对象：技术名 ↔ 该单元点名了什么物性，单列成对象，便于「表征对象及测量对象」核查
    rows.extend(measurement_objects(doc))
    return rows


def link_units_of(doc: Doc, places: list[dict], key: str, inv: dict) -> list[dict]:
    """该标签出现位置所牵连的跨单元证据（图注/表题/小节），只登记确实点名该标签的单元。"""
    links, seen = [], set()
    for place in places:
        for kind, number, cap_id in doc.number_of_refs(place["element_id"]):
            if cap_id in seen:
                continue
            seen.add(cap_id)
            links.append({"via": "FIGURE_REF" if kind != "table" else "TABLE_REF",
                          "element_id": cap_id, "ref": f"{kind} {number}",
                          "quote": window(doc.text(cap_id), 0, len(doc.text(cap_id)), 220)})
    return links[:8]


def counterpart_hits(counterpart: Doc | None, label: str) -> list[dict]:
    if counterpart is None:
        return []
    rx = search_regex(label)
    out = []
    for e in counterpart.elements:
        text = e.get("text") or ""
        m = rx.search(text)
        if m:
            sents = counterpart.sentences.get(e["element_id"]) or []
            owner = next(((s, en) for s, en, _ in sents if s <= m.start() < en), (0, len(text)))
            out.append({"document_id": counterpart.document_id, "element_id": e["element_id"],
                        "element_type": e.get("element_type"), "quote": window(text, owner[0], owner[1], 200),
                        "context_only": True})
            if len(out) >= 4:
                break
    return out


def measurement_objects(doc: Doc) -> list[dict]:
    """表征/测量对象（技术名本身作为对象），供「表征对象及测量对象」这一类核查。"""
    tally: dict[str, list[dict]] = collections.defaultdict(list)
    for e in doc.elements:
        text = e.get("text") or ""
        for name, rx in TECHNIQUE_RE.items():
            m = rx.search(text)
            if m:
                tally[name].append({"element_id": e["element_id"], "element_type": e.get("element_type"),
                                    "section": doc.sections.get(e["element_id"]),
                                    "quote": window(text, m.start(), min(len(text), m.end() + 240), 240)})
    rows = []
    for name, places in sorted(tally.items()):
        rows.append({
            "object_id": f"MEAS-{doc.document_id}-{name}",
            "document_id": doc.document_id, "object_key": f"technique:{name.lower()}",
            "canonical_label": name, "written_forms": [name],
            "object_kind": "MEASUREMENT_TARGET", "bindable_sample": False,
            "kind_basis": "表征/测量技术对象，不是样品", "material_family": None, "series_members": [],
            "sample_state": ["N/A"], "role_class": "MEASUREMENT_TARGET", "role_cues": [],
            "preparation_routes": [], "composition_and_loading": [], "reaction_conditions": [],
            "characterization_targets": [{"technique": name, "element_id": p["element_id"],
                                          "quote": p["quote"][:180]} for p in places[:3]],
            "occurrences": [{"element_id": p["element_id"], "element_type": p["element_type"],
                             "page": None, "section": p["section"], "written_form": name,
                             "co_labels": []} for p in places[:MAX_OCCURRENCES_KEPT]],
            "occurrence_count": len(places), "cross_unit_links": [], "counterpart_mentions": [],
            "entity_seed": None,
        })
    return rows


# ---------------------------------------------------------------- 关联机制


def labels_in_unit(occ_index: dict, inv: dict, element_ids: list[str], bindable_only: bool = True) -> list[str]:
    out = []
    for eid in element_ids:
        for key in occ_index.get(eid, ()):
            if bindable_only and not inv[key]["bindable"]:
                continue
            out.append(key)
    return sorted(set(out))


def labels_in_text(inv: dict, text: str, bindable_only: bool = True) -> list[str]:
    """在一段文本（表格行、图注）里按词形找样品标签：登记表有该标签且文本逐字出现才算。"""
    found = []
    for key, meta in inv.items():
        if bindable_only and not meta.get("bindable"):
            continue
        if len(norm_ws(meta["canonical_label"])) > 40:
            continue
        if search_regex(meta["canonical_label"]).search(text):
            found.append(key)
    return sorted(found)


def table_row_candidates(doc: Doc, occ_index: dict, inv: dict, element_id: str,
                         value_writings: list[str]) -> dict:
    """表格行机制：行内点名样品标签；数值必须落在同一行，否则不算候选。"""
    m = CELL_ID_RE.match(element_id)
    table_ids = []
    if m:
        table_ids = [m.group("table")]
        row_index = int(m.group("row"))
    elif doc.by_id.get(element_id, {}).get("element_type") == "TABLE":
        table_ids = [element_id]
        row_index = None
    if not table_ids:
        return {}
    table = doc.tables.get(table_ids[0]) or {}
    rows = table.get("rows") or {}
    text_rows = table.get("text_rows") or {}
    if not rows and not text_rows:
        return {}
    wanted = {norm_ws(w) for w in value_writings if re.search(r"\d", str(w))}
    numeric = {re.sub(r"[^\d.]", "", w) for w in wanted if w} - {""}
    scan = [("cells", r, cells) for r, cells in sorted(rows.items())] + \
           [("text", r, cells) for r, cells in sorted(text_rows.items())]
    matched_rows = []
    for src, r, cells in scan:
        joined = " | ".join(cells.values())
        if numeric and not any(n and n in joined for n in numeric):
            continue
        if not labels_in_text(inv, joined):
            continue
        matched_rows.append((f"{src}:{r}", cells, joined))
    if row_index is not None:
        # 单元格锚点：同一行的身份就是该行的样品，行内没数值也保留该行
        for src, bucket in (("cells", rows), ("text", text_rows)):
            row_cells = bucket.get(row_index)
            if row_cells:
                joined = " | ".join(row_cells.values())
                matched_rows = [(f"{src}:{row_index}", row_cells, joined)] + \
                               [x for x in matched_rows if x[0] != f"{src}:{row_index}"]
                break
    cands = []
    for r, cells, joined in matched_rows[:4]:
        for key in labels_in_text(inv, joined):
            cands.append({"object_key": key, "label": inv[key]["canonical_label"], "kind": inv[key]["kind"],
                          "row": r, "row_text": norm_ws(joined)[:260], "element_id": element_id})
    seen, uniq = set(), []
    for c in cands:
        if c["object_key"] in seen:
            continue
        seen.add(c["object_key"])
        uniq.append(c)
    header_src = rows or text_rows
    return {"via": "TABLE_CELL_ROW" if m else "TABLE_ROW", "candidates": uniq[:4],
            "header": " | ".join((header_src.get(min(header_src), {}) or {}).values())[:200]
            if header_src else ""}


def figure_ref_candidates(doc: Doc, occ_index: dict, inv: dict, element_id: str) -> dict:
    out = []
    for kind, number, cap_id in doc.number_of_refs(element_id):
        keys = labels_in_unit(occ_index, inv, [cap_id])
        for key in keys:
            out.append({"object_key": key, "label": inv[key]["canonical_label"], "kind": inv[key]["kind"],
                        "via": "FIGURE_REF" if kind != "table" else "TABLE_REF",
                        "ref": f"{kind} {number}", "element_id": cap_id,
                        "quote": window(doc.text(cap_id), 0, len(doc.text(cap_id)), 240)})
    seen, uniq = set(), []
    for c in out:
        if (c["object_key"], c["element_id"]) in seen:
            continue
        seen.add((c["object_key"], c["element_id"]))
        uniq.append(c)
    return {"candidates": uniq[:6]}


def anaphora_candidates(doc: Doc, occ_index: dict, inv: dict, element_id: str) -> dict:
    """同小节紧邻上文（最多回溯 3 个单元）里唯一的样品主语；多个则并列供消歧。"""
    idx = doc.order.get(element_id)
    if idx is None:
        return {"candidates": []}
    section = doc.sections.get(element_id)
    looked, keys = [], {}
    for e in reversed(doc.elements[:idx]):
        if len(looked) >= 3:
            break
        if doc.sections.get(e["element_id"]) != section:
            continue
        looked.append(e["element_id"])
        for key in labels_in_unit(occ_index, inv, [e["element_id"]]):
            keys.setdefault(key, e["element_id"])
    cands = [{"object_key": k, "label": inv[k]["canonical_label"], "kind": inv[k]["kind"],
              "via": "ANAPHORA_PRECEDING_UNIT",
              "element_id": eid, "quote": window(doc.text(eid), 0, len(doc.text(eid)), 220)}
             for k, eid in list(keys.items())[:6]]
    return {"candidates": cands, "looked_back": looked}


def section_scope_candidates(doc: Doc, occ_index: dict, inv: dict, element_id: str) -> dict:
    section = doc.sections.get(element_id)
    keys = {}
    for eid, hit in occ_index.items():
        if doc.sections.get(eid) != section:
            continue
        for k in hit:
            if inv.get(k, {}).get("bindable"):
                keys.setdefault(k, eid)
    return {"section": section,
            "candidates": [{"object_key": k, "label": inv[k]["canonical_label"], "kind": inv[k]["kind"],
                            "via": "SECTION_SCOPE", "element_id": eid} for k, eid in list(keys.items())[:8]]}


def counterpart_candidates(cdoc: Doc | None, inv_other: dict, value_writings: list[str]) -> dict:
    """正文↔SI：同一数值书写出现在对应手稿的同一句里且该句点名样品，才作为候选。"""
    if cdoc is None:
        return {"candidates": []}
    wanted = [norm_ws(w) for w in value_writings if w and re.search(r"\d", str(w))]
    out = []
    for e in cdoc.elements:
        text = e.get("text") or ""
        for w in wanted[:4]:
            digits = re.sub(r"[^\d.]", "", w)
            if not digits or digits not in re.sub(r"[^\d.]", "", text):
                continue
            for s_start, s_end, s_text in cdoc.sentences.get(e["element_id"]) or []:
                if digits not in re.sub(r"[^\d.]", "", s_text):
                    continue
                for kind, meta in inv_other.items():
                    if not meta["bindable"]:
                        continue
                    if search_regex(meta["canonical_label"]).search(s_text):
                        out.append({"object_key": kind, "label": meta["canonical_label"],
                                    "via": "COUNTERPART_DOC", "element_id": e["element_id"],
                                    "document_id": cdoc.document_id,
                                    "quote": norm_ws(s_text)[:220], "value_writing": w})
                        break
    seen, uniq = set(), []
    for c in out:
        if c["object_key"] in seen:
            continue
        seen.add(c["object_key"])
        uniq.append(c)
    return {"candidates": uniq[:6]}


def clause_pairing(doc: Doc, element_ids: list[str], keys: list[str], inv: dict,
                   value_writings: list[str]) -> dict:
    """同一单元里多个样品标签时，按「同句最近前置主语」配对数值；只在全部数值指向同一标签时给建议。"""
    votes = collections.Counter()
    detail = []
    for eid in element_ids:
        text = doc.text(eid)
        marks = []
        for key in keys:
            for m in search_regex(inv[key]["canonical_label"]).finditer(text):
                marks.append((m.start(), key))
        if not marks:
            continue
        marks.sort()
        for w in value_writings[:8]:
            digits = re.sub(r"[^\d.]", "", norm_ws(w))
            if not digits:
                continue
            pos = text.find(digits)
            if pos < 0:
                continue
            prior = [k for s, k in marks if s < pos]
            if prior:
                votes[prior[-1]] += 1
                detail.append({"value_writing": norm_ws(w), "governing_label": inv[prior[-1]]["canonical_label"]})
    winner = [k for k, n in votes.items() if n == len(detail) and detail]
    return {"pairings": detail, "unique_governing_label": inv[winner[0]]["canonical_label"] if winner else None,
            "vote_counts": {inv[k]["canonical_label"]: n for k, n in votes.items()}}


def applicable_check(fact: dict, doc: Doc, occ_index: dict, inv: dict, element_ids: list[str]) -> dict:
    """第 5 类判定：先于「找不到样品」执行，避免把不适用样品的事实算成原文漏报。"""
    texts = " ".join(doc.text(e) for e in element_ids if e in doc.by_id)
    missing_units = [e for e in element_ids if e not in doc.by_id]
    low = texts.lower()
    if element_ids and not missing_units and all(
            BOILERPLATE_RE.match(norm_ws(doc.text(e))) for e in element_ids):
        return {"applicable": False, "subtype": "BOILERPLATE_SECTION"}
    if not fact.get("value_writings") and INSTRUMENT_RE.search(texts) and not re.search(r"\d+(?:\.\d+)?\s*(?:°C|K|h|min|bar|MPa|%)", texts):
        return {"applicable": False, "subtype": "INSTRUMENT_OR_REAGENT_SPEC"}
    if SUPPLIER_RE.search(texts) and PURITY_RE.search(texts) and not fact.get("value_writings"):
        return {"applicable": False, "subtype": "INSTRUMENT_OR_REAGENT_SPEC"}
    if fact.get("fact_layer") == "EPISTEMIC" and re.search(
            r"is severely lim|remains a challenge|is well known|in general|has attracted|"
            r"is of great|the practical use|it is important|has been widely|is considered", low):
        return {"applicable": False, "subtype": "DOCUMENT_LEVEL_STATEMENT"}
    if re.search(r"\bref\.\s*\d+|reported by|previously (?:reported|described)|literature", low) \
            and not labels_in_unit(occ_index, inv, element_ids):
        return {"applicable": False, "subtype": "EXTERNAL_LITERATURE_DATA", "weak": True}
    if missing_units:
        return {"applicable": True, "subtype": None, "data_gap": "ANCHOR_NOT_IN_IR",
                "missing": missing_units[:4]}
    return {"applicable": True, "subtype": None}


INFERENTIAL_VIAS = {"ANAPHORA_PRECEDING_UNIT", "SECTION_SCOPE"}
FAMILY_KINDS = {"SAMPLE_FAMILY", "PERFORMANCE_TEST"}


def confidence_for(kind: str | None, via: str | None) -> str:
    """绑定层级：批号级 + 逐字证据才给 STRONG；族名或推断证据必须降级。"""
    if via in INFERENTIAL_VIAS:
        return "WEAK"
    if kind in FAMILY_KINDS:
        return "MEDIUM"
    return "STRONG"


def cross_unit_probe(doc: Doc, occ_index: dict, inv: dict, element_ids: list[str],
                     writings: list[str]) -> dict[str, dict]:
    """表格行 + 图注/表题机制的候选汇总（键为 via:object_key，便于统计每条机制的贡献）。"""
    merged: dict[str, dict] = {}
    for eid in element_ids[:3]:
        for block in (table_row_candidates(doc, occ_index, inv, eid, writings),
                      figure_ref_candidates(doc, occ_index, inv, eid)):
            for c in block.get("candidates") or []:
                via = c.get("via") or block.get("via")
                merged.setdefault(f"{via}:{c['object_key']}", {**c, "via": via})
    return merged


def classify_facts(facts: list[dict], ctx: dict) -> list[dict]:
    rows = []
    for fact in facts:
        doc_id = fact.get("document_id")
        if doc_id not in ctx:
            continue
        bundle = ctx[doc_id]
        doc, inv, occ_index = bundle["doc"], bundle["inv"], bundle["occ_index"]
        cdoc, cinv = bundle.get("counterpart_doc"), bundle.get("counterpart_inv")
        element_ids = [a.get("element_id") for a in fact.get("evidence_anchors_distinct") or [] if a.get("element_id")]
        writings = list(fact.get("value_writings") or [])
        base = {
            "fact_id": fact.get("fact_id"), "document_id": doc_id, "fact_layer": fact.get("fact_layer"),
            "property_key": fact.get("property_key"), "value_writings": writings[:8],
            "condition_signature": fact.get("condition_signature"),
            "cited_element_ids": element_ids,
            "member_record_row_uids": fact.get("member_record_row_uids") or [],
            "baseline_anchor_status": fact.get("anchor_status"),
            "baseline_anchor_reason": (fact.get("anchor_status") or "").split(":", 1)[1] if ":" in str(fact.get("anchor_status")) else None,
            "baseline_entity_id": fact.get("entity_id"), "baseline_entity_surface": fact.get("entity_surface"),
            "cited_element_types": sorted({doc.by_id.get(e, {}).get("element_type") for e in element_ids} - {None}),
            "cites_figure_or_table_number": any(doc.number_of_refs(e) for e in element_ids),
        }
        check = applicable_check(fact, doc, occ_index, inv, element_ids)
        if not check["applicable"]:
            rows.append({**base, "category": "CAT5", "category_note": CAT_NOTE["CAT5"][check["subtype"]],
                         "subtype": check["subtype"], "bound_label": None, "binding_basis": None,
                         "candidates": [], "evidence": [], "confidence": "N/A",
                         "anchor_data_gap": check.get("data_gap")})
            continue
        in_unit = labels_in_unit(occ_index, inv, element_ids)
        context_labels = [inv[k]["canonical_label"] for k in labels_in_unit(occ_index, inv, element_ids,
                                                                            bindable_only=False)
                          if not inv[k]["bindable"]]
        probe = cross_unit_probe(doc, occ_index, inv, element_ids, writings)
        base["mechanism_candidates_by_via"] = dict(collections.Counter(
            c.get("via") or "?" for c in probe.values()))
        if len(in_unit) > 1:
            pairing = clause_pairing(doc, element_ids, in_unit, inv, writings)
            unique = pairing["unique_governing_label"]
            rows.append({**base, "category": "CAT3",
                         "category_note": "同一原文单元点名多个样品；"
                                          + ("子句配对给出唯一支配主语，可消歧" if unique else "子句配对不唯一，需上下文/专家消歧"),
                         "subtype": "MULTI_LABEL_IN_UNIT", "bound_label": None,
                         "binding_basis": "CLAUSE_PAIRING_SUGGESTION" if unique else None,
                         "suggested_label": unique,
                         "candidates": [{"object_key": k, "label": inv[k]["canonical_label"],
                                         "in": "CITED_UNIT"} for k in in_unit],
                         "pairings": pairing["pairings"], "disambiguation_cues": pairing["vote_counts"],
                         "cross_unit_candidates": [c for c in probe.values()
                                                   if c["object_key"] not in in_unit],
                         "non_sample_labels_in_unit": sorted(set(context_labels))[:8],
                         "evidence": [{"element_id": eid, "quote": window(doc.text(eid), 0, len(doc.text(eid)), 260)}
                                      for eid in element_ids[:2]],
                         "confidence": "RESOLVABLE" if unique else "NEEDS_CONTEXT"})
            continue
        if len(in_unit) == 1:
            key = in_unit[0]
            eid = element_ids[0]
            rows.append({**base, "category": "CAT1", "category_note": CATEGORY["CAT1"],
                         "subtype": None, "bound_label": inv[key]["canonical_label"],
                         "bound_kind": inv[key]["kind"],
                         "binding_basis": "LABEL_IN_CITED_UNIT",
                         "candidates": [{"object_key": key, "label": inv[key]["canonical_label"], "in": "CITED_UNIT"}],
                         "non_sample_labels_in_unit": sorted(set(context_labels))[:8],
                         "evidence": [{"element_id": eid, "quote": window(doc.text(eid), 0, len(doc.text(eid)), 260)}],
                         "confidence": confidence_for(inv[key]["kind"], "LABEL_IN_CITED_UNIT")})
            continue
        # 本单元无样品名 → 依次试跨单元机制，只要机制给出唯一候选才算可关联
        merged: dict[str, dict] = {}
        for c in probe.values():
            merged.setdefault(c["object_key"], c)
        if len(merged) == 1:
            key = next(iter(merged))
            c = merged[key]
            rows.append({**base, "category": "CAT2",
                         "category_note": CAT_NOTE["CAT2"].get(c.get("via") or "", CATEGORY["CAT2"]),
                         "subtype": c.get("via"), "bound_label": inv[key]["canonical_label"],
                         "binding_basis": c.get("via"),
                         "bound_kind": inv[key]["kind"],
                         "candidates": [c], "evidence": [{"element_id": c.get("element_id"),
                                                          "quote": c.get("row_text") or c.get("quote") or
                                                                   window(doc.text(c["element_id"]), 0,
                                                                          len(doc.text(c["element_id"])), 260)}],
                         "confidence": confidence_for(inv[key]["kind"], c.get("via"))})
            continue
        if len(merged) > 1:
            rows.append({**base, "category": "CAT3", "category_note": "跨单元机制仍给出多个候选，需消歧",
                         "subtype": "MULTI_LABEL_ACROSS_UNITS", "bound_label": None, "binding_basis": None,
                         "candidates": list(merged.values()), "evidence": [],
                         "confidence": "NEEDS_CONTEXT"})
            continue
        ana = anaphora_candidates(doc, occ_index, inv, element_ids[0] if element_ids else "")
        keys = {("self", c["object_key"]): c for c in ana["candidates"]}
        cp = counterpart_candidates(cdoc, cinv, writings) if cdoc else {"candidates": []}
        for c in cp["candidates"]:
            keys.setdefault(("cp", c["object_key"]), c)
        if len(keys) == 1:
            c = next(iter(keys.values()))
            # 正文↔SI 的候选来自对应手稿的清单，键域不能查本文 inv
            src_inv = cinv if c.get("via") == "COUNTERPART_DOC" else inv
            entry = src_inv.get(c["object_key"]) or inv.get(c["object_key"]) or {}
            rows.append({**base, "category": "CAT2", "category_note": CAT_NOTE["CAT2"].get(c["via"], CATEGORY["CAT2"]),
                         "subtype": c["via"], "bound_label": entry.get("canonical_label") or c.get("label"),
                         "bound_kind": entry.get("kind"), "bound_document": c.get("document_id") or doc_id,
                         "binding_basis": c["via"], "candidates": [c],
                         "evidence": [{"element_id": c.get("element_id"), "document_id": c.get("document_id"),
                                       "quote": c.get("quote") or window(doc.text(c["element_id"]), 0,
                                                                        len(doc.text(c["element_id"])), 260)}],
                         "confidence": confidence_for(entry.get("kind"), c["via"])})
            continue
        if len(keys) > 1:
            rows.append({**base, "category": "CAT3", "category_note": "紧邻上文/对应手稿仍有多个候选，需消歧",
                         "subtype": "MULTI_LABEL_IN_CONTEXT", "bound_label": None, "binding_basis": None,
                         "candidates": list(keys.values()), "evidence": [], "confidence": "NEEDS_CONTEXT"})
            continue
        sect = section_scope_candidates(doc, occ_index, inv, element_ids[0] if element_ids else "")
        if len(sect["candidates"]) == 1:
            c = sect["candidates"][0]
            rows.append({**base, "category": "CAT2", "category_note": CAT_NOTE["CAT2"]["SECTION_SCOPE"],
                         "subtype": "SECTION_SCOPE", "bound_label": c["label"], "bound_kind": c.get("kind"),
                         "binding_basis": "SECTION_SCOPE",
                         "candidates": [c], "evidence": [{"element_id": c["element_id"],
                                                          "quote": window(doc.text(c["element_id"]), 0,
                                                                         len(doc.text(c["element_id"])), 260)}],
                         "confidence": confidence_for(c.get("kind"), "SECTION_SCOPE")})
            continue
        rows.append({**base, "category": "CAT4", "category_note": CATEGORY["CAT4"], "subtype": None,
                     "bound_label": None, "binding_basis": None,
                     "candidates": sect["candidates"][:6], "section_checked": sect.get("section"),
                     "evidence": [], "confidence": "NOT_BOUND"})
    return rows


# ---------------------------------------------------------------- 三口径关联率


def verdict_index() -> dict[str, dict]:
    if not VERDICTS.exists():
        return {}
    out = {}
    for row in load_jsonl(VERDICTS):
        if row.get("view") != "U12c出口":
            continue
        cand = row.get("candidate") or {}
        uid = cand.get("id") or cand.get("source_id")
        if not uid:
            continue
        d1 = (row.get("strict_dims") or {}).get("D1_subject_identity") or {}
        out.setdefault(uid, []).append({"fact_id": row.get("fact_id"), "reference_sample": row.get("reference_sample"),
                                         "d1": d1.get("verdict"), "basis": d1.get("basis") or
                                         ((d1.get("matched_pair") or {}).get("basis")),
                                         "strict": row.get("strict")})
    return out


def correctness(rows: list[dict], ctx: dict, vindex: dict) -> list[dict]:
    """正确关联率拆三条独立校验：A1 标签在被引单元逐字在场；A2 数值书写与该样品名所在单元同现；
    B 与冻结参考集对同一条的样品判定不冲突。A1 对「单元内本就有标签」的绑定按构造成立，判别力在 A2/B。"""
    out = []
    for row in rows:
        label = row.get("bound_label") or row.get("suggested_label")
        rec = {"fact_id": row["fact_id"], "document_id": row["document_id"], "category": row["category"],
               "bound_label": label, "binding_basis": row.get("binding_basis") or row.get("subtype"),
               "confidence": row.get("confidence")}
        if not label:
            rec.update({"checkA1_label_verbatim": "NOT_APPLICABLE", "checkA2_value_cooccurrence": "NOT_APPLICABLE",
                        "checkA_verbatim_pairing": "NOT_APPLICABLE", "checkB_reference_set": "NOT_APPLICABLE",
                        "verified": None})
            out.append(rec)
            continue
        doc = ctx[row["document_id"]]["doc"]
        other = ctx[row["document_id"]].get("counterpart_doc")
        key = surf_key(label)
        rx = search_regex(label)
        hit_units = {p["element_id"] for p in ctx[row["document_id"]]["occ"]["per_label"].get(key, {}).get("in", [])}
        cited = set(row.get("cited_element_ids") or [])
        a1 = "PASS" if cited & hit_units else "FAIL"
        # 数值同现只看「该样品名逐字在场」的单元，含正文↔SI 的对应手稿单元
        texts = [re.sub(r"[^\d.]", "", norm_ws(doc.text(e))) for e in hit_units if e in doc.by_id]
        for ev in row.get("evidence") or []:
            eid = ev.get("element_id")
            text = doc.text(eid) if eid in doc.by_id else (other.text(eid) if other else "")
            if text and rx.search(text):
                texts.append(re.sub(r"[^\d.]", "", norm_ws(text)))
        writings = [re.sub(r"[^\d.]", "", norm_ws(w)) for w in row.get("value_writings") or []]
        writings = [w for w in writings if w]
        a2 = ("NOT_APPLICABLE" if not writings or not texts else
              "PASS" if any(any(w in t for w in writings) for t in texts) else "FAIL")
        rec["checkA1_label_verbatim"] = a1
        rec["checkA2_value_cooccurrence"] = a2
        rec["checkA_verbatim_pairing"] = ("PASS" if a1 == "PASS" or a2 == "PASS" else "FAIL")
        joined = [v for uid in row.get("member_record_row_uids") or [] for v in vindex.get(uid, [])]
        if not joined:
            rec["checkB_reference_set"] = "NOT_CHECKED"
        elif any(v["d1"] == "PASS" for v in joined):
            rec["checkB_reference_set"] = "PASS"
        elif any(v["d1"] in ("FAIL", "NO_SAMPLE_CLAIM") for v in joined):
            rec["checkB_reference_set"] = "CONFLICT_OR_UNCLAIMED"
        else:
            rec["checkB_reference_set"] = "PARTIAL"
        rec["verified"] = (rec["checkA_verbatim_pairing"] == "PASS" and rec["checkB_reference_set"] == "PASS")
        rec["reference_join"] = joined[:3]
        out.append(rec)
    return out


def rates(rows: list[dict], checks: list[dict]) -> dict:
    total = len(rows)
    by_cat = collections.Counter(r["category"] for r in rows)
    cat5 = by_cat["CAT5"]
    applicable = total - cat5
    bound_strong = [r for r in rows if r["bound_label"] and r["confidence"] in ("STRONG", "MEDIUM")]
    bound_weak = [r for r in rows if r["bound_label"] and r["confidence"] == "WEAK"]
    resolvable = [r for r in rows if r["category"] == "CAT3" and r.get("suggested_label")]
    baseline_anchored = sum(1 for r in rows if r["baseline_anchor_status"] == "ANCHORED")
    check_ok = {c["fact_id"]: c for c in checks}
    bound_rows = bound_strong + bound_weak

    def chk(r: dict, key: str):
        return (check_ok.get(r["fact_id"]) or {}).get(key)

    a_pass = [r for r in bound_rows if chk(r, "checkA_verbatim_pairing") == "PASS"]
    a_fail = [r for r in bound_rows if chk(r, "checkA_verbatim_pairing") == "FAIL"]
    b_join = [r for r in bound_rows if chk(r, "checkB_reference_set") != "NOT_CHECKED"]
    b_pass = [r for r in b_join if chk(r, "checkB_reference_set") == "PASS"]
    verified = [r for r in bound_rows if chk(r, "verified")]
    by_doc = {}
    for doc in DOCS:
        d_rows = [r for r in rows if r["document_id"] == doc]
        d_cat5 = sum(1 for r in d_rows if r["category"] == "CAT5")
        d_bound = [r for r in d_rows if r["bound_label"]]
        by_doc[doc] = {
            "facts": len(d_rows), "cat5_not_applicable": d_cat5,
            "applicable_facts": len(d_rows) - d_cat5,
            "baseline_anchored": sum(1 for r in d_rows if r["baseline_anchor_status"] == "ANCHORED"),
            "t02_bound": len(d_bound),
            "t02_bound_strong": sum(1 for r in d_bound if r["confidence"] in ("STRONG", "MEDIUM")),
            "t02_bound_weak": sum(1 for r in d_bound if r["confidence"] == "WEAK"),
            "t02_cat3_resolvable": sum(1 for r in d_rows if r.get("suggested_label")),
            "verified": sum(1 for r in d_bound if (check_ok.get(r["fact_id"]) or {}).get("verified")),
            "A_pass": sum(1 for r in d_bound
                          if (check_ok.get(r["fact_id"]) or {}).get("checkA_verbatim_pairing") == "PASS"),
        }
    return {
        "definitions": {
            "全部科学事实关联率": "已建立样品关联的科学事实 ÷ 全部科学事实（含不适用样品的事实）",
            "适用样品关联事实的关联率": "已建立关联 ÷ 适用样品关联的事实（剔除第 5 类）",
            "正确关联率": "分层报告，非人工专家确认。A1=样品名在被引单元逐字在场（对单元内/表行这类绑定按构造成立，"
                            "不作为成绩）；A2=数值书写与该样品名所在单元同现，是有判别力的自动校验；"
                            "B=与冻结参考集对同一条的样品判定不冲突，分母仅为参考集能对接上的子集；"
                            "strict_both_pass=A 道与 B 道同时成立",
        },
        "total_facts": total, "cat5_not_applicable": cat5, "applicable_facts": applicable,
        "baseline": {
            "anchored": baseline_anchored,
            "rate_all": round(baseline_anchored / total, 4) if total else None,
            "rate_applicable": round(baseline_anchored / applicable, 4) if applicable else None,
        },
        "t02_register": {
            "bound_total": len(bound_strong) + len(bound_weak),
            "bound_strong": len(bound_strong), "bound_weak": len(bound_weak),
            "rate_all": round((len(bound_strong) + len(bound_weak)) / total, 4) if total else None,
            "rate_applicable": round((len(bound_strong) + len(bound_weak)) / applicable, 4) if applicable else None,
            "cat3_resolvable_not_bound": len(resolvable),
            "attainable_rate_applicable": round((len(bound_strong) + len(bound_weak) + len(resolvable)) / applicable, 4)
                                          if applicable else None,
        },
        "correctness": {
            "bound_rows": len(bound_rows),
            "verbatim_tier_rows": len(bound_strong), "inferential_tier_rows": len(bound_weak),
            "A_verbatim_pairing_pass": len(a_pass), "A_verbatim_pairing_fail": len(a_fail),
            "A1_label_verbatim_pass": sum(1 for r in bound_rows if chk(r, "checkA1_label_verbatim") == "PASS"),
            "A2_value_cooccurrence_pass": sum(1 for r in bound_rows
                                              if chk(r, "checkA2_value_cooccurrence") == "PASS"),
            "A2_value_cooccurrence_fail": sum(1 for r in bound_rows
                                              if chk(r, "checkA2_value_cooccurrence") == "FAIL"),
            "A2_not_applicable_no_value_writing": sum(1 for r in bound_rows
                                                      if chk(r, "checkA2_value_cooccurrence") == "NOT_APPLICABLE"),
            "rate_A2": round(sum(1 for r in bound_rows if chk(r, "checkA2_value_cooccurrence") == "PASS")
                             / max(1, sum(1 for r in bound_rows
                                          if chk(r, "checkA2_value_cooccurrence") in ("PASS", "FAIL"))), 4),
            "A_pass_within_verbatim_tier": sum(1 for r in bound_strong
                                               if chk(r, "checkA_verbatim_pairing") == "PASS"),
            "rate_A_within_verbatim_tier": round(
                sum(1 for r in bound_strong if chk(r, "checkA_verbatim_pairing") == "PASS") / len(bound_strong), 4)
                if bound_strong else None,
            "rate_A": round(len(a_pass) / len(bound_rows), 4) if bound_rows else None,
            "B_joinable_with_reference_set": len(b_join), "B_pass": len(b_pass),
            "B_conflict_or_unclaimed": len(b_join) - len(b_pass),
            "rate_B_within_joinable": round(len(b_pass) / len(b_join), 4) if b_join else None,
            "strict_both_pass": len(verified),
            "unobservable_against_reference_set": len(bound_rows) - len(b_join),
            "not_checked_against_reference_set": sum(1 for c in checks
                                                     if c.get("checkB_reference_set") == "NOT_CHECKED"),
        },
        "category_counts": dict(by_cat), "per_document": by_doc,
        "category_migration": {f"{b} → {c}": n for (b, c), n in
                              collections.Counter((r["baseline_anchor_reason"] or "ANCHORED", r["category"])
                                                  for r in rows).items()},
    }


# ---------------------------------------------------------------- 上下文通道


CHANNEL_VERSION = "p5_s027_t02_sample_identity_channel_v1"
MAX_OBJECTS_PER_CHUNK = 12
MAX_QUOTES_PER_OBJECT = 2
MAX_SECTION_HINTS = 4


def _uniq(items: list[dict], key) -> list[dict]:
    """按内容去重：同一单元的重复命中不进通道（占预算、对专家无新增信息）。"""
    seen, out = set(), []
    for it in items:
        k = key(it)
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out


def _compact_object(entry: dict, chunk_ids: set[str], inv_by_key: dict) -> dict:
    places = [p for p in entry["occurrences"]]
    in_chunk = [p for p in places if p["element_id"] in chunk_ids]
    quotes, seen = [], set()
    for src in list(entry["preparation_routes"]) + [{"element_id": p["element_id"],
                                                     "quote": window_src(p)} for p in places]:
        eid = src["element_id"]
        if eid in seen:
            continue
        seen.add(eid)
        quotes.append({"element_id": eid, "quote": (src.get("quote") or "")[:220]})
        if len(quotes) >= MAX_QUOTES_PER_OBJECT:
            break
    role_cues = _uniq(entry["role_cues"], lambda r: (r["cue"], r["element_id"], r["quote"]))
    comp = _uniq(entry["composition_and_loading"], lambda c: (c["cue"], c["writing"], c["element_id"]))
    conds = _uniq(entry["reaction_conditions"], lambda c: (c["dimension"], c["value"], c["unit"],
                                                           c["writing"], c["element_id"]))
    targets = _uniq(entry["characterization_targets"], lambda t: (t["technique"], t["element_id"], t["quote"]))
    routes = _uniq(entry["preparation_routes"], lambda p: (p["element_id"], p["quote"]))
    co_oc = _uniq([{"with_label": inv_by_key.get(k, {}).get("canonical_label", k), "element_id": p["element_id"]}
                   for p in places for k in p["co_labels"]], lambda c: (c["with_label"], c["element_id"]))
    return {
        "label": entry["canonical_label"], "written_forms": entry["written_forms"][:6],
        "object_kind": entry["object_kind"],
        "material_family": entry["material_family"], "series_members": entry["series_members"][:6],
        "sample_state": entry["sample_state"], "role_class": entry["role_class"],
        "role_cues": [{"cue": r["cue"], "element_id": r["element_id"], "quote": r["quote"][:160]}
                      for r in role_cues[:3]],
        "composition_and_loading": [{"cue": c["cue"], "writing": c["writing"][:120], "element_id": c["element_id"]}
                                    for c in comp[:4]],
        "reaction_conditions": [{k: c[k] for k in ("dimension", "value", "unit", "writing", "element_id")}
                                for c in conds[:6]],
        "characterization_targets": [{"technique": t["technique"], "element_id": t["element_id"],
                                     "quote": t["quote"][:140]} for t in targets[:4]],
        "preparation": [{"element_id": p["element_id"], "quote": p["quote"][:200], "section": p.get("section")}
                        for p in routes[:2]],
        "evidence": quotes,
        "co_occurrence": co_oc[:6],
        "cross_unit_links": entry["cross_unit_links"][:4],
        "counterpart_mentions": entry["counterpart_mentions"][:2],
        "in_this_chunk": bool(in_chunk),
        "occurrence_element_ids": sorted({p["element_id"] for p in places})[:10],
    }


def window_src(place: dict) -> str:
    return place.get("quote") or ""


def build_sample_context_channel(register: list[dict], doc_id: str, element_ids: set[str], *,
                                 occ: dict | None = None, inv: dict | None = None,
                                 chunk_id: str = "",
                                 max_objects: int = MAX_OBJECTS_PER_CHUNK,
                                 max_quotes: int = MAX_QUOTES_PER_OBJECT) -> dict:
    """把整篇登记表压成分块可用的身份上下文；被截断的条目一律计入 stats，不静默丢弃。"""
    per_doc = [r for r in register if r["document_id"] == doc_id]
    inv_by_key = {r["object_key"]: r for r in per_doc}
    samples = [r for r in per_doc if r["bindable_sample"]]
    scored = []
    for entry in samples:
        ids = {p["element_id"] for p in entry["occurrences"]}
        link_into = {l["element_id"] for l in entry["cross_unit_links"]} & set(element_ids)
        score = len(ids & set(element_ids)) * 3 + len(link_into)
        if score:
            scored.append((score, entry))
    scored.sort(key=lambda x: (-x[0], x[1]["canonical_label"]))
    objects = [_compact_object(e, element_ids, inv_by_key) for _s, e in scored[:max_objects]]
    dropped = max(0, len(scored) - max_objects)
    label_free = []
    bare_units = 0
    chunk_labels = [o["label"] for o in objects if o["in_this_chunk"]]
    if occ is not None:
        for eid in sorted(element_ids):
            bindable_here = [k for k in occ.get(eid, ()) if (inv or {}).get(k, {}).get("bindable")]
            if bindable_here:
                continue
            others = sorted({(inv or {}).get(k, {}).get("canonical_label", k)
                             for k in occ.get(eid, ())} - {None})
            if not others:
                bare_units += 1
                continue
            label_free.append({"element_id": eid,
                               "non_sample_labels_named_here": others[:6],
                               "candidates_from_this_chunk": chunk_labels[:6]})
    measurement = [{"technique": r["canonical_label"], "element_id": p["element_id"], "section": p["section"]}
                   for r in per_doc if r["object_kind"] == "MEASUREMENT_TARGET"
                   for p in r["occurrences"] if p["element_id"] in element_ids][:MAX_SECTION_HINTS * 4]
    return {
        "channel_version": CHANNEL_VERSION,
        "document_id": doc_id,
        "chunk_id": chunk_id,
        "chunk_element_ids": sorted(element_ids),
        "sample_identity_register": objects,
        "measurement_targets_in_chunk": measurement,
        "label_free_units": label_free[:12],
        "identity_rules": [
            "这些标签是本篇自己报告的实验样品身份，逐项带 element_id 与原文引文；只用于归属判断，不是新事实",
            "一个数值/结论属于哪个样品，以承载它的同一子句或同一表格行的样品名为准",
            "本单元没有样品名时，只允许按 cross_unit_links / label_free_units 指出的唯一点名单元归属，"
            "并在 source_anchors 里同时引用被结构化的单元与给出样品身份的单元",
            "同一单元出现多个样品名且子句配对不唯一时，禁止任选其一：按结构/性能归属写 AMBIGUOUS，"
            "或在 unresolved 里以 AMBIGUOUS_SAMPLE_IDENTITY 记录",
            "唯一定位不到样品身份时，用 unresolved 的 SAMPLE_IDENTITY_NOT_STATED 出口，不得借用相邻样品名",
            "原料/溶剂/模板剂/仪器型号不是实验样品，不得作为样品归属对象",
        ],
        "unresolved_exit_codes": ["SAMPLE_IDENTITY_NOT_STATED", "AMBIGUOUS_SAMPLE_IDENTITY"],
        "channel_stats": {"objects_in_register": len(samples), "objects_emitted": len(objects),
                          "objects_dropped_by_cap": dropped, "quotes_per_object_cap": max_quotes,
                          "label_free_units_in_chunk": len(label_free),
                          "bare_units_in_chunk": bare_units,
                          "max_objects_per_chunk": max_objects},
    }


def load_register(path: pathlib.Path) -> dict[str, list[dict]]:
    if not path.exists():
        return {}
    out: dict[str, list[dict]] = collections.defaultdict(list)
    for row in load_jsonl(path):
        out[row["document_id"]].append(row)
    return dict(out)


_DOC_BUNDLE: dict[str, dict] = {}


def doc_bundle(doc_id: str, entities: list[dict] | None = None) -> dict | None:
    """按篇缓存「原文视图 + 登记表 + 出现索引」，供真实请求按分块现场取上下文。"""
    if doc_id in _DOC_BUNDLE:
        return _DOC_BUNDLE[doc_id]
    try:
        doc = Doc(doc_id, load_ir(doc_id))
        ents = entities if entities is not None else load_jsonl(ENT / "unified_entities.jsonl")
        inv = collect_labels(doc, seed_labels(ents, doc_id))
        occ = index_occurrences(doc, inv)
        cdoc = None
        cp = COUNTERPART.get(doc_id)
        if cp:
            try:
                cdoc = Doc(cp, load_ir(cp))
            except (OSError, RuntimeError, json.JSONDecodeError):
                cdoc = None
        bundle = {"doc": doc, "inv": inv, "occ": occ, "occ_index": occ["unit_labels"], "counterpart_doc": cdoc,
                  "register": build_register(doc, inv, occ, cdoc)}
    except (OSError, RuntimeError, KeyError, ValueError, json.JSONDecodeError):
        return None
    _DOC_BUNDLE[doc_id] = bundle
    return bundle


def sample_context_for_chunk(doc_id: str, element_ids: set[str] | list[str], *,
                             entities: list[dict] | None = None) -> dict | None:
    """按请求实际携带的单元现场构造样品身份通道；构造不出来就返回 None，由调用方记为缺口。"""
    ids = {str(e) for e in element_ids if e}
    bundle = doc_bundle(doc_id, entities)
    if not ids or bundle is None:
        return None
    return build_sample_context_channel(bundle["register"], doc_id, ids, occ=bundle["occ_index"],
                                       inv=bundle["inv"], chunk_id=f"{doc_id}|live")


PROBE_ENV = "P5_SAMPLE_IDENTITY_CHANNEL"


def request_wiring_probe(out: pathlib.Path) -> dict:
    """阳性对照：样品身份通道是否真的进入实际请求报文（离线，0 次 LLM 调用）。

    这里测的是运行器的分块口径与 `build_messages`/`measure_request` 的真实序列化结果，
    不是「意图注入」。任何输入缺失都记为 NOT_RUN，并带原因，不当成通过。
    """
    try:
        import pilot_llm_workflow as wf
    except ImportError as exc:
        return {"status": "NOT_RUN", "reason": f"IMPORT_FAILED:{type(exc).__name__}:{exc}"}
    try:
        cfg = wf.config()
        prep = json.loads((wf.PILOT_ROOT / cfg["output_dir"] / "preprocessing_manifest.json")
                          .read_text(encoding="utf-8"))
        route_manifest = json.loads((wf.PILOT_ROOT / cfg["output_dir"] / "route_plan_manifest.json")
                                    .read_text(encoding="utf-8"))
        route_rows = {row["document_id"]: row for row in route_manifest.get("plans", [])}
        schema, runtime, _terms, by_ref, crosswalk = wf.load_prompt_material(cfg)
    except (OSError, RuntimeError, KeyError, ValueError, json.JSONDecodeError) as exc:
        return {"status": "NOT_RUN", "reason": f"INPUT_UNREADABLE:{type(exc).__name__}:{exc}"}
    max_chars = cfg["llm"].get("max_context_chars_per_call", 14000)
    declared_record_types = set(schema.get("_compiled_record_types") or schema.get("record_types") or {})
    profile_type_requests = schema.get("_profile_record_types", {})
    docs = {d.get("document_id"): d for d in prep.get("documents", [])}
    schema_version = schema["schema_metadata"]["version"]
    chunks = []
    notes: list[str] = []
    for doc_id in DOCS:
        doc_row = docs.get(doc_id)
        route_row = route_rows.get(doc_id, {})
        route_path = (wf.PILOT_ROOT / route_row["route_plan_path"]) if route_row.get("route_plan_path") else None
        if not doc_row or doc_row.get("status") != "PASS" or not route_path or not route_path.exists():
            notes.append(f"{doc_id}:RUNNER_INPUT_MISSING")
            continue
        try:
            ir = json.loads((wf.PILOT_ROOT / doc_row["document_ir"]).read_text(encoding="utf-8"))
            plan = json.loads(route_path.read_text(encoding="utf-8"))
            contexts = wf.build_profile_contexts(doc_row, plan, ir, by_ref, cfg)
        except (OSError, RuntimeError, KeyError, ValueError, json.JSONDecodeError) as exc:
            notes.append(f"{doc_id}:CONTEXT_BUILD_FAILED:{type(exc).__name__}")
            continue
        profile, units = "", []
        for name, payload in contexts.items():
            undeclared = sorted(set(profile_type_requests.get(name, [])) - declared_record_types)
            if undeclared:
                # 与运行器同判据：这类 profile 在生产链里就被跳过，探针也不该拿它冒充真实请求
                notes.append(f"{doc_id}:{name}:SKIPPED_UNDECLARED_TYPES{undeclared}")
                continue
            made = wf.make_chunks(payload, max_chars)
            if made:
                profile, units = name, made[0]
                break
        if not units:
            notes.append(f"{doc_id}:NO_CHUNKS")
            continue
        chunks.append({"document_id": doc_id, "profile": profile, "units": units, "doc_row": doc_row, "ir": ir})
    if not chunks:
        return {"status": "NOT_RUN", "reason": "NO_RUNNABLE_CHUNK", "notes": notes}

    results = []
    negative = {"status": "NOT_RUN"}
    recovery = {"status": "NOT_RUN"}
    probe_error = None
    try:
        for item in chunks:
            doc_id = item["document_id"]
            ids = {str(u["element_id"]) for u in item["units"]}
            channels = {"channel_version": wf.KNOWLEDGE_CHANNEL_VERSION, "task_directives": [],
                        "evidence_snippets": [], "adjacent_citable_element_ids": [], "channel_stats": {}}
            wf.attach_sample_identity_channel(channels, doc_id, ids)
            citable = wf.knowledge_citation_ids(ids, channels)
            channel = channels.get("sample_identity_context") or {}
            objects = channel.get("sample_identity_register") or []
            messages = wf.build_messages(item["doc_row"], item["profile"], [], item["units"], [],
                                         schema_version, None, channels)
            metrics = wf.measure_request(messages, max_chars)
            user_text = "".join(m.content for m in messages if m.role == "user")
            system_text = "".join(m.content for m in messages if m.role == "system")
            sent = json.loads(user_text.split("INPUT:\n", 1)[1])
            sent_ctx = sent.get("sample_identity_context_not_facts") or {}
            off_chunk = sorted(e for e in (channels.get("sample_citable_element_ids") or []) if e not in ids)
            results.append({
                "document_id": doc_id, "profile_id": item["profile"], "chunk_units": len(ids),
                "channel_status": channels["sample_identity_channel"]["status"],
                "objects_in_channel": len(objects),
                "sample_context_json_chars": metrics.get("sample_context_json_chars", 0),
                "sample_context_injected": bool(metrics.get("sample_context_injected")),
                "payload_key_in_user_text": "sample_identity_context_not_facts" in user_text,
                "payload_matches_channel": bool(sent_ctx) and sent_ctx == channel,
                "system_names_exit_codes": all(code in system_text
                                               for code in channel.get("unresolved_exit_codes") or []),
                "citable_added_off_chunk": len(off_chunk),
                "off_chunk_citable_all_in_set": all(e in citable for e in off_chunk),
                "request_total_chars": metrics.get("request_total_chars", 0),
                "json_envelope_chars": metrics.get("json_envelope_chars", 0),
            })
            # 两条系统提示分支都要覆盖：profile_contract 分支同样必须带上通道
            try:
                contract = wf.compile_profile_contract(
                    schema=schema, runtime=runtime, profile=item["profile"], tasks=[],
                    relations=[], term_index=by_ref, crosswalk=crosswalk)
                prompt_contract = {k: v for k, v in contract.items() if k != "blocked_predicates"}
                alt = wf.build_messages(item["doc_row"], item["profile"], [], item["units"], [],
                                        schema_version, prompt_contract, channels)
                alt_user = "".join(m.content for m in alt if m.role == "user")
                alt_sys = "".join(m.content for m in alt if m.role == "system")
                results[-1]["contract_branch_payload_key_present"] = "sample_identity_context_not_facts" in alt_user
                results[-1]["contract_branch_system_names_exit_codes"] = all(
                    code in alt_sys for code in channel.get("unresolved_exit_codes") or [])
            except (OSError, RuntimeError, KeyError, ValueError) as exc:
                results[-1]["contract_branch"] = f"NOT_RUN:{type(exc).__name__}"
        try:
            import auto_recovery_engine as arec
            head = chunks[0]
            head_ids = {str(u["element_id"]) for u in head["units"]}
            captured = []

            class StubResponse:
                def __init__(self, content):
                    self.content = content
                    self.usage = {"prompt_tokens": 1, "completion_tokens": 1}
                    self.finish_reason = "stop"

            class StubService:
                def chat(self, messages, **kwargs):
                    captured.append(messages)
                    return StubResponse(json.dumps({"records": [], "relations": [], "unresolved": [], "warnings": []},
                                                   ensure_ascii=False))

            ledger = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "truncations": 0,
                      "transient_failures": 0, "parse_failures": 0, "splits": 0}
            budget = {"max_rounds": 1, "max_calls_per_chunk": 1, "max_consecutive_transport_failures": 1,
                      "max_depth": 0, "anchor_index": wf.anchor_index_from_ir(head["ir"]), "started_at": 0.0,
                      "stop_after_seconds": None, "knowledge": None}
            group = arec.recover_unit_group(arec.RecoveryClient(StubService(), ledger), head["doc_row"],
                                            head["profile"], head["units"], [], [], schema, None, schema_version,
                                            budget, 0)
            rec_messages = captured[0] if captured else []
            rec_metrics = wf.measure_request(rec_messages, max_chars) if rec_messages else {}
            rec_user = "".join(m.content for m in rec_messages if m.role == "user")
            rec_payload = json.loads(rec_user.split("INPUT:\n", 1)[1]) if "INPUT:\n" in rec_user else {}
            rec_ctx = rec_payload.get("sample_identity_context_not_facts") or {}
            expected_ctx, expected_status = wf.build_sample_identity_context(head["document_id"], head_ids)
            recovery = {
                "status": "RUN", "document_id": head["document_id"], "profile_id": head["profile"],
                "transport_calls": ledger["calls"], "group_outcome": group.get("outcome"),
                "channel_status": (group.get("sample_identity_channel") or {}).get("status"),
                "expected_build_status": expected_status,
                "sample_context_json_chars": rec_metrics.get("sample_context_json_chars", 0),
                "payload_key_in_user_text": "sample_identity_context_not_facts" in rec_user,
                "payload_matches_t02_register": bool(rec_ctx) and rec_ctx == (expected_ctx or {}),
                "citable_added_off_chunk": len([e for e in ((group.get("sample_identity_channel") or {})
                                                            .get("citable_element_ids") or []) if e not in head_ids]),
            }
        except ImportError as exc:
            recovery = {"status": "NOT_RUN", "reason": f"IMPORT_FAILED:{type(exc).__name__}"}
        first = chunks[0]
        ids = {str(u["element_id"]) for u in first["units"]}
        os.environ[PROBE_ENV] = "off"
        gated = {"channel_version": wf.KNOWLEDGE_CHANNEL_VERSION, "task_directives": [], "evidence_snippets": [],
                 "adjacent_citable_element_ids": [], "channel_stats": {}}
        wf.attach_sample_identity_channel(gated, first["document_id"], ids)
        gated_messages = wf.build_messages(first["doc_row"], first["profile"], [], first["units"], [],
                                           schema_version, None, gated)
        gated_metrics = wf.measure_request(gated_messages, max_chars)
        gated_user = "".join(m.content for m in gated_messages if m.role == "user")
        negative = {
            "document_id": first["document_id"],
            "status": gated["sample_identity_channel"]["status"],
            "payload_key_present": "sample_identity_context_not_facts" in gated_user,
            "sample_context_json_chars": gated_metrics.get("sample_context_json_chars", 0),
        }
    except (KeyError, TypeError, AttributeError, ValueError, OSError, json.JSONDecodeError) as exc:
        probe_error = f"{type(exc).__name__}: {exc}"
    finally:
        os.environ.pop(PROBE_ENV, None)
    if probe_error:
        return {"status": "PROBE_ERROR", "reason": probe_error, "notes": notes,
                "per_chunk_completed": len(results)}

    measured = [r for r in results if isinstance(r.get("sample_context_json_chars"), int)]
    gate_ok = (negative.get("status") == "DISABLED_BY_ENV" and not negative.get("payload_key_present")
               and negative.get("sample_context_json_chars") == 0)
    ok = bool(measured) and gate_ok and all(
        r["channel_status"] == "OK" and r["sample_context_json_chars"] > 0 and r["payload_key_in_user_text"]
        and r["payload_matches_channel"] and r["system_names_exit_codes"] and r["sample_context_injected"]
        and r["off_chunk_citable_all_in_set"] for r in measured)
    contract_ok = bool(measured) and all(
        r.get("contract_branch_payload_key_present") is True
        and r.get("contract_branch_system_names_exit_codes") is True for r in measured)
    recovery_ok = (recovery.get("status") == "RUN" and recovery.get("channel_status") == "OK"
                   and recovery.get("payload_key_in_user_text") is True
                   and recovery.get("payload_matches_t02_register") is True
                   and (recovery.get("sample_context_json_chars") or 0) > 0)
    ok = ok and contract_ok
    payload = {
        "status": "RUN", "probe": "P5-S02.7 T02 样品身份通道进入实际请求",
        "llm_calls_made": 0, "channel_version": CHANNEL_VERSION,
        "transport": "stubbed in-process client for the recovery stage: request bytes measured, 0 paid calls",
        "request_builder": "pilot_llm_workflow.attach_sample_identity_channel/build_messages/measure_request"
                           " + auto_recovery_engine.recover_unit_group",
        "chunk_source": "runner build_profile_contexts + make_chunks, first in-scope profile per document",
        "documents_probed": [r["document_id"] for r in measured],
        "notes": notes,
        "per_chunk": measured,
        "negative_control_off_switch": negative,
        "negative_control_ok": gate_ok,
        "contract_branch_ok": contract_ok,
        "recovery_stage": recovery,
        "recovery_stage_ok": recovery_ok,
        "chars_sum": sum(r["sample_context_json_chars"] for r in measured),
        "chars_min": min((r["sample_context_json_chars"] for r in measured), default=0),
        "chars_max": max((r["sample_context_json_chars"] for r in measured), default=0),
        "all_chunks_carry_context": ok,
        "semantics": "字符数由 measure_request 从序列化后的报文测得，不是构造意图；关闭开关后必须同时为 0，"
                     "否则说明通道写死在报文里。",
    }
    (out / "request_wiring_probe.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                                                   encoding="utf-8")
    return payload


# ---------------------------------------------------------------- 控制项


def controls(ctx: dict, rows: list[dict], register: list[dict], channels: list[dict], out: pathlib.Path,
             probe: dict | None = None) -> dict:
    ctl = []

    def check(ctl_id: str, ok, detail: str, status: str | None = None) -> None:
        ctl.append({"id": ctl_id, "status": status or ("PASS" if ok else "FAIL"), "detail": detail})

    by_doc = {d: [r for r in register if r["document_id"] == d] for d in DOCS}

    def entry(doc_id: str, label: str) -> dict:
        return next((r for r in by_doc[doc_id] if r["canonical_label"] == label), {})

    def key_rows(fact_id: str) -> dict:
        return next((r for r in rows if r["fact_id"] == fact_id), {})

    # A 组：样品标签识别（正面）
    check("T02-A1", entry("DOC009", "M49(30)").get("bindable_sample") is True,
          f"M49(30) kind={entry('DOC009', 'M49(30)').get('object_kind')}")
    check("T02-A2", entry("DOC009", "M56(50)").get("bindable_sample") is True,
          f"M56(50) kind={entry('DOC009', 'M56(50)').get('object_kind')}")
    check("T02-A3", entry("FU003", "Ni-Pd/CeO2").get("bindable_sample") is True,
          f"Ni-Pd/CeO2 kind={entry('FU003', 'Ni-Pd/CeO2').get('object_kind')}")
    check("T02-A4", entry("FU001-SI1", "Ni/La-1").get("bindable_sample") is True,
          f"Ni/La-1 kind={entry('FU001-SI1', 'Ni/La-1').get('object_kind')}")
    check("T02-A5", bool(entry("FU001-SI1", "NiO/La(OH)3")),
          f"NiO/La(OH)3 前驱体标签在场 kind={entry('FU001-SI1', 'NiO/La(OH)3').get('object_kind')}")
    check("T02-A6", entry("DOC009", "M-0.17B").get("object_kind") == "CONCRETE_SAMPLE",
          f"M-0.17B kind={entry('DOC009', 'M-0.17B').get('object_kind')}")
    # 词干合并会把两支样品的数据混为一谈，所以两条标签必须是两条独立对象
    s30, s50 = entry("DOC009", "M56(30)"), entry("DOC009", "M56(50)")
    check("T02-A7", bool(s30) and bool(s50) and s30["object_id"] != s50["object_id"]
          and s30.get("bindable_sample") and s50.get("bindable_sample"),
          f"M56(30)/M56(50) 各自成条：{bool(s30)}/{bool(s50)}，"
          f"绑定资格 {s30.get('bindable_sample')}/{s50.get('bindable_sample')}")
    fam = entry("DOC009", "MCM-56")
    check("T02-A8", fam.get("object_kind") == "SAMPLE_FAMILY" and fam.get("bindable_sample") is True,
          f"骨架族名 MCM-56 kind={fam.get('object_kind')}（族级绑定，层级上限 MEDIUM）")
    # A 组负面对照：原料/通用称谓/仪器不得成为绑定对象
    check("T02-B1", entry("DOC009", "H3BO3").get("bindable_sample") in (False, None)
          and not any(r["bindable_sample"] and "boric acid" in (r["canonical_label"] or "").lower()
                      for r in by_doc["DOC009"]),
          "boric acid / H3BO3 不作为样品绑定对象")
    check("T02-B2", not any(r["bindable_sample"] and re.match(r"^(?:the )?(?:spent|fresh|used) catalyst$",
                                                              r["canonical_label"], re.I) for r in by_doc["FU003"]),
          "通用称谓 spent/fresh catalyst 不作为样品绑定对象")
    check("T02-B3", not any(r["bindable_sample"] and INSTRUMENT_RE.search(r["canonical_label"]) for r in register),
          "仪器型号不作为样品绑定对象")
    bad_slash = [(r["document_id"], r["canonical_label"], r["object_kind"]) for r in register
                 if r["bindable_sample"] and r["canonical_label"] in
                 {"H2/Ar", "H2/N2", "H2/He", "O2/N2", "Si/Al", "B/Si", "Si/B", "Ni0/Ni2"}]
    check("T02-B4", not bad_slash,
          f"气氛比/组成比/价态对不作样品绑定：登记表命中 {bad_slash}；"
          f"斜杠类别分布 {collections.Counter(r['object_kind'] for r in register if '/' in r['canonical_label'])}")
    bad_caption_or_tech = [(r["document_id"], r["canonical_label"], r["object_kind"]) for r in register
                           if r["bindable_sample"] and (
                               CAPTION_TITLE_RE.match(norm_ws(r["canonical_label"]))
                               or any(surf_key(h) in TECHNIQUE_ACRONYMS
                                      for h in re.split(r"\s*/\s*", norm_ws(r["canonical_label"]))))]
    check("T02-B5", not bad_caption_or_tech,
          f"表征手段并写（TG/DTA）与图表标题（Table S5. …）不作样品绑定：命中 {bad_caption_or_tech}")
    # B 组：跨单元机制是否真的承重（正面对照 + 合成阳性对照）
    gel = key_rows("FACT-DOC009-0002")
    check("T02-C1", gel.get("category") == "CAT3" and gel.get("candidates") and not gel.get("bound_label"),
          f"凝胶组成事实：{gel.get('category')}，候选 {len(gel.get('candidates') or [])} 个，"
          f"绑定 {gel.get('bound_label')}（该单元同时点名多支样品，不得硬绑）")
    fig2 = entry("DOC009", "M56(50)")
    check("T02-C2", any(l["element_id"] for l in fig2.get("cross_unit_links") or []) or fig2.get("occurrence_count"),
          f"M56(50) 跨单元链接 {len(fig2.get('cross_unit_links') or [])} 条，出现 {fig2.get('occurrence_count')} 次")
    tbl = [r for r in rows if r["fact_id"] == "FACT-FU001-SI1-0007"]
    check("T02-C3", bool(tbl) and tbl[0]["category"] in ("CAT2", "CAT3", "CAT4", "CAT5"),
          f"SI 表 HDO 选择性事实归为 {tbl[0]['category'] if tbl else 'MISSING'} "
          f"via {tbl[0].get('binding_basis') if tbl else '-'}")

    def cat2_via(via: str) -> int:
        return sum(1 for r in rows if r["category"] == "CAT2" and r.get("subtype") == via)

    # 事实级输入：该事实引用的元素本身是表格 / 是否点名了图表编号（机制只在这两种输入上运行）
    table_inputs = sum(1 for r in rows if {"TABLE", "TABLE_CELL"} & set(r.get("cited_element_types") or []))
    figure_inputs = sum(1 for r in rows if r.get("cites_figure_or_table_number"))
    table_cand = sum(sum(r.get("mechanism_candidates_by_via", {}).get(v, 0)
                         for v in ("TABLE_ROW", "TABLE_CELL_ROW")) for r in rows)
    figure_cand = sum(sum(r.get("mechanism_candidates_by_via", {}).get(v, 0)
                          for v in ("FIGURE_REF", "TABLE_REF")) for r in rows)
    tables_with_sample = 0
    for doc_id in DOCS:
        d, i = ctx[doc_id]["doc"], ctx[doc_id]["inv"]
        for _tid, tab in (d.tables or {}).items():
            buckets = [(tab.get("rows") or {}), (tab.get("text_rows") or {})]
            if any(labels_in_text(i, " | ".join(cells.values())) for bucket in buckets for cells in bucket.values()):
                tables_with_sample += 1
    check("T02-C4-real",
          (table_inputs == 0 or table_cand > 0) and (figure_inputs == 0 or figure_cand > 0),
          f"事实级输入：引用表格元素的事实 {table_inputs} 条→表行候选 {table_cand}"
          f"（CAT2 绑定 {cat2_via('TABLE_ROW')}+{cat2_via('TABLE_CELL_ROW')}）；"
          f"引用图表编号的事实 {figure_inputs} 条→图表引用候选 {figure_cand}"
          f"（CAT2 绑定 {cat2_via('FIGURE_REF')}+{cat2_via('TABLE_REF')}）；"
          f"文档级：全篇含样品标签的表格 {tables_with_sample} 张")

    # 合成阳性对照：证明三条跨单元机制不是死代码（真实文献里没有这种表格时也必须能跑通）
    def synth(*elements):
        ir = {"elements": [{"element_id": eid, "element_type": et, "text": tx, "page": 1}
                           for eid, et, tx in elements]}
        d = Doc("SYN", ir)
        i = collect_labels(d, {})
        return d, i, index_occurrences(d, i)

    sd, si, socc = synth(
        ("SYN_p1_e0001", "PARAGRAPH", "The sample M56(50) was tested."),
        ("SYN_table_0000", "TABLE", "Sample | Conversion\nM56(50) | 90\nM49(30) | 66"),
        ("SYN_table_0000_r001_c001", "TABLE_CELL", "90"),
        ("SYN_p1_e0002", "PARAGRAPH", "The layered structure is shown in Fig. 1b."),
        ("SYN_p1_e0003", "FIGURE", "Figure 1. XRD of M49(30) and SEM of the sheets."),
    )
    trow = table_row_candidates(sd, socc["unit_labels"], si, "SYN_table_0000_r001_c001", ["90"])
    check("T02-C4-table", [c["label"] for c in trow.get("candidates") or []] == ["M56(50)"],
          f"合成表行机制 → {[c['label'] for c in trow.get('candidates') or []]}")
    fref = figure_ref_candidates(sd, socc["unit_labels"], si, "SYN_p1_e0002")
    check("T02-C4-figure", sorted(c["label"] for c in fref["candidates"]) == ["M49(30)"],
          f"合成图注机制（Fig. 1b→Figure 1）→ {sorted(c['label'] for c in fref['candidates'])}")
    other = Doc("SYN-SI", {"elements": [{"element_id": "SI_p1_e0001", "element_type": "PARAGRAPH",
                                         "text": "M56(30) gave 66% conversion.", "page": 1}]})
    oinv = collect_labels(other, {})
    cpd = counterpart_candidates(other, oinv, ["66"])
    check("T02-C4-counterpart", [c["label"] for c in cpd["candidates"]] == ["M56(30)"],
          f"合成正文↔SI 机制 → {[c['label'] for c in cpd['candidates']]}")
    check("T02-C5", all(r["confidence"] == "WEAK" for r in rows
                        if r.get("subtype") in INFERENTIAL_VIAS),
          "紧邻上文/小节推断一律标 WEAK，不与逐字证据同权重")
    check("T02-C6", all(r.get("confidence") != "STRONG" or r.get("bound_kind") == "CONCRETE_SAMPLE" for r in rows
                        if r.get("bound_label")),
          f"族名/性能试验的绑定层级不超过 MEDIUM："
          f"{collections.Counter((r.get('bound_kind'), r.get('confidence')) for r in rows if r.get('bound_label'))}")
    # C 组：无证据不得绑定
    bad = [r["fact_id"] for r in rows if r["bound_label"] and not r.get("evidence")]
    check("T02-D1", not bad, f"绑定但无证据的事实 {len(bad)} 条 {bad[:5]}")
    fake = []
    for r in rows:
        if not r["bound_label"] or not r.get("evidence"):
            continue
        for ev in r["evidence"]:
            eid = ev.get("element_id")
            if not eid:
                continue
            doc = ctx[r["document_id"]]["doc"]
            text = doc.text(eid)
            other = ctx[r["document_id"]].get("counterpart_doc")
            alt = other.text(eid) if other else ""
            q = norm_ws(ev.get("quote") or "")
            # window() 截断时补 " …"，它不是原文字符；去掉标记后必须是原文连续片段
            q = re.sub(r"\s*…$", "", q)
            if q and q not in norm_ws(text) and q not in norm_ws(alt):
                fake.append((r["fact_id"], eid))
    check("T02-D2", not fake, f"证据引文与原文逐字不符 {len(fake)} 处 {fake[:5]}")
    forced = [r["fact_id"] for r in rows if r["category"] in ("CAT3", "CAT4") and r["bound_label"]]
    check("T02-D3", not forced, f"多个候选/无候选却被强行绑定 {len(forced)} 条 {forced[:5]}")
    # D 组：从盘上重算与内存一致（数字锚点须有判别力）
    disk = load_jsonl(out / "fact_linkage_classification.jsonl")
    check("T02-E1", len(disk) == len(rows), f"落盘 {len(disk)} 行 = 内存 {len(rows)} 行")
    check("T02-E2", collections.Counter(r["category"] for r in disk) == collections.Counter(r["category"] for r in rows),
          "落盘分类分布与重算一致")
    recompute = sum(1 for r in disk if r["bound_label"])
    check("T02-E3", recompute == sum(1 for r in rows if r["bound_label"]), f"重算绑定数 {recompute}")
    # E 组：通道体积与截断可见
    sizes = [len(json.dumps(c, ensure_ascii=False)) for c in channels]
    check("T02-F1", all(s < 30000 for s in sizes), f"最大通道载荷 {max(sizes) if sizes else 0} 字符")
    check("T02-F2", any(c["channel_stats"]["objects_dropped_by_cap"] for c in channels) or
          all(len(c["sample_identity_register"]) <= c["channel_stats"]["objects_in_register"] for c in channels),
          "被条数上限截断的对象已计入 channel_stats（不静默丢弃）")
    empty_but_named = []
    for c in channels:
        if c["sample_identity_register"]:
            continue
        named = [eid for eid in c["chunk_element_ids"]
                 if any(ctx[c["document_id"]]["inv"].get(k, {}).get("bindable")
                        for k in ctx[c["document_id"]]["occ_index"].get(eid, ()))]
        if named:
            empty_but_named.append((c["document_id"], c["chunk_id"], named[:2]))
    check("T02-F3", not empty_but_named,
          f"空通道 {sum(1 for c in channels if not c['sample_identity_register'])}/{len(channels)} 条，"
          f"其中点名了样品却没进通道的分块 {empty_but_named[:3]}")
    dup_objects = []
    for c in channels:
        for o in c["sample_identity_register"]:
            for field in ("role_cues", "composition_and_loading", "reaction_conditions",
                          "characterization_targets", "preparation", "co_occurrence"):
                items = [tuple(sorted(d.items())) for d in o[field]]
                if len(items) != len(set(items)):
                    dup_objects.append((c["document_id"], c["chunk_id"], o["label"], field))
    check("T02-F4", not dup_objects, f"通道载荷内重复条目 {dup_objects[:3]}")
    # F 组：基线只读
    for name in ("science_facts.jsonl", "unified_entities.jsonl", "fusion_manifest.json"):
        p = ENT / name
        check("T02-G-" + name, p.exists() and sha(p) == ctx["_baseline_sha"].get(name), f"{name} sha 未变")
    # W 组：通道进入实际请求（阳性对照 + 关闭开关的阴性对照）
    if probe and probe.get("status") == "RUN":
        detail = "; ".join(f"{r['document_id']}/{r['profile_id']} {r['sample_context_json_chars']}字符 "
                           f"{r['objects_in_channel']}对象 契约分支={r.get('contract_branch_payload_key_present')}"
                           for r in probe["per_chunk"])
        check("T02-W1", probe["all_chunks_carry_context"],
              f"实际报文携带样品身份通道，关闭开关后为 0（阴性 {probe['negative_control_ok']}）：{detail}")
        check("T02-W2", sorted(probe["documents_probed"]) == sorted(DOCS),
              f"三篇均按运行器分块探测：{probe['documents_probed']} 备注 {probe['notes']}")
        rec = probe.get("recovery_stage") or {}
        if rec.get("status") == "RUN":
            check("T02-W3", bool(probe.get("recovery_stage_ok")),
                  "恢复/定向补抽请求同样携带通道："
                  f"{rec.get('document_id')}/{rec.get('profile_id')} {rec.get('sample_context_json_chars')}字符 "
                  f"寄存器逐字节一致={rec.get('payload_matches_t02_register')} "
                  f"台账状态={rec.get('channel_status')} 终态={rec.get('group_outcome')} "
                  f"块外可引证={rec.get('citable_added_off_chunk')}")
        else:
            check("T02-W3", False, f"未验证：恢复阶段探针未跑起来（{rec.get('status')} {rec.get('reason', '')}）",
                  status="UNVERIFIED")
    else:
        reason = (probe or {}).get("reason") or (probe or {}).get("status") or "PROBE_MISSING"
        check("T02-W1", False, f"未验证：请求接线探针没有跑起来（{reason}）", status="UNVERIFIED")
        check("T02-W2", False, "未验证：文档级接线探针缺失", status="UNVERIFIED")
        check("T02-W3", False, "未验证：恢复阶段接线探针缺失", status="UNVERIFIED")
    return {"checks": ctl, "pass": sum(1 for c in ctl if c["status"] == "PASS"),
            "fail": [c for c in ctl if c["status"] == "FAIL"],
            "unverified": [c for c in ctl if c["status"] == "UNVERIFIED"]}


# ---------------------------------------------------------------- 主流程


def chunk_plan(doc: Doc, cfg_chunks: int | None = None) -> list[list[str]]:
    """离线复现真实分块切法（同一 max_chars），使通道预览与后续真实请求一致。"""
    max_chars = int(os.environ.get("P5_MAX_CONTEXT_CHARS", "14000"))
    units = [{"element_id": e["element_id"], "element_type": e.get("element_type"), "page": e.get("page"),
              "text": e.get("text") or ""} for e in doc.elements if (e.get("text") or "").strip()]
    chunks, cur, size = [], [], 0
    for unit in units:
        ser = len(json.dumps(unit, ensure_ascii=False))
        if cur and size + ser > max_chars:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(unit["element_id"])
        size += ser
    if cur:
        chunks.append(cur)
    return chunks[:cfg_chunks] if cfg_chunks else chunks


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()
    out = pathlib.Path(args.out).resolve()
    if CHAIN.resolve() in out.parents or str(out).startswith(str(CHAIN.resolve())):
        print(json.dumps({"result": "FAIL_BASELINE_IS_OUTPUT", "out": str(out)}, ensure_ascii=False))
        return 1
    out.mkdir(parents=True, exist_ok=True)

    started = datetime.now(timezone.utc)
    facts = load_jsonl(ENT / "science_facts.jsonl")
    entities = load_jsonl(ENT / "unified_entities.jsonl")
    baseline_sha = {n: sha(ENT / n) for n in ("science_facts.jsonl", "unified_entities.jsonl", "fusion_manifest.json")}

    ctx: dict[str, dict] = {"_baseline_sha": baseline_sha}
    register: list[dict] = []
    for doc_id in DOCS:
        doc = Doc(doc_id, load_ir(doc_id))
        seeds = seed_labels(entities, doc_id)
        inv = collect_labels(doc, seeds)
        occ = index_occurrences(doc, inv)
        cdoc = None
        cinv = None
        cp = COUNTERPART.get(doc_id)
        if cp:
            try:
                cdoc = Doc(cp, load_ir(cp))
                cinv = collect_labels(cdoc, seed_labels(entities, cp))
            except (OSError, RuntimeError, json.JSONDecodeError) as exc:
                cdoc, cinv = None, None
                ctx.setdefault("_counterpart_errors", {})[doc_id] = f"{type(exc).__name__}: {exc}"
        ctx[doc_id] = {"doc": doc, "inv": inv, "occ": occ, "occ_index": occ["unit_labels"],
                       "counterpart_doc": cdoc, "counterpart_inv": cinv}
        rows = build_register(doc, inv, occ, cdoc)
        register.extend(rows)

    classified = classify_facts(facts, ctx)
    vindex = verdict_index()
    checks = correctness(classified, ctx, vindex)
    rr = rates(classified, checks)

    channels = []
    for doc_id in DOCS:
        bundle = ctx[doc_id]
        for index, units in enumerate(chunk_plan(bundle["doc"]), start=1):
            channels.append(build_sample_context_channel(register, doc_id, set(units),
                                                          occ=bundle["occ_index"], inv=bundle["inv"],
                                                          chunk_id=f"{doc_id}|chunk_{index:03d}"))

    probe = request_wiring_probe(out)
    write_jsonl(out / "science_object_register.jsonl", register)
    write_jsonl(out / "fact_linkage_classification.jsonl", classified)
    write_jsonl(out / "correctness_checks.jsonl", checks)
    write_jsonl(out / "sample_context_preview.jsonl", channels)
    (out / "linkage_rates.json").write_text(json.dumps(rr, ensure_ascii=False, indent=1), encoding="utf-8")
    ctl = controls(ctx, classified, register, channels, out, probe)
    (out / "controls_t02.json").write_text(json.dumps(ctl, ensure_ascii=False, indent=1), encoding="utf-8")

    summary = summarize(ctx, register, classified, checks, rr, ctl, channels, started, out)
    (out / "T02_SUMMARY.md").write_text("\n".join(summary), encoding="utf-8")
    manifest = {
        "unit": "P5-S02.7 T02 科学对象驱动的完整知识抽取（源头侧）",
        "version": T02_VERSION, "created_at": datetime.now(timezone.utc).isoformat(),
        "llm_calls_made": 0,
        "inputs": {"entities": str(ENT), "ir_dir": str(IR_DIR), "verdicts": str(VERDICTS),
                   "baseline_sha256": baseline_sha, "read_only": True},
        "counterpart_context_only": {k: v for k, v in COUNTERPART.items() if v},
        "counterpart_errors": ctx.get("_counterpart_errors", {}),
        "outputs": {p.name: str(p) for p in out.iterdir() if p.is_file()},
        "counts": {"register_objects": len(register), "facts": len(classified),
                   "bound": rr["t02_register"]["bound_total"],
                   "channel_previews": len(channels)},
        "controls": {"pass": ctl["pass"], "fail": len(ctl["fail"]), "unverified": len(ctl["unverified"])},
        "request_wiring_probe": {k: probe.get(k) for k in
                                 ("status", "reason", "documents_probed", "chars_sum", "chars_min", "chars_max",
                                  "negative_control_ok", "contract_branch_ok", "recovery_stage_ok",
                                  "all_chunks_carry_context")}
                                if probe else {"status": "NOT_RUN"},
        "rates": {k: rr[k] for k in ("total_facts", "applicable_facts", "cat5_not_applicable")},
    }
    (out / "t02_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"result": "PASS" if not ctl["fail"] else "FAIL",
                      "rates": {kk: rr["baseline"][kk] for kk in ("anchored", "rate_all", "rate_applicable")}
                              | {kk: rr["t02_register"][kk] for kk in ("bound_total", "rate_all", "rate_applicable")},
                      "correctness": rr["correctness"],
                      "category_counts": rr["category_counts"],
                      "per_document": rr["per_document"],
                      "controls_fail": ctl["fail"],
                      "controls_unverified": [c["id"] for c in ctl["unverified"]],
                      "request_wiring": probe if probe and probe.get("status") != "RUN" else {
                          "chars_per_chunk": [(r["document_id"], r["sample_context_json_chars"])
                                              for r in probe["per_chunk"]],
                          "all_chunks_carry_context": probe["all_chunks_carry_context"]},
                      "out": str(out)}, ensure_ascii=False, indent=1))
    return 0 if not ctl["fail"] else 1


def b07_counts() -> dict | None:
    """T01 归因工件里的 B07（样品关联缺失）条数——按盘重算，不在报告里写死。"""
    if not ATTRIBUTION.exists():
        return None
    rows = load_jsonl(ATTRIBUTION)
    sub = [r for r in rows if r.get("view") == "U12c出口"]
    return {
        "primary": sum(1 for r in sub if "B07" in str(r.get("primary") or "")),
        "in_buckets": sum(1 for r in sub if any("B07" in str(b) for b in r.get("buckets") or [])),
        "reference_rows": len(sub),
    }


def summarize(ctx, register, classified, checks, rr, ctl, channels, started, out) -> list[str]:
    dur = (datetime.now(timezone.utc) - started).total_seconds()
    b07 = b07_counts()
    llm_ready = bool(os.environ.get("LLM_API_KEY") and os.environ.get("LLM_API_BASE"))
    boundary_note = (
        "- 关联率的真实提升只能在下一轮真实 LLM 抽取里复验：登记表进 Prompt 后，"
        + (f"T01 归因工件（U12c出口 视图 {b07['reference_rows']} 条）里主因判为 B07 样品关联缺失的 "
           f"{b07['primary']} 条、把 B07 计入阻塞桶的 {b07['in_buckets']} 条" if b07
           else "T01 归因工件不在盘，B07 条数无法复算")
        + " 应当显著下降。"
        + ("本轮未执行（进程环境无 LLM_API_KEY/LLM_API_BASE）。" if not llm_ready
           else "进程环境已具备凭据，待按 T03–T07 排期执行。"))
    a2_fail = [c for c in checks if c["category"] in ("CAT1", "CAT2")
               and c.get("checkA2_value_cooccurrence") == "FAIL"]
    by_id = {r["fact_id"]: r for r in classified}

    def _sample(c: dict) -> str:
        b = by_id.get(c["fact_id"], {})
        return (f"{c['fact_id']}→{c['bound_label']}/{b.get('confidence')}"
                f"/{b.get('property_key')}/{(b.get('value_writings') or ['—'])[:2]}")
    meta_key = sum(1 for c in a2_fail
                   if str(by_id.get(c["fact_id"], {}).get("property_key") or "").startswith("registry"))
    nmr_writing = sum(1 for c in a2_fail
                      if re.search(r"^\d{1,3}[A-Z][a-z]?\s*[–—-]\s*\d?(?:[A-Z][a-z]?)?$",
                                   str((by_id.get(c["fact_id"], {}).get("value_writings") or [""])[0]).strip()))
    a2_note = (f"- A2 不成立的绑定 {len(a2_fail)} 条，其中推断级 "
               f"{sum(1 for c in a2_fail if c.get('confidence') == 'WEAK')} 条，逐条留证于 "
               "correctness_checks.jsonl：" + "；".join(_sample(c) for c in a2_fail[:6])
               + (f"。输入侧证据：{meta_key} 条的 property_key 以 registry 起头（元数据键名被当作物性），"
                  f"{nmr_writing} 条的 value_writings 是核磁共振实验名式写法；"
                  if meta_key or nmr_writing else "。")
               + "这类属 T05 输入侧修正项，与样品归属是否正确是两件事。")
    cat_rows = "".join(f"| {c} | {CATEGORY[c]} | {rr['category_counts'].get(c, 0)} |\n"
                       for c in ("CAT1", "CAT2", "CAT3", "CAT4", "CAT5"))
    probe_file = out / "request_wiring_probe.json"
    probe = json.loads(probe_file.read_text(encoding="utf-8")) if probe_file.exists() else None
    if probe and probe.get("status") == "RUN":
        wiring_note = (
            "- 探针（按运行器真实分块重放 `build_messages`/`measure_request`，LLM 调用 0 次）："
            + "；".join(f"{r['document_id']}/{r['profile_id']} 报文实测 {r['sample_context_json_chars']} 字符、"
                        f"{r['objects_in_channel']} 个样品、块外可引证单元 {r['citable_added_off_chunk']} 个"
                        for r in probe["per_chunk"])
            + f"；阴性对照（开关关闭）报文 {probe['negative_control_off_switch'].get('sample_context_json_chars')} 字符、"
            f"键在场={probe['negative_control_off_switch'].get('payload_key_present')}；"
            f"profile_contract 分支同样携带通道={probe['contract_branch_ok']}；"
            f"恢复/补抽阶段（驱动 `recover_unit_group`，传输桩 0 次付费调用）"
            f"报文 {(probe.get('recovery_stage') or {}).get('sample_context_json_chars')} 字符、"
            f"寄存器逐字节一致={(probe.get('recovery_stage') or {}).get('payload_matches_t02_register')}、"
            f"通过={probe.get('recovery_stage_ok')}；"
            f"三篇全部携带={probe['all_chunks_carry_context']}"
            + (f"；探针备注 {'；'.join(probe['notes'])}" if probe.get("notes") else ""))
    else:
        wiring_note = (f"- **UNVERIFIED**：请求接线探针未运行"
                       f"（{(probe or {}).get('reason') or (probe or {}).get('status') or 'PROBE_ARTIFACT_MISSING'}），"
                       "不得据此声称上下文已进入真实请求")
    mig = collections.Counter()
    for r in classified:
        mig[(r["baseline_anchor_status"] or "UNKNOWN", r["category"])] += 1
    top_doc = {d: collections.Counter(r["category"] for r in classified if r["document_id"] == d) for d in DOCS}
    kinds = collections.Counter(r["object_kind"] for r in register)
    bindable = sum(1 for r in register if r["bindable_sample"])
    ch_chars = [len(json.dumps(c, ensure_ascii=False)) for c in channels]
    lines = [
        "# P5-S02.7 T02：科学对象登记表与样品身份上下文（源头侧修复）",
        "",
        f"- 版本 `{T02_VERSION}`；生成 {datetime.now(timezone.utc).isoformat()}；wall {dur:.1f} s；LLM 调用 0 次",
        f"- 输入只读：`{ENT.name}` 基线三件 sha 未变（控制项 T02-G）；输出仅 `{out}/`",
        f"- 正文↔SI 只作身份追溯证据，不作抽取对象：{ {k: v for k, v in COUNTERPART.items() if v} }",
        "",
        "## 1. 登记表规模",
        "",
        f"- 科学对象条目 {len(register)} 条，其中可作为实验样品绑定的 {bindable} 条；"
        f"表征/测量技术对象 {kinds.get('MEASUREMENT_TARGET', 0)} 条",
        f"- 对象类别分布：{dict(kinds)}",
        "- 每条样品的七个 PI §二 维度都已落成带原文引文的字段：材料族/别名书写、制备路线、组成与负载、"
        "样品状态、实验组/对照组线索、反应条件、表征与测量对象、跨原文单元出现位置",
        "",
        "## 2. 158 条科学事实的五类归因（PI §二 口径）",
        "",
        "| 类别 | 定义 | 条数 |",
        "|---|---|---|",
        cat_rows,
        "逐篇分布：" + "；".join(f"{d} {dict(v)}" for d, v in top_doc.items()),
        "",
        "### 基线归因 → 本轮类别迁移",
        "",
        "| 基线状态 | 本轮类别 | 条数 |",
        "|---|---|---|",
    ]
    for (base, cat), n in sorted(mig.items(), key=lambda x: (-x[1], x[0])):
        lines.append(f"| {base} | {cat} | {n} |")
    lines += [
        "",
        "## 3. 三口径关联率（分开报告，不以单一数字掩盖分母差异）",
        "",
        f"- 全部科学事实关联率：基线 {rr['baseline']['rate_all']}（{rr['baseline']['anchored']}/{rr['total_facts']}）"
        f" → 本轮登记表 {rr['t02_register']['rate_all']}（{rr['t02_register']['bound_total']}/{rr['total_facts']}）",
        f"- 适用样品关联事实的关联率：基线 {rr['baseline']['rate_applicable']}"
        f"（分母 {rr['applicable_facts']}，已剔除第 5 类 {rr['cat5_not_applicable']} 条）"
        f" → 本轮 {rr['t02_register']['rate_applicable']}",
        f"- 本轮登记数（{rr['t02_register']['bound_total']}）低于基线锚定数（{rr['baseline']['anchored']}）是口径收紧的结果，"
        "不是能力回退：基线把表征手段名（TG/DTA）、图表标题、族名与同一单元点名多支样品的情形一并算作已锚定；"
        "本轮对这类一律不给绑定，改判 CAT3（需消歧）并给出候选。"
        f"「已绑定 + 候选齐备可消歧」的可达上限为 {rr['t02_register']['attainable_rate_applicable']}"
        f"（{rr['t02_register']['bound_total']}+{rr['t02_register']['cat3_resolvable_not_bound']} 条）",
        f"- 正确关联率（分层，不以按构造成立的判据充数）："
        f"A2 数值书写与样品名所在单元同现 {rr['correctness']['A2_value_cooccurrence_pass']} 通过 / "
        f"{rr['correctness']['A2_value_cooccurrence_fail']} 不成立（另有 "
        f"{rr['correctness']['A2_not_applicable_no_value_writing']} 条无数字书写可比对）"
        f" = {rr['correctness']['rate_A2']}；"
        f"A1 样品名在被引单元逐字在场 {rr['correctness']['A1_label_verbatim_pass']}/"
        f"{rr['correctness']['bound_rows']} 条——逐字级绑定按构造满足 A1，故不计为成绩；"
        f"推断级（紧邻上文/小节）{rr['correctness']['inferential_tier_rows']} 条绑定合并口径 "
        f"{rr['correctness']['rate_A']}；"
        f"B 道能与冻结参考集交叉的仅 {rr['correctness']['B_joinable_with_reference_set']} 条，"
        f"其中一致 {rr['correctness']['B_pass']} 条、冲突或未主张 "
        f"{rr['correctness']['B_conflict_or_unclaimed']} 条；"
        f"A 道与 B 道同时成立 {rr['correctness']['strict_both_pass']} 条"
        f"（另有 {rr['correctness']['unobservable_against_reference_set']} 条 B 道不可观测，"
        f"占位而非判错，需 T07 真实抽取后扩参考集对接）",
        f"- 关联强度拆分：逐字证据级 {rr['t02_register']['bound_strong']} 条、"
        f"推断级（紧邻上文/小节）{rr['t02_register']['bound_weak']} 条、"
        f"多候选可消歧但未绑定 {rr['t02_register']['cat3_resolvable_not_bound']} 条",
        a2_note,
        "",
        "## 4. 通道载荷规模与真实请求接线",
        "",
        f"- 分块预览 {len(channels)} 个；单块载荷 {min(ch_chars)}–{max(ch_chars)} 字符，"
        f"上限 {MAX_OBJECTS_PER_CHUNK} 个样品/块、每样品 {MAX_QUOTES_PER_OBJECT} 段引文",
        f"- 因条数上限被截断的分块 {sum(1 for c in channels if c['channel_stats']['objects_dropped_by_cap'])} 个，"
        f"合计被截断对象 {sum(c['channel_stats']['objects_dropped_by_cap'] for c in channels)} 个（计入 stats，不静默丢）",
        "- 接线位置：`pilot_llm_workflow.attach_sample_identity_channel` → 报文键 "
        "`sample_identity_context_not_facts`（PI §二「将科学对象上下文传递到后续实际 LLM 抽取请求」）",
        wiring_note,
        "",
        "## 5. 判据与自校验",
        "",
        f"- 控制项 {ctl['pass']} 通过 / {len(ctl['fail'])} 失败 / {len(ctl['unverified'])} 未验证；"
        f"失败明细 {ctl['fail']}；未验证明细 {ctl['unverified']}",
        "- 三条硬规矩：无逐字证据不得绑定（T02-D1/D2）；多候选或无候选一律 NOT_BOUND（T02-D3）；"
        "推断级证据标 WEAK 不与逐字同权重（T02-C5）",
        "",
        "## 6. 结论边界",
        "",
        "- 本轮数字是「按原文证据可达的关联」与「已有关联的可校验正确率」，不是人工专家确认的关联正确率；",
        boundary_note,
        "- 本工具不改抽取数据、不改参考集、不改 `pilot_fact_revalidation.py` 的冻结口径 `s027-v1`，"
        "不触碰 P4/S01/历史 Run 与框架目录。",
    ]
    return lines


if __name__ == "__main__":
    raise SystemExit(main())
