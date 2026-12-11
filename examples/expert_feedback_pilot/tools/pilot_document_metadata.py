"""P5-S02.6 FINAL T02 — 单篇文献元数据与分类标签

为什么不用 LLM：这 12 个元数据字段和 16 个分类维度都能在 IR 原文里用可复算规则定位到具体元素，
交给模型只会让"证据"变成"模型的转述"。因此本工具纯离线：每个非空值都必须带 IR 元素级
source_anchor（element_id/page/locator/verbatim quote），每条词表或规则标签都必须能在被引用的
元素原文里逐字找回——写完之后重新从盘上读 IR 复验一遍，命中不了就 FAIL。

三条纪律：
  * 缺失留空 + 原因码，绝不编造（PI §3）；
  * 附件（supplementary_material）的出版级元数据继承自父文献并显式标注继承来源，不重复计为一篇出版物；
  * 优先绑定专家概念 ID（domain registry），映射不上时保留原文标签并标 UNMAPPED_CANDIDATE，不猜别名。

写入范围只有 output_s026/metadata/；IR、出口、历史 run 全部只读。
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import pathlib
import re
import sys
from datetime import datetime, timezone

TOOLS = pathlib.Path(__file__).resolve().parent
PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or TOOLS.parents[0])
REPO = TOOLS.parents[2]   # 仓库根：docs/expert_feedback 在这里
CHAIN = pathlib.Path(os.environ.get("P5_CHAIN_DIR") or PILOT / "output_s026")
SRC = pathlib.Path(os.environ.get("P5_T02_SOURCE_DIR") or PILOT / "output_s026_u11e")
OUT = pathlib.Path(os.environ.get("P5_T02_OUT_DIR") or CHAIN / "metadata")
EXIT_DIR = pathlib.Path(os.environ.get("P5_FINAL_KNOWLEDGE_DIR") or CHAIN / "final_knowledge")
REGISTRY = REPO / "docs/expert_feedback/normalized/domain_registry_candidate_v0_2.jsonl"
CURRENT_YEAR = datetime.now(timezone.utc).year

# 哪些 registry 家族能当文档级分类词表：*_metric / *_field / mechanism_board 是"参数名/表头"，
# 拿它们打标签会把字段名当成研究对象，所以排除。
TAG_FAMILIES = {
    "catalyst_type": "material_or_catalyst_class",
    "catalyst_type_group": "material_or_catalyst_class",
    "support": "material_or_catalyst_class",
    "support_group": "material_or_catalyst_class",
    "preparation_technique": "preparation_method",
    "characterization_technique": "characterization_modality",
    "property_category": "property_domain",
}

# 规则维度：registry 里没有受控词表的部分。每条 (标签, 正则)，命中的原文片段即证据。
RULE_DIMENSIONS = {
    "framework_type": [("MWW", r"\bMWW\b"), ("MCM-22", r"MCM-\s*22"), ("MCM-56", r"MCM-\s*56"),
                       ("MCM-41", r"MCM-\s*41"), ("ITQ-2", r"ITQ-\s*2"), ("BEA / Zeolite Beta", r"\bBEA\b|Beta\s+zeolite"),
                       ("FAU / Zeolite Y", r"\bFAU\b|Zeolite\s+Y"), ("MFI / ZSM-5", r"\bMFI\b|ZSM-5")],
    "layer_or_dimensionality": [("Layered / delaminated silicate",
                                 r"layered\s+(?:zeolite|silicate|mcm)|delaminat|exfoliat|layer\s+structure")],
    "reaction_type": [("Hydrogenation", r"hydrogenat(?!olys)"), ("Hydrogenolysis", r"hydrogenolys"),
                      ("C–O bond hydrogenolysis", r"C[-–— ]O\s+(?:bond\s+)?hydrogenolys"),
                      ("Methanol-to-olefins", r"methanol[-\s]to[-\s](?:olefins|hydrocarbons)|\bMTO\b|\bMTA\b"),
                      ("CO2 hydrogenation", r"CO2\s+hydrogenat"), ("Ammonia decomposition", r"ammonia\s+decomposi"),
                      ("Fischer-Tropsch", r"fischer[-\s]tropsch"), ("Hydrogen spillover", r"hydrogen\s+spillover"),
                      ("Transfer hydrogenation", r"transfer\s+hydrogenat"),
                      ("Hydrotreatment / hydrodesulfurization", r"hydrodesulfuri|hydrotreat")],
    "reactant_or_feedstock": [("Aromatic ring compound", r"\bbenzen|\btoluen|aromatic"),
                              ("Carbonyl compound", r"\baldehyde|\bketone|acetone|cyclohexanone|furfural"),
                              ("Ester", r"\bester\b|esteri"), ("Ether / lignin-derived", r"\bether|lignin|guaiacol|anisole"),
                              ("Carbon monoxide / dioxide", r"\bCO2?\b"), ("Methanol", r"methanol"),
                              ("Molecular hydrogen", r"\bH2\b|hydrogen\s+gas"),
                              ("Cyclohexylamine (structure-directing)", r"cyclohexylamine")],
    "product_class": [("Cycloalkane / saturated ring", r"cyclohexane|methylcyclohexane"),
                      ("Light olefins", r"light\s+olefin|\bethy(?:l|ene)lene\b|\bpropylene\b"),
                      ("Aromatics", r"aromatics?\b"), ("Liquid hydrocarbons", r"liquid\s+hydrocarbon")],
    "performance_metric_focus": [("Conversion", r"\bconversion\b"), ("Selectivity", r"\bselectiv"),
                                 ("Yield", r"\byield\b"), ("Turnover frequency", r"turnover\s+frequency|\bTOF\b"),
                                 ("Stability / lifetime", r"stabilit|time[-\s]on[-\s]stream|aging|recycl|reus|durab"),
                                 ("Activity", r"\bactivity\b")],
    "condition_regime": [("High temperature", r"\d{2,4}\s*(?:°\s*C|K)\b"),
                         ("Elevated pressure", r"\b\d+(?:\.\d+)?\s*(?:MPa|kPa|bar|atm)\b"),
                         ("Ambient / atmospheric pressure", r"atmospheric\s+pressure|ambient\s+pressure|\b1\s*atm\b"),
                         ("Water / aqueous involvement", r"\bwater\b|aqueous|H2O"),
                         ("In situ / operando", r"in\s?situ|operando")],
    "characterized_property": [("Crystal phase / structure", r"crystallin|diffraction|\bXRD\b"),
                               ("Texture / porosity", r"surface\s+area|\bBET\b|pore\s+volume|poros|S\s_BET"),
                               ("Acidity / basicity", r"acidity|acid\s+site|NH3[-\s]TPD|Py[-\s]IR|basicity"),
                               ("Redox state", r"H2[-\s]TPR|\bXPS\b|redox|XANES|reducib"),
                               ("Morphology / particle size", r"\bTEM\b|\bSEM\b|morpholog|particle\s+size|HRTEM"),
                               ("Chemical composition", r"\bICP\b|elemental\s+analysis|chemical\s+composition|\bEDS\b|\bXRF\b"),
                               ("Oxidation state of metal", r"Ni\s*0|Ni2\+|Pd2\+|oxidis|oxidiz|valence\s+state")],
    "study_scale_or_context": [("Batch / autoclave", r"\bbatch\b|autoclave|laboratory\s+scale"),
                               ("Flow / fixed bed", r"fixed[-\s]bed|flow(?:ing)?|continuous"),
                               ("Industrial relevance claim", r"\bindustrial\b|commercial|practical\s+use"),
                               ("Computational / DFT", r"\bDFT\b|density\s+functional|simulation")],
    "document_sections_present": [("Figure", r"\bFig(?:ure)?\.?\s*\d"), ("Table", r"\bTable\s*\d"),
                                  ("Scheme", r"\bScheme\s*\d"), ("Equation", r"\bEq(?:uation)?\.?\s*\d"),
                                  ("Supporting Information statement", r"supporting\s+information|supplementary\s+information|\bESI\b")],
    # 以下维度补齐 PI 要求的 ≥16 分类维度；每条命中的原文片段就是证据。
    "active_phase_or_species": [("Active phase / species", r"\bactive\s+(?:phase|species|site)s?\b"),
                                ("Metallic / reduced metal state",
                                 r"metal(?:lic)?\s+(?:site|atom|phase|nanoparticle|oxide|sulfide|surface)|\bNi\s*0\b|\bPd\s*0\b"),
                                ("Nanoparticle / cluster", r"nanoparticle|nanocluster|\bcluster\b"),
                                ("Single-atom / isolated site", r"single[-\s]atom|isolated\s+(?:site|species)")],
    "promoter_or_modifier": [("Promoter", r"\bpromot(?:er|e|ed|ing)\b"), ("Dopant / doping", r"\bdop(?:e|ed|ing|ant)\b"),
                             ("Modifier", r"\bmodif(?:y|ied|ier|ication)\b"), ("Guest species / occluded", r"\bguest\b|\bocclu")],
    "defect_or_interface_engineering": [("Defect / vacancy", r"\bdefect\b|\boxygen\s+vacanc|\bvacanc"),
                                        ("Interface / boundary", r"\binterface\b|interfac|phase\s+boundary|\bboundary\b"),
                                        ("Heterostructure / composite", r"heterostructure|composite|\bhybrid\b")],
    "acid_site_type": [("Brønsted acid site", r"Br[oø]nsted"), ("Lewis acid site", r"\bLewis\b"),
                       ("Acidity / basicity measurement", r"NH3[-\s]TPD|Py[-\s]IR|\bTPD\b|acidity|basicity")],
    "stability_and_reuse_testing": [("Recycling / reuse test", r"recycl|reus(?:e|ed|ing)|regenerat"),
                                    ("Deactivation / coking", r"deactivat|\bcok(?:e|ing)\b"),
                                    ("Sintering / leaching", r"sinter|leach|aggregat"),
                                    ("Time-on-stream / long-term run", r"time[-\s]on[-\s]stream|long[-\s]term\s+(?:test|run|operat|stabilit)")],
    "comparison_or_baseline_strategy": [("Benchmark / comparison", r"compared|comparison|benchmark|reference\s+(?:sample|catalyst)"),
                                        ("Blank / control test", r"blank\s+test|control\s+(?:sample|experiment)|without\s+the\s+catalyst|no\s+catalyst"),
                                        ("Pristine / untreated reference", r"pristine|untreated|as[-\s]synthesized|parent\s+sample")],
    "target_application": [("Fuel / transportation", r"\bdiesel\b|gasoline|\bfuel\b|transportation"),
                           ("Biomass conversion", r"biomass|lignocellul"),
                           ("Chemicals / synthesis", r"fine\s+chemical|chemical\s+synthes|pharmaceut|intermediate"),
                           ("Environmental", r"pollutant|emission|wastewater|remediat|\bCO2\s+captur"),
                           ("Energy", r"energy\s+(?:storage|carrier|conversion)|hydrogen\s+carrier|fuel\s+cell")],
    "solvent_or_medium": [("Water / aqueous", r"\bwater\b|aqueous|\bH2O\b"), ("Alcohol", r"methanol|ethanol|isopropanol|\balcohol\b"),
                          ("Organic solvent", r"\bTHF\b|toluene|acetonitrile|dichloromethane|\bDCM\b|\bsolvent\b"),
                          ("Neat / solvent-free", r"solvent[-\s]free|\bneat\b|without\s+solvent"),
                          ("Gas-phase feed", r"gas[-\s]phase|vapou?r(?:-\s)phase|\bfeed\s+gas\b")],
    "synthesis_route_class": [("Hydrothermal / solvothermal", r"hydrothermal|solvothermal"),
                              ("Sol-gel", r"sol[-\s]gel"), ("Impregnation / incipient", r"impregnat"),
                              ("Calcination / thermal treatment", r"calcinat|calcine|thermal\s+treat|\banneal"),
                              ("Ion exchange", r"ion\s+exchange"), ("Co-precipitation", r"co[-\s]?precipit"),
                              ("Combustion / spray", r"combustion\s+synthes|spray\s+(?:pyrol|dri)|flame\s+pyrol"),
                              ("Deposition (CVD/ALD)", r"\bCVD\b|chemical\s+vapou?r\s+deposition|\bALD\b|atomic\s+layer\s+deposition")],
    "pore_architecture": [("Hierarchical porosity", r"hierarch"), ("Mesoporous", r"mesopor"),
                          ("Microporous", r"micopor|\bmicropor"),
                          ("Pore-size distribution / diffusion", r"pore\s+size|pore[-\s]volume|diffusion\s+(?:path|limitation)|mass\s+transfer")],
    "catalyst_form_or_morphology": [("Powder", r"\bpowder\b"), ("Pellet / extrudate / bead", r"pellet|extrudat|\bbead"),
                                    ("Nanosheet / flake", r"nanosheet|nanoflake|\bflake|ultrathin\s+sheet"),
                                    ("Film / membrane / monolith", r"\bfilm\b|membrane|monolith|washcoat"),
                                    ("Sphere / hollow", r"\bsphere|hollow|\bmicrospher"),
                                    ("Crystal size / morphology control", r"crystal\s+size|crystal\s+habit|\bmorpholog")],
}

# 派生内容标签：只能来自已抽取知识，故 stage=after_extraction
DERIVED_DIMS = {
    "has_quantitative_data": ("QuantityRecord", "Measurement"),
    "has_reaction_performance_data": ("PerformanceTest", "PropertyObservation"),
    "has_author_interpretation": ("Claim", "Evidence"),
}

# 文档出处维度：依据是预处理清单，不是正文，故 source 单独标注，回盘复验不查 IR。
MANIFEST_DIMS = ("document_venue_type", "attachment_relationship")

MIN_EVIDENCED_DIMENSIONS = 16   # PI §3：每篇至少 16 个分类维度，且每维都要有落盘依据

DECLARED_DIMENSIONS = sorted(set(TAG_FAMILIES.values()) | set(RULE_DIMENSIONS)
                             | {"derived_content"} | set(MANIFEST_DIMS))

PERSON_TOKEN = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z])?\s+[A-Z][a-z]+\b")
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s’\"'<>(),;]+)")
YEAR_CTX = re.compile(r"(Received|Accepted|Published|Revised|Copyright|©)[^\n]{0,40}?((?:19|20)\d{2})")
PATENT_NO = re.compile(r"\b((?:CN|US|EP|WO|JP)\s?\d{7,}(?:\s*[AB][12])?)\b")
PATENT_FIELD = re.compile(r"(申请号|申请日|公开号|公开日|申请人|专利权人|Application\s+No|Publication\s+(?:No|Date)|Applicant|Assignee|Patent\s+Number)", re.I)
KEYWORDS_RE = re.compile(r"(?im)^\s*(Keywords?|关键词|Key\s+(?:words|Concepts))\s*[:：]?\s*(.{5,400})")
ABSTRACT_RE = re.compile(r"(?m)^\s*(ABSTRACT|Abstract|摘要)\s*[:：]?\s*")
JOURNAL_HINT = re.compile(r"\b(Journal\s+of|Angew\.?\s*Chem|Nature\s+\w+|Science|ACS\s+Catal|Catal\.\s*(?:Sci|Today|Commun)"
                          r"|Chem\.\s*(?:Eng|Commun|Mater|J)|Advanced\s+(?:Energy|Functional|Materials)"
                          r"|Energy\s+&?\s*Environmental|ChemCatChem|Chemistry\s+of|Microporous\s+and\s+Mesoporous)\b")


def sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def norm_ws(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def anchor_of(el: dict, quote=None) -> dict:
    a = el.get("source_anchor") or {}
    full = norm_ws(el.get("text") if quote is None else quote)
    return {"element_id": el["element_id"], "element_type": el.get("element_type"), "page": el.get("page"),
            "locator": a.get("locator"), "quote": full[:400],
            "quote_truncated": len(full) > 400, "document_id": str(el["element_id"]).rsplit("_p", 1)[0]}


def field(value, derivation, evidence=None, reason=None, note=None):
    """统一字段外壳：空值必须带 missing_reason，静默缺失不允许。"""
    empty = value in (None, "", [], {})
    return {"value": "" if value is None else value, "derivation": derivation, "evidence": evidence or [],
            "missing_reason": reason if empty else None, "note": note}


def journal_name(text: str, start: int) -> str:
    """从触发词起沿原文右扩，遇卷期/年份/分隔符即止；只裁标点，不展开缩写。"""
    seg = text[start:start + 70]
    seg = re.split(r"(?:(?<=[\s.])|^)\s*(?:19|20)\d{2}\b|[|;]|\b(?:received|accepted|published|cite this|doi)\b",
                   seg, flags=re.I)[0]
    return norm_ws(seg).rstrip(" .,-–—/")


def split_keywords(line: str) -> tuple[list[str], str]:
    """关键词切分口径：分号/顿号优先；逗号切分须排除化学命名里的数字。"""
    parts = [norm_ws(x) for x in re.split(r"[;、\n]", line) if norm_ws(x)]
    if len(parts) >= 2:
        return parts[:20], "semicolon_delimiter"
    cand = [norm_ws(x) for x in line.split(",") if norm_ws(x)]
    if len(cand) >= 2 and not any(re.match(r"^\d+$|^\d+[-\s]", c) for c in cand):
        return cand[:20], "comma_delimiter"
    return [norm_ws(line)], "DELIMITER_AMBIGUOUS_LINE_KEPT_VERBATIM"


def metadata_from_ir(doc_id: str, ir: dict, role: str) -> dict:
    els = ir.get("elements") or []
    page1 = [e for e in els if e.get("page") == 1] or els[:25]
    texts = [norm_ws(e.get("text")) for e in page1]
    out: dict[str, dict] = {}

    title = None
    for el, t in zip(page1, texts):
        if not t or len(t.split()) < 5 or len(t) > 320:
            continue
        if len(PERSON_TOKEN.findall(t)) >= 2 and "," in t:
            continue
        if re.search(r"(?i)\b(doi|received|accepted|copyright|journal|abstract|https?|keyword)\b|^\d", t):
            continue
        title = (el, t)
        break
    out["title"] = field(norm_ws(title[1]), "rule:first_page_title_candidate", [anchor_of(title[0])]) \
        if title else field("", "rule:first_page_title_candidate", reason="TITLE_PATTERN_NOT_FOUND")

    authors, aev = [], []
    start = page1.index(title[0]) + 1 if title else 0
    for el in page1[start:start + 6]:
        t = norm_ws(el.get("text"))
        names = PERSON_TOKEN.findall(t)
        if len(names) >= 2 and (re.search(r"[*,†‡§¶]", t) or t.count(",") >= 2) and len(t) < 400:
            authors = [norm_ws(re.sub(r"[*,†‡§¶].*$", "", n)) for n in names]
            aev = [anchor_of(el)]
            break
    out["authors"] = field(authors, "rule:author_line_after_title", aev, reason="AUTHOR_LINE_NOT_FOUND")

    doi, note = None, None
    for el in page1:
        t = norm_ws(el.get("text"))
        m = DOI_RE.search(t)
        if not m:
            continue
        esi_context = re.search(r"(?i)(available\.?\s*see|see\s+(?:the\s+)?doi|supplementary\s+information"
                                r"|supporting\s+information|\bESI\b)", t)
        if not esi_context:
            doi = (el, m.group(1))
            note = None
            break
        if doi is None:
            doi = (el, m.group(1))
            note = ("首页可见的 DOI 只出现在补充材料/“See DOI”语境中，归属证据不专一，按 AMBIGUOUS 对待："
                    "值取自原文，但该元素不能独立证明它是本文 DOI。")
    out["doi"] = field(doi[1] if doi else "", "rule:doi_pattern_first_page",
                       [anchor_of(doi[0])] if doi else [], reason="DOI_PATTERN_NOT_FOUND", note=note)
    out["doi_ambiguity"] = field("AMBIGUOUS" if (doi and note) else "UNAMBIGUOUS" if doi else "ABSENT",
                                 "rule:doi_context_check", [{"context_note": note}] if note else [])

    years, yev = [], []
    for el in els[:40]:
        t = norm_ws(el.get("text"))
        for m in YEAR_CTX.finditer(t):
            y = int(m.group(2))
            if 1990 <= y <= CURRENT_YEAR and y not in years:
                years.append(y)
                yev.append(anchor_of(el, t[max(0, m.start() - 10):m.end() + 5]))
    out["publication_year"] = field(max(years) if years else "", "rule:received_accepted_published_year",
                                    yev[:4], reason="YEAR_CONTEXT_NOT_FOUND")

    src_hit = None
    for el in page1 + els[-8:]:
        t = norm_ws(el.get("text"))
        m = JOURNAL_HINT.search(t)
        if m and len(t) < 300:
            src_hit = (el, journal_name(t, m.start()))
            break
    out["publication_source"] = field(src_hit[1] if src_hit else "", "rule:journal_name_span_from_header_line",
                                      [anchor_of(src_hit[0], src_hit[1])] if src_hit else [],
                                      reason="JOURNAL_NAME_PATTERN_NOT_FOUND",
                                      note="取首页出版载体行的原文片段，遇卷期/年份/分隔符即止；缩写写法不展开为全称。")

    abstract = None
    for el in page1 + [e for e in els if e.get("page") == 2][:6]:
        t = norm_ws(el.get("text"))
        m = ABSTRACT_RE.search(t)
        if m and len(t) - m.end() > 80:
            abstract = (el, t[m.end():][:1500])
            break
    out["abstract"] = field(abstract[1] if abstract else "", "rule:ABSTRACT_marker",
                            [anchor_of(abstract[0])] if abstract else [], reason="ABSTRACT_MARKER_NOT_FOUND")

    kw = None
    for el in page1 + [e for e in els if e.get("page") == 2][:6]:
        t = norm_ws(el.get("text"))
        m = KEYWORDS_RE.search(t)
        if m:
            parts, basis = split_keywords(m.group(2))
            kw = (el, parts, basis, norm_ws(m.group(2)))
            break
    out["author_keywords"] = field(
        kw[1] if kw else [], f"rule:Keywords_marker_line:{kw[2] if kw else 'none'}",
        [anchor_of(kw[0], kw[3])] if kw else [],
        reason="AUTHOR_KEYWORDS_NOT_REPORTED",
        note=("分隔符不可靠（逗号属化学命名内部），故整行逐字保留为一条，未强行切分。"
              if kw and kw[2] == "DELIMITER_AMBIGUOUS_LINE_KEPT_VERBATIM" else None))

    pat_no = pat_field = None
    for el in page1:
        t = norm_ws(el.get("text"))
        if pat_no is None and PATENT_NO.search(t):
            pat_no = (el, PATENT_NO.search(t).group(1))
        if pat_field is None and PATENT_FIELD.search(t):
            pat_field = (el, PATENT_FIELD.search(t).group(1))
    out["patent_number"] = field(pat_no[1] if pat_no else "", "rule:patent_number_pattern",
                                 [anchor_of(pat_no[0])] if pat_no else [], reason="NO_PATENT_NUMBER_PATTERN")
    out["patent_applicant"] = field("", "rule:patent_applicant_label", [], reason="NO_PATENT_APPLICANT_LABEL")
    out["patent_publication_date"] = field("", "rule:patent_publication_date_label", [],
                                           reason="NO_PATENT_PUBLICATION_DATE_LABEL")
    out["patent_field_label_present"] = field(pat_field[1] if pat_field else "", "rule:patent_field_label",
                                              [anchor_of(pat_field[0])] if pat_field else [],
                                              reason="PATENT_FIELD_LABEL_NOT_FOUND")
    is_patent = bool(pat_no)
    out["document_type"] = field("patent" if is_patent else
                                 ("supplementary_information" if "supplement" in str(role) else "main_article_body"),
                                 "preprocessing_manifest.role+patent_pattern",
                                 [{"role": role, "patent_number_pattern_hit": bool(pat_no)}])
    out["file_type"] = field(ir.get("source_format") or "pdf", "document_ir.source_format",
                             [{"source_file": ir.get("source_file"), "parser": ir.get("parser"),
                               "source_sha256": ir.get("source_sha256")}])
    out["document_id"] = field(doc_id, "preprocessing_manifest.document_id", [{"document_id": doc_id}])
    return out


INHERITED_KEYS = ("title", "doi", "authors", "publication_year", "publication_source", "author_keywords",
                  "patent_number", "patent_applicant", "patent_publication_date")

LABEL_MIN_LEN = 4


def build_alias_index(rows: list[dict]) -> dict[str, list[tuple[str, dict]]]:
    """family → [(alias, term)]. 短小写别名（'in'、'on'）与 1–3 字母缩写不进词表，否则标签被虚词打爆。"""
    index = collections.defaultdict(list)
    for term in rows:
        family = term.get("registry_family")
        if family not in TAG_FAMILIES:
            continue
        labels = [a.get("value") for a in term.get("aliases") or [] if isinstance(a.get("value"), str)]
        cl = term.get("canonical_label") or {}
        labels += [cl.get("en"), cl.get("zh")]
        for label in dict.fromkeys(x.strip() for x in labels if isinstance(x, str) and x.strip()):
            if label.isascii() and (len(label) < LABEL_MIN_LEN or re.fullmatch(r"[A-Za-z0-9\-/.]+", label)
                                    and not label.isupper() and len(label) < 5):
                continue
            index[family].append((label, term))
    return index


def match_pattern(label: str) -> str:
    return rf"(?<![A-Za-z0-9]){re.escape(label)}(?![A-Za-z0-9])" if label.isascii() else re.escape(label)


def whole_word(text: str, m) -> str:
    """把正则命中扩到原文中的完整词形。

    词干型规则（hydrogenat）命中 "hydrogenation" 时 group(0) 只是半截词，
    逐字复验按词边界检查就会假 FAIL；表面形式必须是原文里真实出现的整词。
    """
    s, e = m.start(), m.end()
    while s > 0 and text[s - 1].isalnum():
        s -= 1
    while e < len(text) and text[e].isalnum():
        e += 1
    return text[s:e]


def scan_tags(doc_id: str, els: list[dict], index: dict) -> list[dict]:
    """词表标签 + 规则标签；控制词表名与原文表面形式分开保存，回盘复验只验表面形式。"""
    hits: dict[tuple[str, str], dict] = {}

    def add(dim: str, label: str, term: dict | None, basis: str, el: dict, window: str, surface: str):
        key = (dim, label)
        row = hits.get(key)
        if row is None:
            cl = (term or {}).get("canonical_label") or {}
            row = hits[key] = {"document_id": doc_id, "dimension": dim, "raw_label": label,
                               "controlled_label": label,
                               "canonical_label": cl.get("en") or cl.get("zh") or label,
                               "surface_forms": [],
                               "expert_concept_id": (f"{term['registry_id']}:{term['term_id']}" if term else None),
                               "mapping_status": "MAPPED_TO_EXISTING_TERM" if term else "UNMAPPED_CANDIDATE",
                               "registry_version": (term or {}).get("registry_version"),
                               "classification_basis": basis, "source": "document_ir_element",
                               "stage": "before_extraction", "mention_count": 0, "evidence": []}
        row["mention_count"] += 1
        if surface not in row["surface_forms"] and len(row["surface_forms"]) < 8:
            row["surface_forms"].append(surface)
        if len(row["evidence"]) < 5:
            ev = anchor_of(el)
            ev["matched_surface"] = surface
            ev["matched_window"] = norm_ws(window)[:200]
            row["evidence"].append(ev)

    for el in els:
        text = norm_ws(el.get("text"))
        if not text:
            continue
        for family, entries in index.items():
            for label, term in entries:
                m = re.search(match_pattern(label), text, flags=re.I if label.isascii() else 0)
                if m:
                    add(TAG_FAMILIES[family], label, term, "expert_registry_alias_or_label", el,
                        text[max(0, m.start() - 40):m.end() + 40], whole_word(text, m))
        for dim, entries in RULE_DIMENSIONS.items():
            for label, pattern in entries:
                m = re.search(pattern, text, flags=re.I)
                if m:
                    add(dim, label, None, f"local_rule:{pattern}", el,
                        text[max(0, m.start() - 40):m.end() + 40], whole_word(text, m))
    return list(hits.values())


def derived_tags(doc_id: str, exit_rows: list[dict], unresolved: int) -> list[dict]:
    types = collections.Counter(r["record_type"] for r in exit_rows)
    rows = [{"document_id": doc_id, "dimension": "derived_content", "raw_label": dim,
             "canonical_label": dim, "expert_concept_id": None, "mapping_status": "NOT_APPLICABLE",
             "classification_basis": "exit_record_type_count:"
                                     + ",".join(f"{t}={types.get(t, 0)}" for t in accepted),
             "source": "final_knowledge/records.jsonl", "stage": "after_extraction",
             "mention_count": sum(types.get(t, 0) for t in accepted),
             "evidence": [{"document_id": doc_id, "record_types": {t: types.get(t, 0) for t in accepted}}]}
            for dim, accepted in DERIVED_DIMS.items()]
    rows += [
        # 管线知识缺口 ≠ 作者声明的研究局限；两者分开命名，H 表才不会被误读成"论文局限"。
        {"document_id": doc_id, "dimension": "derived_content", "raw_label": "has_pipeline_knowledge_gap",
         "canonical_label": "pipeline_knowledge_gap", "expert_concept_id": None, "mapping_status": "NOT_APPLICABLE",
         "classification_basis": f"unresolved_rows={unresolved}", "source": "final_knowledge/unresolved.jsonl",
         "stage": "after_extraction", "mention_count": unresolved,
         "evidence": [{"document_id": doc_id, "unresolved_rows": unresolved}]},
        {"document_id": doc_id, "dimension": "derived_content", "raw_label": "has_duplicate_entity_candidates",
         "canonical_label": "duplicate_entity_candidates", "expert_concept_id": None, "mapping_status": "NOT_APPLICABLE",
         "classification_basis": "catalyst_sample_surface_form_duplicates", "source": "final_knowledge/records.jsonl",
         "stage": "after_extraction", "mention_count": 0, "evidence": [{"document_id": doc_id}]},
    ]
    return rows


def manifest_tags(doc_id: str, entry: dict, meta: dict) -> list[dict]:
    """出处维度标签：依据 preprocessing_manifest，不是正文，故不参与 IR 回盘复验。"""
    role = str(entry.get("role") or "")
    parent = entry.get("parent_document_id")
    doc_type = (meta.get("document_type") or {}).get("value") or ""

    def row(dim, label, basis, ev):
        return {"document_id": doc_id, "dimension": dim, "raw_label": label,
                "controlled_label": label, "canonical_label": label, "surface_forms": [],
                "expert_concept_id": None, "mapping_status": "NOT_APPLICABLE",
                "classification_basis": basis, "source": "preprocessing_manifest",
                "stage": "before_extraction", "mention_count": 1, "evidence": [ev]}

    return [
        row("document_venue_type", doc_type or role or "unknown",
            f"preprocessing_manifest.role={role or 'N/A'};document_type={doc_type or 'N/A'}",
            {"document_id": doc_id, "role": role, "document_type": doc_type,
             "file_type": (meta.get("file_type") or {}).get("value")}),
        row("attachment_relationship", "child_of_" + str(parent) if parent else "standalone_document",
            f"preprocessing_manifest.parent_document_id={parent or 'N/A'}",
            {"document_id": doc_id, "parent_document_id": parent,
             "counts_as_independent_publication":
                 (meta.get("counts_as_independent_publication") or {}).get("value")}),
    ]


META_VERBATIM_FIELDS = ("title", "authors", "doi", "publication_source", "abstract",
                        "author_keywords", "patent_number")


def verify_metadata_against_ir(meta: dict, irs: list[dict]) -> list[str]:
    """元数据回盘复验：字段值必须逐字出现在所引元素原文里。

    irs 含本文 IR 与（附件情形下的）父文献 IR，因为继承字段的证据指向父文献元素。
    """
    by_id = {}
    for ir in irs:
        for e in (ir.get("elements") or []):
            by_id[e["element_id"]] = norm_ws(e.get("text")).lower()
    failures = []
    for key in META_VERBATIM_FIELDS:
        f = meta.get(key) or {}
        val = f.get("value")
        if val in (None, "", [], {}):
            continue
        items = val if isinstance(val, list) else [val]
        for it in items:
            needle = norm_ws(it).lower()
            if not needle:
                continue
            if not any(needle in by_id.get(ev.get("element_id"), "\x00") for ev in (f.get("evidence") or [])):
                failures.append(f"{key} -> '{str(it)[:60]}' 在所引元素原文里找不到逐字对应 "
                                f"{[ev.get('element_id') for ev in (f.get('evidence') or [])]}")
    return failures


def verify_tags_against_ir(tags: list[dict], ir: dict) -> list[str]:
    """回盘复验：验的是证据条目自己的逐字表面形式，不是受控标签。

    受控标签可能是本地规则自拟的展示名（如 "Molecular hydrogen"），IR 原文里出现的
    是表面形式（"H2"）；用标签去原文找字面量会造出假 FAIL，掩盖真正的假证据。
    """
    by_id = {e["element_id"]: norm_ws(e.get("text")) for e in (ir.get("elements") or [])}
    failures = []
    for row in tags:
        if row["source"] != "document_ir_element":
            continue
        fallback = row.get("surface_forms") or []
        for ev in row["evidence"]:
            surface = ev.get("matched_surface") or (fallback[0] if fallback else row["raw_label"])
            text = by_id.get(ev["element_id"])
            if text is None:
                failures.append(f"{row['dimension']}:{row['raw_label']} -> 元素不存在 {ev['element_id']}")
            elif not re.search(match_pattern(surface), text, flags=re.I if surface.isascii() else 0):
                failures.append(f"{row['dimension']}:{row['raw_label']} -> 元素原文找不到表面形式 "
                                f"'{surface}' {ev['element_id']}")
    return failures


def selftest() -> None:
    """尺子自检：正样本必须放过，注入的错误必须被抓住。"""
    ir = {"elements": [{"element_id": "X_p1_e0000", "element_type": "PARAGRAPH", "page": 1,
                        "text": "The sample MCM-56 was calcined.", "source_anchor": {"locator": "page:1"}}]}
    good = [{"dimension": "framework_type", "raw_label": "MCM-56", "source": "document_ir_element",
             "surface_forms": ["MCM-56"],
             "evidence": [{"element_id": "X_p1_e0000", "matched_surface": "MCM-56"}]}]
    assert not verify_tags_against_ir(good, ir), verify_tags_against_ir(good, ir)
    # 受控标签是展示名、原文只有表面形式：尺子不得因此误报
    label_differs = [{"dimension": "reactant_or_feedstock", "raw_label": "Molecular hydrogen",
                      "source": "document_ir_element", "surface_forms": ["H2"],
                      "evidence": [{"element_id": "X_p1_e0000", "matched_surface": "MCM-56"}]}]
    assert not verify_tags_against_ir(label_differs, ir), verify_tags_against_ir(label_differs, ir)
    bad = [{"dimension": "framework_type", "raw_label": "MWW", "source": "document_ir_element",
            "surface_forms": ["MWW"],
            "evidence": [{"element_id": "X_p1_e0000", "matched_surface": "MWW"}]}]
    assert len(verify_tags_against_ir(bad, ir)) == 1, "回盘复验抓不到假证据，尺子失效"
    ghost = [{"dimension": "d", "raw_label": "MCM-56", "source": "document_ir_element",
              "surface_forms": ["MCM-56"],
              "evidence": [{"element_id": "X_p9_e9999", "matched_surface": "MCM-56"}]}]
    assert len(verify_tags_against_ir(ghost, ir)) == 1, "元素不存在时未被发现"
    parent_ir = {"elements": [{"element_id": "P_p1_e0001",
                               "text": "Yu Zhang, Water assisted Ni La(OH)3 catalyst"}]}
    meta_ok = {"title": {"value": "sample MCM-56", "derivation": "rule:x", "evidence": [{"element_id": "X_p1_e0000"}]},
               "authors": {"value": ["Yu Zhang"], "derivation": "inherited_from_parent:P",
                           "evidence": [{"element_id": "P_p1_e0001"}]}}
    assert not verify_metadata_against_ir(meta_ok, [ir, parent_ir]), verify_metadata_against_ir(meta_ok, [ir, parent_ir])
    meta_bad = {"title": {"value": "MCM-56 zeolite", "derivation": "rule:x",
                          "evidence": [{"element_id": "X_p1_e0000"}]}}
    assert len(verify_metadata_against_ir(meta_bad, [ir])) == 1, "拼出来的标题没被抓到，尺子失效"
    meta_ghost = {"publication_source": {"value": "Journal of Catalysis", "derivation": "rule:x",
                                         "evidence": [{"element_id": "X_p9_e9999"}]}}
    assert len(verify_metadata_against_ir(meta_ghost, [ir])) == 1, "证据元素不存在时元数据复验未报错"
    assert field("", "rule:x", [], reason="R")["missing_reason"] == "R"
    assert field("v", "rule:x", []).get("missing_reason") is None
    for _dim, _entries in RULE_DIMENSIONS.items():   # 非法转义只在跑到该文献时才炸，这里先全部编译
        for _label, _pattern in _entries:
            re.compile(_pattern, re.I)
    assert len(DECLARED_DIMENSIONS) >= MIN_EVIDENCED_DIMENSIONS, \
        f"声明维度只有 {len(DECLARED_DIMENSIONS)}，不足 PI 要求的 {MIN_EVIDENCED_DIMENSIONS}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--documents", default="",
                    help="逗号分隔；留空＝从出口 records.jsonl 派生；'all' 表示预处理清单里的全部文献")
    ap.add_argument("--include-exit-tags", action="store_true", default=True,
                    help="附加派生内容标签（需要 final_knowledge 存在）")
    args = ap.parse_args()
    selftest()

    prep = json.loads((SRC / "preprocessing_manifest.json").read_text(encoding="utf-8"))
    entries = {d["document_id"]: d for d in prep["documents"]}
    requested = [x.strip() for x in args.documents.split(",") if x.strip()]
    if unknown := [w for w in requested if w != "all" and w not in entries]:
        raise SystemExit(f"未知文献编号 {unknown}；预处理清单里有：{sorted(entries)}")

    registry_rows = [json.loads(l) for l in REGISTRY.read_text(encoding="utf-8").splitlines() if l.strip()]
    alias_index = build_alias_index(registry_rows)

    exit_rows = collections.defaultdict(list)
    unres = collections.Counter()
    if (EXIT_DIR / "records.jsonl").exists():
        for line in (EXIT_DIR / "records.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                exit_rows[row["document_id"]].append(row)
    un_path = EXIT_DIR / "unresolved.jsonl"
    if un_path.exists():
        for line in un_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                unres[json.loads(line).get("document_id")] += 1

    if requested and requested != ["all"]:
        wanted, docs_basis = requested, "--documents 显式指定"
    elif requested == ["all"]:
        wanted, docs_basis = sorted(entries), "'all'＝预处理清单全部文献"
    else:
        wanted = [d for d in exit_rows if d in entries]
        docs_basis = f"派生＝出口 {EXIT_DIR / 'records.jsonl'} 出现过的 document_id（首次出现顺序）"
    if not wanted:
        raise SystemExit(f"FAIL_NO_DOCUMENTS：{docs_basis} 没有可用文献；"
                         f"预处理清单有 {sorted(entries)}，出口 records.jsonl 有 {sorted(exit_rows)}")

    ir_cache: dict[str, dict] = {}

    def ir_for(doc_id: str) -> dict:
        if doc_id not in ir_cache:
            ir_cache[doc_id] = json.loads((PILOT / entries[doc_id]["document_ir"]).read_text(encoding="utf-8"))
        return ir_cache[doc_id]

    OUT.mkdir(parents=True, exist_ok=True)
    per_doc, checks = {}, {}
    for doc_id in wanted:
        entry = entries[doc_id]
        ir = ir_for(doc_id)
        role = str(entry.get("role"))
        meta = metadata_from_ir(doc_id, ir, role)
        parent = entry.get("parent_document_id")
        if parent and parent in entries:
            pmeta = metadata_from_ir(parent, ir_for(parent), str(entries[parent].get("role")))
            for key in INHERITED_KEYS:
                src_field = pmeta.get(key) or {}
                if src_field.get("value"):
                    meta[key] = {**src_field,
                                 "derivation": f"inherited_from_parent:{parent};{src_field.get('derivation')}",
                                 "evidence": [{**ev, "document_id": parent} for ev in src_field.get("evidence", [])],
                                 "note": f"附件本身未提供该出版级字段；值与证据取自父文献 {parent} 的 IR 元素，"
                                         "不重复计为一篇出版物。"}
            meta["attachment_own_header_text"] = field(
                norm_ws(" ".join(norm_ws(e.get("text")) for e in (ir.get("elements") or [])[:2]))[:600],
                "rule:first_two_elements_of_attachment",
                [anchor_of(e) for e in (ir.get("elements") or [])[:2]])
        meta["parent_document_id"] = field(parent or "", "preprocessing_manifest.parent_document_id",
                                           [{"parent_document_id": parent}], reason="NO_PARENT_DECLARED")
        meta["publication_id"] = field(meta["doi"]["value"], "derived:publication_id_equals_doi_when_present",
                                       meta["doi"]["evidence"], reason="DOI_NOT_FOUND",
                                       note="本试点以 DOI 作出版级唯一标识；无 DOI 留空，不用标题拼造。")
        if (meta["doi"]["value"] and parent and meta["doi_ambiguity"]["value"] == "ABSENT"):
            meta["doi_ambiguity"] = field("INHERITED_WITH_PARENT", "rule:doi_context_check",
                                          [{"parent_document_id": parent,
                                            "doi_evidence_element": (meta["doi"]["evidence"] or [{}])[0].get("element_id")}],
                                          note="附件自身首页没有 DOI；该值与证据来自父文献，状态不用 ABSENT 以免与值非空矛盾。")
        meta["counts_as_independent_publication"] = field(
            role not in ("supplementary_material",), "preprocessing_manifest.role",
            [{"role": role, "parent_document_id": parent}],
            note="附件与父文献同属一篇出版物，统计文献数只计父文献。")

        els = ir.get("elements") or []
        tags = scan_tags(doc_id, els, alias_index)
        all_tags = (tags + manifest_tags(doc_id, entry, meta)
                    + (derived_tags(doc_id, exit_rows.get(doc_id, []), unres.get(doc_id, 0))
                       if args.include_exit_tags else []))
        failures = verify_tags_against_ir(tags, ir)
        meta_failures = verify_metadata_against_ir(
            meta, [ir] + ([ir_for(parent)] if parent and parent in entries else []))
        dims = collections.Counter(t["dimension"] for t in all_tags)
        mapped = collections.Counter(t["mapping_status"] for t in all_tags)
        ledger = {}
        for dim in DECLARED_DIMENSIONS:
            if dims.get(dim):
                ledger[dim] = {"status": "PRESENT_WITH_EVIDENCE", "tag_count": dims[dim],
                               "labels": sorted({t["raw_label"] for t in all_tags if t["dimension"] == dim})[:12]}
            else:
                ledger[dim] = {"status": "NO_EVIDENCE_FOUND",
                               "reason": "DECLARED_DIMENSION_WITHOUT_IR_HIT_OR_MANIFEST_FIELD"}

        per_doc[doc_id] = {"document_id": doc_id, "role": role, "parent_document_id": parent,
                           "metadata": meta, "tag_count": len(all_tags),
                           "tags_by_dimension": dict(dims), "dimension_ledger": ledger,
                           "declared_dimensions": len(DECLARED_DIMENSIONS),
                           "dimensions_with_evidence": sum(1 for v in ledger.values()
                                                           if v["status"] == "PRESENT_WITH_EVIDENCE"),
                           "mapping_status_counts": dict(mapped),
                           "ir_elements_scanned": len(els),
                           "generated_at": datetime.now(timezone.utc).isoformat()}
        (OUT / f"{doc_id}_metadata.json").write_text(
            json.dumps(per_doc[doc_id], ensure_ascii=False, indent=1), encoding="utf-8")
        (OUT / f"{doc_id}_tags.jsonl").write_text(
            "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in all_tags), encoding="utf-8")
        checks[doc_id] = {
            "tag_evidence_failures": failures,
            "metadata_verbatim_failures": meta_failures,
            "filled_metadata_fields": sorted(k for k, v in meta.items() if v.get("value") not in (None, "", [], {})),
            "empty_metadata_fields_with_reason": {k: v.get("missing_reason") for k, v in meta.items()
                                                  if v.get("missing_reason")},
            "empty_without_reason": sorted(k for k, v in meta.items()
                                           if v.get("value") in (None, "", [], {})
                                           and not v.get("missing_reason")),
            "dimensions_covered": sorted(dims),
            "declared_dimensions": len(DECLARED_DIMENSIONS),
            "dimensions_with_evidence": sum(1 for v in ledger.values() if v["status"] == "PRESENT_WITH_EVIDENCE"),
        }

    thin_dims = [d for d, c in checks.items() if c["dimensions_with_evidence"] < MIN_EVIDENCED_DIMENSIONS]
    fail_reasons = collections.defaultdict(list)
    for d, c in checks.items():
        if c["tag_evidence_failures"]:
            fail_reasons[d].append(f"tag_evidence_failures:{len(c['tag_evidence_failures'])}")
        if c["metadata_verbatim_failures"]:
            fail_reasons[d].append(f"metadata_verbatim_failures:{c['metadata_verbatim_failures']}")
        if c["empty_without_reason"]:
            fail_reasons[d].append(f"empty_without_reason:{c['empty_without_reason']}")
        if d in thin_dims:
            fail_reasons[d].append(f"dimensions_below_minimum:{c['dimensions_with_evidence']}<{MIN_EVIDENCED_DIMENSIONS}")
    bad_docs = sorted(fail_reasons)
    manifest = {
        "unit": "P5-S02.6 FINAL T02 文献元数据与分类标签",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "llm_calls_made": 0,
        "inputs": {"preprocessing_manifest": str(SRC / "preprocessing_manifest.json"),
                   "preprocessing_manifest_sha256": sha(SRC / "preprocessing_manifest.json"),
                   "exit_records": str(EXIT_DIR / "records.jsonl"),
                   "registry_terms": str(REGISTRY), "registry_terms_sha256": sha(REGISTRY),
                   "registry_term_count": len(registry_rows),
                   "tag_families_used": TAG_FAMILIES,
                   "alias_count_by_family": {k: len(v) for k, v in alias_index.items()}},
        "rule_dimensions": {k: [x[0] for x in v] for k, v in RULE_DIMENSIONS.items()},
        "declared_dimensions": DECLARED_DIMENSIONS,
        "dimension_gate": {
            "declared_count": len(DECLARED_DIMENSIONS),
            "declared_reaches_pi_minimum": len(DECLARED_DIMENSIONS) >= MIN_EVIDENCED_DIMENSIONS,
            "minimum_evidenced_per_document": MIN_EVIDENCED_DIMENSIONS,
            "evidenced_per_document": {d: checks[d]["dimensions_with_evidence"] for d in checks},
        },
        "documents": per_doc, "checks": checks, "documents_basis": docs_basis,
        "result": "PASS" if not bad_docs and len(DECLARED_DIMENSIONS) >= MIN_EVIDENCED_DIMENSIONS else "FAIL",
        "failed_documents": dict(fail_reasons),
    }
    (OUT / "metadata_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"result": manifest["result"],
                      "declared_dimensions": len(DECLARED_DIMENSIONS),
                      "per_document": {d: {"tags": per_doc[d]["tag_count"],
                                           "evidenced_dimensions": checks[d]["dimensions_with_evidence"],
                                           "filled_fields": len(checks[d]["filled_metadata_fields"]),
                                           "empty_with_reason": len(checks[d]["empty_metadata_fields_with_reason"]),
                                           "evidence_failures": checks[d]["tag_evidence_failures"][:3],
                                           "metadata_failures": checks[d]["metadata_verbatim_failures"][:3],
                                           "empty_without_reason": checks[d]["empty_without_reason"]}
                                        for d in wanted},
                      "mapping_status": {d: per_doc[d]["mapping_status_counts"] for d in wanted},
                      "failed_documents": dict(fail_reasons),
                      "output_dir": str(OUT)}, ensure_ascii=False, indent=1))
    return 0 if manifest["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
