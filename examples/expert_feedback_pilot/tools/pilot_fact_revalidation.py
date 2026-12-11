"""P5-S02.6 FINAL T06 — 科学事实评价修正与同一冻结参考集重评（离线，0 次 LLM 调用）

修的是判据，不是数据：U12b 里 FU003-RF-013/014、DOC009-RF-047 被判成 HIT，根因是
"锚点相同 + 词面重叠" 就算一致，于是跨样品的关系（参考 Cu-Pd/CeO2，抽取 Ni-Pd/CeO2-IMP）
和只沾到同一个段落的制备记录也被算作命中。本工具把判定拆成七个独立维度，逐维留证：

  D1 主体同一性（含跨样品硬否决）  D2 关系语义与方向  D3 客体同一性
  D4 数值与单位（书写等价不算冲突） D5 必要条件      D6 样品状态与知识来源
  D7 逐字文本证据（锚点在场不等于一致）

宽松口径（raw，复现 U12b 的判据强度）与严格口径（strict，七维全过）分开统计，
两套数字都落盘。参考集只读，sha256 必须与 U12b 台账一致才继续评分。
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
import unicodedata
from datetime import datetime, timezone

TOOLS = pathlib.Path(__file__).resolve().parent
PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or TOOLS.parents[0])
sys.path.insert(0, str(TOOLS))

import pilot_capability_inventory as cap  # noqa: E402
import pilot_entity_fusion as fusion  # noqa: E402
import pilot_epistemic_knowledge as epi  # noqa: E402
import pilot_role_source_correction as rsc  # noqa: E402

S026 = pathlib.Path(os.environ.get("P5_CHAIN_DIR") or PILOT / "output_s026")
EX = pathlib.Path(os.environ.get("P5_FINAL_KNOWLEDGE_DIR") or S026 / "final_knowledge")
ENT = S026 / "entities"
ROLES = S026 / "roles" / "record_roles.jsonl"
U12B_DIR = pathlib.Path(os.environ.get("P5_U12B_DIR") or S026 / "reports" / "u12b_data")
U12B_AGREEMENT = U12B_DIR / "30_u12b_agreement.json"
U12B_SUMMARY = U12B_DIR / "31_u12b_summary.json"
OUT = pathlib.Path(os.environ.get("P5_T06_OUT_DIR") or (PILOT / "output_s027" / "fact_revalidation"))
# 对照基线：S02.7 的整改结果须与 S02.6 台账逐条对账；基线只读，任何情况下都不写回。
BASELINE_DIR = pathlib.Path(os.environ.get("P5_BASELINE_DIR") or (S026 / "fact_revalidation"))
REF_DIR = pathlib.Path(os.environ.get(
    "P5_REF_FACTS_DIR") or PILOT / "input" / "u12a_reference")
DOCS: tuple[str, ...] = ()   # 见 resolve_documents()：main 里派生，不写死文献编号

# 与 U12b 一致：这两类参考事实对 v0.4 载荷不可评，既不计命中也不计漏检
UNEVALUABLE_CATEGORIES = {"DOCUMENT_METADATA", "CROSS_REFERENCE"}

ELEMENTS = ("Ni", "Pd", "Pt", "Cu", "Co", "Fe", "Ru", "Rh", "Ag", "Au", "Mn", "Ce", "Zr", "Ti",
            "W", "Mo", "V", "Cr", "Ca", "La", "Sm", "Y", "Ga", "In", "Sn", "Sb", "Ba")
ELEMENT_SET = set(ELEMENTS)
ELEMENT_RE = re.compile(r"\b(" + "|".join(ELEMENTS) + r")\b")
ROUTE_SUFFIX_RE = re.compile(r"[-\s](IMP|CP|SOL|GEL|SI|NP|CALC|RED|OX)\b", re.I)
APPROX_RE = re.compile(r"approximately|about|ca\.\?|~|around", re.I)
REL_SPLIT_RE = re.compile(r"^\s*(.*?)\s*[-—–→>]+\s*([A-Z][A-Z_]*)\s*[-—–→>]+\s*(.*?)\s*$")

PREDICATE_CLASS = {
    "PREPARED_BY": {"PREPARED_BY", "SYNTHESIZED_BY", "MADE_BY", "PREPARED_VIA", "SYNTHESIZED_VIA",
                    "HAS_PREPARATION_STEP", "PREPARATION_ROUTE", "OBTAINED_BY"},
    "HAS_VALUE": {"HAS_VALUE", "HAS_PROPERTY", "MEASURED_AS", "EXHIBITS", "SHOWS", "HAS_METRIC",
                  "REPORTS_VALUE"},
    "SUPPORTED_BY": {"SUPPORTED_BY", "EVIDENCED_BY", "DERIVED_FROM", "BASED_ON", "EXPLAINED_BY",
                     "ATTRIBUTED_TO", "INDICATED_BY"},
    "CONTAINS": {"CONTAINS", "HAS_COMPONENT", "COMPOSED_OF", "INCLUDES", "CONSISTS_OF"},
    "CHARACTERIZED_BY": {"CHARACTERIZED_BY", "MEASURED_BY", "ANALYZED_BY", "TESTED_BY",
                         "EVALUATED_BY"},
    "PRODUCES": {"PRODUCES", "YIELDS", "FORMS", "GENERATES", "GIVES"},
    "COMPARES_TO": {"COMPARES_TO", "OUTPERFORMS", "HIGHER_THAN", "LOWER_THAN", "RELATIVE_TO"},
}
PRED_TO_CLASS = {}
for cls, members in PREDICATE_CLASS.items():
    for m in members:
        PRED_TO_CLASS[m] = cls

DIMENSIONS = ("D1_subject_identity", "D2_relation_semantics", "D3_object_identity",
              "D4_value_unit", "D5_conditions", "D6_sample_source", "D7_verbatim_evidence")

# 评价口径版本：改动任一判据必须升版本，历史台账按版本对账，不得混用两套口径的数字。
RULER_VERSION = "s027-v1"

# D1 专用：候选行根本没声明样品身份时的第三态——既不硬否决（不是跨样品冲突），也不放行（主体没确认）
NO_SAMPLE_CLAIM = "NO_SAMPLE_CLAIM"

RULES_DOC = (
    "D1 主体同一性：参考样品与候选名称必须同元素集合、同制备路线后缀；跨样品一律否决，绝不跨样品匹配",
    "D4 数值与单位：先折算成基准单位再比，书写差异（40 bar / 4 MPa）不算冲突；约数容忍 ±15%，精确值 ±2%",
    "D4 数值归属：只在点到该参考样品的分句里取数；分句里认不出该样品时记 VALUE_NOT_ATTRIBUTABLE_TO_SAMPLE，不制造跨样品冲突",
    "D4 换算缺口：上游单位表缺规则时 canonical 数值会塌成 0（如 eV），此类量不参与数值比较并计入 unit_conversion_gaps，绝不按 0=0 判等",
    "D4 未核验：参考含数值但换算表读不出时记 UNCHECKED，不得当成「数值维度不适用」放行严格 HIT",
    "D4 书写统一：负号/wt %/m2 g−1/∼ 之类只统一写法再送换算表，不新增任何换算规则（mmol 等无规则单位仍算读不出）",
    "D4 分句切分：小数点不算句读（853.6 eV 不被拆成两句），句号/分号/冒号仍拆句，别句的数值不得归属给该样品",
    "D4 多值参考：参考把多个数值与多个单位并列书写（表格行式）时配对不唯一，记 UNCHECKED，绝不按书写相邻配对造出假一致或假冲突",
    "D1 系列写法（如 M56(x)）按词干对齐到具体成员，记 PARTIAL 而不是跨样品否决",
    "D1 名称包含不等于主体同一：候选只写到参考的组分（参考 Ni/CeO2 / 候选 CeO2 缺主体金属）记 PARTIAL 并点名差异元素，元素集合与制备路线后缀都对齐才判 PASS",
    "D7 逐字文本证据：参考原句必须能在候选引用的元素原文里回盘，锚点在场本身不算一致",
    "D4 书写比对：换算表没有规则的单位（eV/nm/mmol…）按「同单位+同数值」判等（EQUAL_AS_WRITTEN），"
    "同单位不同值判冲突；单位不同且无换算规则一律不判等，只记未评",
    "D1 主体回退：参考没写样品字段时，用关系三元组的主语当主体参与判定；这只补充依据，不会把已经站住的判定拉低",
    "D1 只否决自称样品的候选行：候选行标签里带元素符号或样品编号却与参考不同样品时按跨样品否决；"
    "候选行根本没声明自己属于哪个样品（测量名/条件名/物性名）时记 NO_SAMPLE_CLAIM，既不否决也不放行——这是抽取侧样品关联缺失，不是跨样品冲突",
    "D1 组分/载体写法（候选元素集合是参考的真子集，如候选 CeO2 对参考 Ni/CeO2）记 PARTIAL 并点名缺的主体元素，不判跨样品否决，也不判主体同一",
    "D4 数字分类：化学式下标、价态（Pd2+）、型号编号（MCM-49、M56）、图表定位号（Fig. 2）都不是测量值，"
    "参考的「数值」字段只剩这些时记 N_A（该维度不适用），绝不拿它们去比对造出一致或冲突；"
    "归类结论优先于旧解析器 raw_quantities 的读数（\"B2O3\" 不得被读成 bo3=3.0 后拿去要求候选行）",
    "D4 无量纲数值（SAR、比值、%）：只有候选分句点到该样品、且写了参考 property 名时，才按同值确认一致；"
    "单位段整段取（°C 不算无量纲），候选没有可配的无量纲数值时先记 CANDIDATE_HAS_NO_SAME_DIMENSIONLESS_VALUE，"
    "有同值但认不出属性名才记 DIMENSIONLESS_PROPERTY_NOT_ANCHORED，绝不拿一个裸数字跨物理量配对",
    "D4 表格行缺口：参考单位段全是占位符（- / - / -）时量纲无法确定，记 UNCHECKED 并单列原因，不按占位符判等",
    "D5 条件词表：图表定位号（Table/Fig./Section/ref/…）与散文泛词（conditions/series/samples/reported/…）不是实验条件，"
    "排除后仍逐条记录在 excluded_terms 里供专家复核，绝不静默丢掉",
    "D5 词形：条件词按词干对齐，但只接受白名单词尾（synthesised/synthesized、characterized/characterization、"
    "calcination/calcined、ratio/ratios 算同一个条件词；methan 不得命中 methanol、hydrogen 不得命中 hydrogenation）",
    "D5 全为定位号与泛词时记 N_A（该参考没给可核验条件），不再按缺词判失败",
    "D7 表格行原句：整句因换行/单元格空格断掉时按片段逐段回盘，全部片段都落在候选自己引用的同一个元素里、"
    "且出现顺序不颠倒时才判 PASS，并给出一段真实原文子串；片段部分命中记 PARTIAL 并列出缺失片段",
    "D7 参考侧不可回盘：引句在该文献全部 IR 元素里都找不到时记 QUOTE_NOT_IN_IR，属参考编撰缺陷，单列披露，不改参考集也不据此判抽取错误",
    "严格口径 = D1 主体同一性判 PASS（组分/系列/超集/同词头/未声明样品等 PARTIAL 与 NO_SAMPLE_CLAIM 一律不放行）"
    "+ 无硬否决 + D7 PASS + D4 为 PASS 或参考本身定性的 N_A（UNCHECKED/PARTIAL 都不放行）"
    "+ D5 PASS 或 N_A + D2 PASS 或 N_A + D3 不为 FAIL（D3 允许 PARTIAL）；"
    "宽松口径复现 U12b 的判据强度，仅用于对照",

    "严格分区词汇：REJECTED=主体或来源被硬否决（跨样品/外部引用），CONFLICT=同一主体同一分句里的数值与参考不相容（基准单位或同书写）",
    "PARTIAL=部分维度成立（含数值维度未核验/无法归属到该样品的情形），NO_MATCH=同文档候选池里没有任何维度站住",
    "DOCUMENT_METADATA / CROSS_REFERENCE 类参考事实对 v0.4 载荷不可评，不进召回分母",
    "参考事实只用于评分，从未进入任何抽取 Prompt",
)


def digest(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def read_jsonl(path: pathlib.Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def write_jsonl(path: pathlib.Path, rows: list[dict]) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {"path": str(path), "rows": len(rows), "sha256": digest(path)}


def key(text) -> str:
    return fusion.surf_key(text)


def label_variants(*parts) -> list[str]:
    """候选/参考的同一名称可以有多种书写，比较键统一但展示保留原文。"""
    seen, out = set(), []
    for part in parts:
        if part is None:
            continue
        for token in re.split(r"[;；]", str(part)):
            token = token.strip()
            if not token:
                continue
            k = key(token)
            if k and k not in seen:
                seen.add(k)
                out.append(token)
    return out


def metals_of(label: str) -> set[str]:
    """从材料名里取元素符号：Ni-Pd/CeO2 → {Ni, Pd, Ce}。大小写敏感，避免把 of/on 读成元素。"""
    text = unicodedata.normalize("NFKC", str(label or ""))
    found = set(ELEMENT_RE.findall(text))
    for m in re.finditer(r"(?<![A-Za-z])([A-Z][a-z]?)(?=[A-Z]|\d|O\b|d\b|$)", text):
        if m.group(1) in ELEMENT_SET:
            found.add(m.group(1))
    return found


def route_suffixes(label: str) -> set[str]:
    return {m.group(1).upper() for m in ROUTE_SUFFIX_RE.finditer(str(label or ""))}


# ------------------------------------------------ 数字类别：下标/价态/型号/图号不是测量值

DIGIT_RUN_RE = re.compile(r"\d+(?:[.,]\d+)?")
# "CeO2"、"M56"、"Pd2+" 的数字紧跟字母 → 化学式下标或价态
TRAILING_LETTER_RE = re.compile(r"[A-Za-z]$")
LETTER_DASH_RE = re.compile(r"[A-Za-z]-$")                      # "MCM-49"
CHARGE_TAIL_RE = re.compile(r"^\s*(?:\+|−|(?<![\d\s])-)(?!\s*\d)")
UNIT_TAIL_RE = re.compile(r"^\s*(?:[A-Za-zµ°%Ω]|wt\s*%|mol\s*%)")
# 单位要整段取：只取首字符会把 "82 °C" 读成单位 "°"，于是温度冒充无量纲比值。
UNIT_TOKEN_RE = re.compile(r"^\s*([°º]\s*[A-Za-z]?|[A-Za-zµΩ]+|[%％])")
LOCATOR_CTX_RE = re.compile(r"(?:fig|figure|tab|table|panel|section|eq|equation|scheme|plate|chapter|"
                            r"ref|refs|reference|references|page|图|表|式|页)\s*\.?\s*(?:[ivxlcdm]+|"
                            r"[a-z]?\.?\s*)$", re.I)
SAMPLE_CODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9%]{0,9}[-\s]?\d{1,4}"
                            r"(?:\s*\([A-Za-z0-9,\s]{1,12}\))?"
                            r"(?:[-\s](?:IMP|CP|SOL|GEL|SI|NP|CALC|RED|OX))?$", re.I)
CLASS_NOTE = {"formula_subscript": "化学式下标", "charge_state": "价态/轨道号",
              "model_code": "型号编号", "locator": "图表定位号", "measurement": "测量值"}


def number_classes(text: str) -> list[dict]:
    """把写法里的每个数字归类，判据只用「测量值」，其余类别一律留痕而不是拿去配对。"""
    t = unicodedata.normalize("NFKC", writings(str(text or "")))
    out = []
    for m in DIGIT_RUN_RE.finditer(t):
        left, right = t[:m.start()], t[m.end():]
        if TRAILING_LETTER_RE.search(left):
            cls = "charge_state" if CHARGE_TAIL_RE.match(right) else "formula_subscript"
        elif CHARGE_TAIL_RE.match(right):
            cls = "charge_state"
        elif LOCATOR_CTX_RE.search(left[-18:]):
            cls = "locator"
        elif LETTER_DASH_RE.search(left):
            cls = "model_code"
        else:
            cls = "measurement"
        try:
            val = float(m.group(0).replace(",", "."))
        except ValueError:
            continue
        unit_tok = UNIT_TOKEN_RE.match(right)
        out.append({"raw": m.group(0), "value": val, "class": cls,
                    "unit_attached": bool(UNIT_TAIL_RE.match(right)),
                    "unit_text": (unit_tok.group(1).strip() if unit_tok else ""),
                    "bound": bool(re.search(r"(?:<|>|≤|≥|<=|>=)\s*$", left)),
                    "context": (left[-16:] + "∣" + right[:8])})
    return out


# 无量纲书写：百分号本身就是数值的一部分，裸比值判等时要认得，否则参考写 "82" 而抽取写 "82 %" 永不成立。
DIMENSIONLESS_UNIT_TEXTS = {"%", "％", "%%", "deg", "°"}


def measurement_values(text: str, bare_only: bool = False) -> list[float]:
    """可用于数值比对的数字：排除下标/价态/型号/图号；bare_only 再排除带量纲单位的写法，
    但保留百分号这类无量纲书写，防止把真实一致的比值漏掉。"""
    keep = []
    for d in number_classes(text):
        if d["class"] != "measurement":
            continue
        if bare_only and d["unit_attached"] and d["unit_text"] not in DIMENSIONLESS_UNIT_TEXTS:
            continue
        keep.append(d["value"])
    return keep


PROSE_WORD_RE = re.compile(r"[a-z]{4,}")


def looks_like_sample_name(text: str) -> bool:
    """关系三元组的主语只有写得像样品/材料名时才能当主体：
    "Pd loading" 带元素符号却是属性名，拿它当主体会造成假同一。"""
    s = str(text or "").strip()
    if not s or len(s) > 40 or PROSE_WORD_RE.search(s):
        return False
    return bool(metals_of(s)) or bool(SAMPLE_CODE_RE.match(s))


def sample_identity_claim(cand: dict) -> tuple[bool, str]:
    """候选行有没有自称某个样品：没自称的行不能按「跨样品」钉死整条参考事实。"""
    for lab in cand["labels"] or []:
        s = str(lab or "").strip()
        if not s:
            continue
        if metals_of(s):
            return True, f"名称含元素符号「{s[:40]}」"
        if SAMPLE_CODE_RE.match(s):
            return True, f"名称是样品编号「{s[:40]}」"
    return False, ""


STEM_SUFFIXES = ("ically", "ation", "ally", "ised", "ized", "ing", "ies", "ed", "es", "al",
                 "ic", "ly", "s", "e")


def stem_variants(term: str) -> list[str]:
    """条件词的词形变体：参考写 characterized、抽取写 characterization 时须认出同一个条件词。"""
    t = str(term or "").lower()
    out = []
    for suf in STEM_SUFFIXES:
        if t.endswith(suf) and len(t) - len(suf) >= 5:
            out.append(t[:-len(suf)])
    out.append(t.replace("ised", "iz").replace("ized", "iz").replace("ise", "ize"))
    out.append(t)
    return [s for s in dict.fromkeys(out) if len(s) >= 5]


# 词形变体只能带屈折/派词尾：cap.word_hits 允许任意字母尾巴，
# 于是 "methan" 会命中 "methanol"、"hydrogen" 会命中 "hydrogenation"——不同化学品被并成同一条件词。
INFLECTION_TAILS = {"", "s", "es", "d", "ed", "ing"}
DERIVED_TAILS = INFLECTION_TAILS | {"ation", "ations", "tion", "tions", "ise", "ised", "izes",
                                    "ized", "ize", "ies", "al", "ally", "ic", "ically", "ly",
                                    "ment", "ments", "ness", "ity", "ive"}


def word_with_tail_hits(word: str, text: str, tails: set) -> int:
    """按整词匹配，只接受白名单词尾；用于 D5 条件词，防止前缀相同的不同词被算成同一个条件。"""
    w = str(word or "").lower().strip()
    if not w:
        return 0
    return sum(1 for m in re.finditer(rf"(?<![A-Za-z]){re.escape(w)}([A-Za-z]*)(?![A-Za-z])",
                                      str(text or ""), re.I)
               if m.group(1).lower() in tails)


# D5：图表定位号与散文泛词不是实验条件（排除项逐条留痕，供专家复核）
D5_LOCATOR_WORDS = {"fig", "figs", "figure", "figures", "tab", "tabs", "table", "tables", "panel",
                    "panels", "section", "sections", "eq", "equation", "equations", "scheme",
                    "schemes", "ref", "refs", "reference", "references", "page", "pages",
                    "caption", "captions", "si", "supplementary", "chart", "charts", "note",
                    "notes", "legend"}
D5_PROSE_WORDS = {"when", "then", "with", "into", "onto", "after", "before", "both", "this",
                  "that", "these", "those", "same", "from", "were", "which", "shown", "show",
                  "showing", "above", "below", "according", "previously", "previous", "further",
                  "using", "upon", "during", "while", "other", "others", "conditions",
                  "condition", "described", "reported", "report", "observed", "observations",
                  "measured", "determined", "obtained", "noted", "sample", "samples",
                  "series", "method", "methods", "values", "value", "peak", "peaks"}


def is_figure_locator(cond: str, term: str) -> bool:
    """定位号判据：词本身是图表词，或紧跟数字（Table 2 / Fig 4b），或前面是图表词。"""
    low = term.lower()
    if low in D5_LOCATOR_WORDS:
        return True
    ctx = str(cond or "")
    if re.search(rf"(?:fig|figure|table|panel|section|eq|scheme|ref|reference)\.?\s+(?:[A-Z]?\.)?"
                 rf"{re.escape(term)}\b", ctx, re.I):
        return True
    return bool(re.search(rf"\b{re.escape(term)}\.?\s*\d", ctx, re.I))


UNCONVERTED: collections.Counter = collections.Counter()


def writings(text: str) -> str:
    """只统一书写法（负号、wt %、m2 g−1、∼），让既有换算规则认得；不在此发明任何换算。"""
    s = str(text or "").replace("−", "-").replace("–", "-").replace("∼", "~")
    s = re.sub(r"\b(mol|wt|at|vol)\s+%", r"\1%", s, flags=re.I)
    s = re.sub(r"\b([A-Za-z]+\d*)\s+g-1\b", r"\1/g", s)
    return s


_RAW_CACHE: dict[str, list] = {}


def raw_quantities(text: str) -> list[dict]:
    """保留「怎么写」的数值：换算表认得的给出基准量，认不出的留原值与原单位，绝不臆造换算。"""
    cached = _RAW_CACHE.get(text)
    if cached is not None:
        return cached
    out = []
    for q in fusion.parse_quantities(writings(text)):
        can = q.get("canonical")
        try:
            v = float(str(q.get("value_raw")).replace(",", "").strip())
        except (TypeError, ValueError):
            continue
        # 上游单位表缺换算时 canonical 数值会塌成 0.0（如 853.6 eV → energy 0 J），
        # 两个换算失败的量会互相"相等"，属于凭空造出的一致，必须记为未换算并留数。
        collapsed = bool(can) and v != 0.0 and float(can[1]) == 0.0
        if bool(can) and collapsed:
            UNCONVERTED[f"{can[0]}|{q.get('unit_raw')}"] += 1
        unit = re.sub(r"\s+", "", str(q.get("unit_raw") or "")).lower()
        out.append({"v": v, "u": unit,
                    "dim": str(can[0]) if (can and not collapsed) else None,
                    "cv": float(can[1]) if (can and not collapsed) else None,
                    "bu": str(can[2]) if (can and not collapsed) else None})
    _RAW_CACHE[text] = out
    return out


def quantity_set(text: str) -> list[tuple[str, float, str]]:
    return [(q["dim"], q["cv"], q["bu"]) for q in raw_quantities(text) if q["dim"]]


# 小数点不是分句符：853.6 eV 若被拆开，样品分句里的数值就凭空消失了
FRAGMENT_RE = re.compile(r"[;；\n]|(?<!\d)[.:：]|[.:：](?!\d)")
_SCOPE_CACHE: dict[tuple, tuple] = {}


def sample_scoped_quantities(cand: dict, ref_keys: list[str]) -> dict:
    """数值必须能归属到参考样品：只在提到该样品的分句里取数，别把同段里其他样品的数字算成冲突。"""
    cache_key = (cand["text"], tuple(sorted(ref_keys)))
    cached = _SCOPE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    keys = [k for k in ref_keys if k and len(k) >= 4]
    frags = [f for f in FRAGMENT_RE.split(cand["text"]) if f.strip()]
    named = [f for f in frags if any(k in key(f) for k in keys)]
    pool = named or frags
    scoped_raw = []
    for f in pool:
        scoped_raw.extend(raw_quantities(f))
    result = {
        "canonical": [(q["dim"], q["cv"], q["bu"]) for q in scoped_raw if q["dim"]],
        "raw": [q for q in scoped_raw if q["u"]],
        "row_raw": [q for q in raw_quantities(cand["text"]) if q["u"]],
        "basis": "SAMPLE_SCOPED_FRAGMENT" if named else "NO_FRAGMENT_NAMES_THE_SAMPLE",
        "fragment": pool[0][:220] if pool else "",
        "scope_text": " ".join(pool)[:600],
    }
    _SCOPE_CACHE[cache_key] = result
    return result


def quantities_equal(a: tuple, b: tuple, tol: float) -> bool:
    if a[0] != b[0]:
        return False
    ref, got = abs(a[1]), abs(b[1])
    if ref == 0 and got == 0:
        return True
    return abs(ref - got) / max(ref, got, 1e-9) <= tol


def overlap(need: set[str], have: set[str]) -> float:
    if not need:
        return 1.0
    return len(need & have) / len(need)


_NORM_CACHE: dict[str, tuple[str, list[int]]] = {}


def norm_of(raw: str) -> tuple[str, list[int]]:
    hit = _NORM_CACHE.get(raw)
    if hit is None:
        hit = epi.norm_present(raw)
        _NORM_CACHE[raw] = hit
    return hit


# ---------------------------------------------------------------- 候选知识视图


def row_text(rec: dict) -> str:
    f = rec.get("fields") or {}
    parts = [rec.get("surface_form"), rec.get("canonical_label"), rec.get("record_type")]
    parts += [str(v) for v in f.values() if isinstance(v, (str, int, float))]
    parts += [str(v.get("value")) for v in f.values() if isinstance(v, dict) and v.get("value")]
    return " ".join(str(p) for p in parts if p)


def anchors_of(rec: dict) -> list[str]:
    ids = [a.get("element_id") for a in (rec.get("anchors") or []) if a.get("element_id")]
    for field in ("evidence_anchors_distinct", "anchors_distinct", "evidence_anchor_mentions"):
        value = rec.get(field)
        if not isinstance(value, list):
            continue
        for a in value:
            if isinstance(a, dict) and a.get("element_id"):
                ids.append(a["element_id"])
    return sorted(set(ids))


def role_of(roles: dict, row_uid: str) -> dict:
    return roles.get(str(row_uid)) or {}


def base_candidate(rec: dict, view: str, kind: str, roles: dict) -> dict:
    uid = (rec.get("row_uid") or rec.get("fact_id") or rec.get("relation_id")
           or rec.get("entity_id") or rec.get("record_id"))
    role = role_of(roles, uid)
    labels = label_variants(rec.get("surface_form"), rec.get("canonical_label"),
                            rec.get("entity_surface"), rec.get("subject_surface"),
                            rec.get("object_surface"), rec.get("value_writings"), rec.get("label"))
    text = " ".join([row_text(rec), " ".join(str(x) for x in (rec.get("value_writings") or [])),
                     str(rec.get("condition_signature") or ""), str(rec.get("property_key") or "")])
    return {"view": view, "kind": kind, "id": uid, "source_id": uid, "document_id": rec.get("document_id"),
            "labels": labels, "text": text, "anchors": anchors_of(rec),
            "quantities": quantity_set(text),
            "origin": rec.get("origin") or role.get("origin"),
            "provenance_class": role.get("provenance_class"),
            "sample_role": role.get("sample_role"),
            "record_type": rec.get("record_type") or rec.get("fact_layer"),
            "predicate": rec.get("predicate"),
            "subject_labels": label_variants(rec.get("subject_surface")),
            "object_labels": label_variants(rec.get("object_surface")),
            "direction": rec.get("direction") or "SUBJECT_TO_OBJECT"}


def unique_ids(rows: list[dict]) -> list[dict]:
    """同一业务 id 可能对应多行（融合表 relation_id 有重复），后缀消歧并把冲突数留在计数里。"""
    seen = collections.Counter()
    for row in rows:
        seen[row["id"]] += 1
        if seen[row["id"]] > 1:
            row["id"] = f"{row['source_id']}#{seen[row['id']]}"
            row["id_collision"] = True
    return rows


def load_view_exit(roles: dict) -> list[dict]:
    out = []
    for rec in read_jsonl(EX / "records.jsonl"):
        out.append(base_candidate(rec, "U12c出口", "RECORD", roles))
    recs_by_id = {r.get("record_id"): r for r in read_jsonl(EX / "records.jsonl")}
    for rel in read_jsonl(EX / "relations.jsonl"):
        row = base_candidate(rel, "U12c出口", "RELATION", roles)
        subj = recs_by_id.get(rel.get("subject_ref")) or {}
        obj = recs_by_id.get(rel.get("object_ref")) or {}
        row["labels"] = list(dict.fromkeys(row["labels"] + label_variants(
            subj.get("surface_form"), obj.get("surface_form"))))
        row["text"] += " " + row_text(subj) + " " + row_text(obj)
        row["anchors"] = sorted(set(row["anchors"]) | set(anchors_of(subj)) | set(anchors_of(obj)))
        row["quantities"] = quantity_set(row["text"])
        out.append(row)
    return unique_ids(out)


def load_view_fused(roles: dict) -> list[dict]:
    rows = []
    by_uid = collections.defaultdict(list)
    for fact in read_jsonl(ENT / "science_facts.jsonl"):
        row = base_candidate(fact, "T03融合表", "FACT", roles)
        rows.append(row)
        for uid in (fact.get("member_record_row_uids") or []):
            by_uid[uid].append(row)
    for ent in read_jsonl(ENT / "unified_entities.jsonl"):
        row = base_candidate(ent, "T03融合表", "ENTITY", roles)
        rows.append(row)
        for uid in (ent.get("member_record_row_uids") or []):
            by_uid[uid].append(row)
    for rel in read_jsonl(ENT / "relation_projection.jsonl"):
        row = base_candidate(rel, "T03融合表", "RELATION", roles)
        ends = (by_uid.get(rel.get("subject_row_uid")) or [])[:1] \
            + (by_uid.get(rel.get("object_row_uid")) or [])[:1]
        row["labels"] = list(dict.fromkeys(row["labels"] + [l for e in ends for l in e["labels"]]))
        row["subject_labels"] = list(dict.fromkeys(row["subject_labels"] +
                                                   (ends[0]["labels"] if ends else [])))
        row["object_labels"] = list(dict.fromkeys(row["object_labels"] +
                                                  (ends[1]["labels"] if len(ends) > 1 else [])))
        row["text"] += " " + " ".join(e["text"] for e in ends)
        row["anchors"] = sorted(set(row["anchors"]) | {a for e in ends for a in e["anchors"]})
        row["quantities"] = quantity_set(row["text"])
        rows.append(row)
    return unique_ids(rows)


# ---------------------------------------------------------------- 维度判定


def containment_pair_verdict(tag: str, r_met: set, c_met: set,
                             r_suf: set, c_suf: set) -> tuple[str, str]:
    """名字包含不等于同一个样品：候选只写到参考的一个组分时就缺了主体。"""
    if r_met and c_met and (r_met ^ c_met):
        return "PARTIAL", f"{tag}:METAL_SET_DIFFERS:{sorted(r_met ^ c_met)}"
    if r_suf and c_suf and r_suf != c_suf:
        return "PARTIAL", f"{tag}:ROUTE_SUFFIX_DIFFERS"
    return "PASS", tag


def d1_subject(ref_samples: list[str], cand: dict) -> dict:
    """主体同一性：跨样品一律否决，绝不因为共享 /CeO2 就把 Cu 体系当成 Ni 体系。"""
    cand_labels = cand["labels"] or [cand.get("id")]
    asserts, asserts_by = sample_identity_claim(cand)
    pairs = []
    for r in ref_samples:
        r_key, r_met, r_suf = key(r), metals_of(r), route_suffixes(r)
        # 参考集里的系列写法（M56(x)）按词干对齐到具体成员，但不等于确认到某一个成员
        r_ph = bool(re.search(r"\(\s*[xyzn]\s*\)", str(r)))
        stem = key(re.sub(r"\(\s*[xyzn]\s*\)", "", str(r))) if r_ph else ""
        for c in cand_labels:
            c_key, c_met, c_suf = key(c), metals_of(c), route_suffixes(c)
            if not r_key or not c_key:
                continue
            if r_key == c_key:
                verdict, reason = "PASS", "SAME_LABEL"
            elif len(r_key) >= 4 and r_key in c_key:
                verdict, reason = containment_pair_verdict("REFERENCE_LABEL_INSIDE_CANDIDATE",
                                                           r_met, c_met, r_suf, c_suf)
            elif len(c_key) >= 4 and c_key in r_key:
                verdict, reason = containment_pair_verdict("COMPONENT_OF_REFERENCE_SAMPLE",
                                                           r_met, c_met, r_suf, c_suf)
            elif len(stem) >= 3 and stem in c_key:
                verdict, reason = "PARTIAL", f"FAMILY_STEM_MATCH:{stem}"
            elif r_met and c_met and not (r_met & c_met):
                verdict, reason = "FAIL", (f"CROSS_SAMPLE:元素集合不相交 "
                                           f"{sorted(r_met)} vs {sorted(c_met)}")
            elif r_met and c_met and (r_met - c_met) and not (c_met - r_met):
                # 候选只写到参考样品的组分/载体：不是另一个样品，但也确认不了主体
                verdict, reason = "PARTIAL", (f"COMPONENT_OF_REFERENCE_SAMPLE:"
                                              f"候选缺参考的主体元素 {sorted(r_met - c_met)}")
            elif r_met and c_met and (r_met - c_met):
                verdict, reason = "FAIL", f"CROSS_SAMPLE:候选缺参考元素 {sorted(r_met - c_met)}"
            elif r_suf and c_suf and r_suf != c_suf:
                verdict, reason = "FAIL", f"CROSS_SAMPLE:制备路线后缀不同 {sorted(r_suf)} vs {sorted(c_suf)}"
            elif r_met and c_met and (c_met - r_met):
                verdict, reason = "PARTIAL", f"SUPERSET_MATERIAL:候选多出 {sorted(c_met - r_met)}"
            elif r_key[:6] == c_key[:6]:
                verdict, reason = "PARTIAL", "SAME_WORD_HEAD"
            elif asserts:
                verdict, reason = "FAIL", "NO_SHARED_SAMPLE_IDENTITY"
            else:
                verdict, reason = NO_SAMPLE_CLAIM, (
                    "候选行未声明样品身份（只写测量名/条件名/物性名），主体既不能确认也不能否定")
            pairs.append({"reference_sample": r, "candidate_label": c, "verdict": verdict,
                          "basis": reason,
                          "reference_metals": sorted(r_met), "candidate_metals": sorted(c_met)})
    claim = {"candidate_asserts_sample": asserts,
             "candidate_identity_claim_basis": asserts_by}
    if not pairs:
        return {"verdict": "NO_INPUT", "reason": "参考事实没有可比较的样品字段", "checked": [], **claim}
    blockers = [p for p in pairs if p["basis"].startswith("CROSS_SAMPLE")
                or (p["verdict"] == "FAIL" and not p["basis"].startswith("CROSS_SAMPLE"))]
    hit = next((p for p in pairs if p["verdict"] == "PASS"), None)
    if hit:
        return {"verdict": "PASS", "reason": hit["basis"], "matched_pair": hit,
                "checked": pairs[:8], **claim}
    partial = next((p for p in pairs if p["verdict"] == "PARTIAL"), None)
    if partial:
        return {"verdict": "PARTIAL", "reason": partial["basis"], "matched_pair": partial,
                "blocking": blockers[:3], "checked": pairs[:8], **claim}
    if any(p["verdict"] == "FAIL" for p in pairs):
        return {"verdict": "FAIL", "reason": "CROSS_SAMPLE"
                if any(p["basis"].startswith("CROSS_SAMPLE") for p in pairs)
                else "NO_SHARED_SAMPLE_IDENTITY",
                "blocking": blockers[:3], "checked": pairs[:8], **claim}
    return {"verdict": NO_SAMPLE_CLAIM,
            "reason": "候选行未声明样品身份，主体归属缺失（样品关联缺失，不是跨样品冲突）",
            "checked": pairs[:8], **claim}


def split_relation(text: str) -> tuple[str, str, str]:
    m = REL_SPLIT_RE.match(str(text or ""))
    if not m:
        return "", "", str(text or "")
    return m.group(1), m.group(2), m.group(3)


def pred_class(pred: str) -> str:
    p = str(pred or "").upper().strip()
    return PRED_TO_CLASS.get(p, p)


def d2_relation(ref: dict, cand: dict) -> dict:
    subj, pred, obj = split_relation(ref.get("relation"))
    if not pred:
        return {"verdict": "N_A", "reason": "参考事实未给关系三元组"}
    if cand["kind"] != "RELATION" or not cand.get("predicate"):
        return {"verdict": "N_A", "reason": "候选是记录行而非关系边，只按属性维度评"}
    cp = str(cand["predicate"]).upper()
    aligned = (d3_object(subj, cand["subject_labels"])["verdict"] != "FAIL"
               and d3_object(obj, cand["object_labels"])["verdict"] != "FAIL")
    flipped = (d3_object(subj, cand["object_labels"])["verdict"] == "PASS"
               and d3_object(obj, cand["subject_labels"])["verdict"] == "PASS")
    shown = {"reference": [subj, pred, obj],
             "candidate": {"subject": cand["subject_labels"], "predicate": cp,
                           "object": cand["object_labels"]}}
    if flipped:
        return {"verdict": "FAIL", "reason": "DIRECTION_FLIPPED", **shown}
    if cp == str(pred).upper():
        return {"verdict": "PASS", "reason": "PREDICATE_EXACT", **shown}
    if pred_class(cp) == pred_class(pred) and pred_class(cp) in PREDICATE_CLASS:
        return {"verdict": "PASS", "reason": "PREDICATE_EQUIVALENT", **shown}
    if aligned:
        return {"verdict": "PARTIAL", "reason": f"PREDICATE_MISMATCH:{pred}_vs_{cp}", **shown}
    return {"verdict": "PARTIAL", "reason": "RELATION_ENDPOINTS_NOT_ALIGNED", **shown}


def d3_object(need_label: str, have_labels: list[str]) -> dict:
    nk = key(need_label)
    if not nk:
        return {"verdict": "N_A", "reason": "无客体文本"}
    for h in have_labels or []:
        hk = key(h)
        if not hk:
            continue
        if nk == hk:
            return {"verdict": "PASS", "reason": "EXACT_OBJECT_LABEL", "matched": h}
        if len(nk) >= 5 and (nk in hk or hk in nk):
            return {"verdict": "PASS", "reason": "OBJECT_LABEL_CONTAINS", "matched": h}
    for h in have_labels or []:
        hk = key(h)
        if hk:
            n_tokens = {t for t in re.findall(r"[a-z0-9]{3,}", nk)}
            h_tokens = {t for t in re.findall(r"[a-z0-9]{3,}", hk)}
            if overlap(n_tokens, h_tokens) >= 0.6:
                return {"verdict": "PARTIAL", "reason": "OBJECT_TOKEN_OVERLAP", "matched": h}
    return {"verdict": "FAIL", "reason": "OBJECT_NOT_PRESENT", "reference_object": need_label}


def value_close(a: float, b: float, tol: float) -> bool:
    a, b = abs(a), abs(b)
    if a == 0 or b == 0:
        return a == b
    return abs(a - b) / max(a, b, 1e-9) <= tol


def ambiguous_reference_pairing(ref: dict) -> bool:
    """参考把多个数值和多个单位并列写出（"40 / 10 / 800" + "mg / mL / rpm"）时，
    哪个数配哪个单位无法从参考字段本身确定；硬按书写相邻去配会造出假一致或假冲突。"""
    val = str(ref.get("value") or "")
    unit_field = str(ref.get("unit") or "").split("(")[0]
    units = [u.strip() for u in re.split(r"[/;,]", unit_field)
             if u.strip() != "-" and re.search(r"[A-Za-zµ°%]", u)]
    nums = list(re.finditer(r"\d+(?:\.\d+)?", val))
    if len(units) < 2 or len(nums) < 2:
        return False
    bare = [m for m in nums if not re.match(r"\s*[°º]?\s*[A-Za-zµ%]", val[m.end():])]
    return bool(bare)


def d4_value_unit(ref: dict, cand: dict) -> dict:
    unit_field = str(ref.get("unit") or "").split("(")[0]
    ref_write = f"{ref.get('value') or ''} {unit_field}"
    tol = 0.15 if APPROX_RE.search(str(ref.get("value")) + " " + str(ref.get("fact"))) else 0.02
    scope = cand.get("quantity_scope") or "SAMPLE_SCOPED_FRAGMENT"
    attributed = scope == "SAMPLE_SCOPED_FRAGMENT"
    ref_all = raw_quantities(ref_write)
    ref_conv = [(q["dim"], q["cv"], q["bu"]) for q in ref_all if q["dim"]]
    ref_aw = [q for q in ref_all if q["u"]]
    classes = number_classes(ref_write)
    meas = [d for d in classes if d["class"] == "measurement"]
    non_meas = collections.Counter(d["class"] for d in classes if d["class"] != "measurement")
    scope_note = {"tolerance": tol, "quantity_scope": scope,
                  "scope_fragment": cand.get("quantity_fragment")}
    if not re.search(r"\d", ref_write):
        return {"verdict": "N_A", "reason": "参考事实无定量值"}
    if not meas:
        # 数值维度是否可核，以数字归类为准，不以旧解析器的读数为准：
        # "B2O3" 会被读成 bo3=3.0、"with" 会被读成 -49，那类读数不是测量值，
        # 拿去要求候选行给出同单位数值就是评价器自己的缺陷（B09）。
        kinds = "、".join(CLASS_NOTE[c] for c in sorted(non_meas))
        return {"verdict": "N_A",
                "reason": f"参考的数值写法只有{kinds}，不是测量值（数值维度不适用）",
                "excluded_digit_classes": dict(non_meas), "digits": classes[:6],
                "reference_writing": writings(ref_write).strip()[:80],
                "note": "化学式下标/价态/型号/图号不得拿去配对，此处按不适用处理，"
                        "不算「抽取缺数值」也不制造冲突"}
    if not ref_conv and not ref_aw:
        if unit_field.strip() and re.fullmatch(r"[\s/\-–—;,.]*", unit_field):
            return {"verdict": "UNCHECKED", "reason": "参考表格行的单位段全是占位符，量纲无法确定",
                    "reference_writing": ref_write.strip()[:120], "digits": classes[:6], **scope_note,
                    "note": "单位缺失时既不能确认一致也不能判冲突，须回原表格补单位"}
        if meas and all(d["bound"] for d in meas):
            return {"verdict": "UNCHECKED", "reason": "参考给的是界限写法（<、>），不是可配对的点值",
                    "reference_writing": ref_write.strip()[:120], "digits": classes[:6], **scope_note,
                    "note": "界限值与点值之间的相等/冲突都不能主张"}
        if unit_field.strip().lower() in {"", "none", "null", "n/a", "na"}:
            ref_vals = [d["value"] for d in meas if not d["unit_attached"]]
            prop = str(ref.get("property") or "").strip()
            prop_terms = list(dict.fromkeys(re.findall(r"[A-Za-z]{4,}", prop)))[:3]
            cand_all = cand["text"] + " " + " ".join(cand["labels"])
            anchored = bool(prop_terms) and all(cap.word_hits(t, cand_all) for t in prop_terms)
            cand_bare = measurement_values(cand.get("scope_text")
                                           or cand.get("quantity_fragment") or "", bare_only=True)
            eq = [(r, c) for r in ref_vals for c in cand_bare if value_close(r, c, tol)]
            if not ref_vals:
                return {"verdict": "UNCHECKED", "reason": "参考数值都带单位写法但换算表读不出",
                        "reference_writing": ref_write.strip()[:120], "digits": classes[:6],
                        **scope_note}
            if not eq:
                # 先判「候选有没有可配的无量纲数值」：只有带量纲写法（82 °C）时，
                # 属性锚定与不锚定都一样不成立，把锚定缺失报在前面会掩盖真实原因。
                return {"verdict": "PARTIAL", "reason": "CANDIDATE_HAS_NO_SAME_DIMENSIONLESS_VALUE",
                        "reference_property": prop, "reference": ref_vals[:4],
                        "candidate_bare_values": cand_bare[:6], **scope_note}
            if not anchored:
                return {"verdict": "PARTIAL", "reason": "DIMENSIONLESS_PROPERTY_NOT_ANCHORED",
                        "reference_property": prop, "reference": ref_vals[:4],
                        "candidate_bare_values": cand_bare[:6],
                        "note": "参考是无量纲数值（比值/SAR/%），但候选行没写该属性名，"
                                "无法确认这个数字说的是同一个物理量，不按裸数字判等", **scope_note}
            if eq and attributed:
                return {"verdict": "PASS", "reason": "EQUAL_AS_WRITTEN_DIMENSIONLESS",
                        "match": eq[0], "property_anchor": prop,
                        "note": "无量纲一致：分句点到该样品 + 属性名在场 + 数值相同，三者缺一不判一致",
                        **scope_note}
            return {"verdict": "PARTIAL", "reason": "VALUE_NOT_ATTRIBUTABLE_TO_SAMPLE",
                    "match": eq[0], "property_anchor": prop,
                    "note": "无量纲数值相同，但出现在没有点到参考样品的分句里", **scope_note}
        return {"verdict": "UNCHECKED", "reason": "参考数值解析不出可用单位",
                "reference_writing": writings(ref_write).strip()[:80],
                "excluded_digit_classes": dict(non_meas), "digits": classes[:6],
                "note": "数值维度没有真正核验过，不能当作通过"}
    if ambiguous_reference_pairing(ref):
        return {"verdict": "UNCHECKED", "reason": "参考数值与单位并列多值，配对无法唯一确定",
                "reference_writing": ref_write.strip()[:120],
                "note": "该参考条把多个数值与多个单位并列书写（表格行式），"
                        "按书写相邻硬配对既不能确认一致也不能判冲突，只能记未核验",
                "quantity_scope": scope}
    common = {"tolerance": tol, "quantity_scope": scope,
              "scope_fragment": cand.get("quantity_fragment")}
    if ref_conv:
        same_dim = [q for q in cand["quantities"] if q[0] in {r[0] for r in ref_conv}]
        if same_dim and not attributed:
            return {"verdict": "PARTIAL", "reason": "VALUE_NOT_ATTRIBUTABLE_TO_SAMPLE",
                    "note": "候选行没有任何分句点到参考样品，该数值既不能替参考事实作证，也不能判成该样品的冲突",
                    "reference": [list(r) for r in ref_conv],
                    "candidate": [list(c) for c in same_dim], **common}
        hits = [(r, c) for r in ref_conv for c in same_dim if quantities_equal(r, c, tol)]
        if hits:
            r, c = hits[0]
            return {"verdict": "PASS", "reason": "EQUAL_IN_BASE_UNITS",
                    "reference": list(r), "candidate": list(c),
                    "writing_note": "书写单位不同先折算成基准单位再比，40 bar 与 4 MPa 不算冲突", **common}
        row_q = cand.get("row_quantities") or cand["quantities"]
        dims_need = {r[0] for r in ref_conv}
        elsewhere = [(list(r), list(c)) for r in ref_conv for c in row_q
                     if c[0] in dims_need and quantities_equal(r, c, tol)]
        if elsewhere:
            return {"verdict": "PARTIAL", "reason": "VALUE_OUTSIDE_SAMPLE_CLAUSE",
                    "note": "该行别处确实写了与参考一致的数值，但所在分句没有点到参考样品，既不确认也不判冲突",
                    "matching_writings": elsewhere[:4], **common}
        if same_dim:
            return {"verdict": "FAIL", "reason": "NUMERIC_CONFLICT",
                    "reference": [list(r) for r in ref_conv],
                    "candidate": [list(c) for c in same_dim],
                    "conflict_basis": "该行点到参考样品的分句里的同量纲数值与参考不相等，且全行没有与参考相等的写法",
                    **common}
        return {"verdict": "PARTIAL", "reason": "CANDIDATE_HAS_NO_SAME_DIMENSION_VALUE",
                "reference": [list(r) for r in ref_conv],
                "row_level_same_dimension": [list(q) for q in row_q if q[0] in dims_need][:4], **common}

    # 换算表没有规则：按书写比（同单位同数值算一致，绝不做臆造换算）
    units = {q["u"] for q in ref_aw}
    cand_aw = cand.get("raw_quantities") or []
    same_u = [q for q in cand_aw if q["u"] in units]
    eq = [(r["u"], r["v"], c["v"]) for r in ref_aw for c in same_u if value_close(r["v"], c["v"], tol)]
    if eq and attributed:
        return {"verdict": "PASS", "reason": "EQUAL_AS_WRITTEN", "match": eq[0],
                "writing_note": "单位表对该单位无换算规则，按同单位同数值判等，不做换算", **common}
    if eq:
        return {"verdict": "PARTIAL", "reason": "VALUE_NOT_ATTRIBUTABLE_TO_SAMPLE",
                "note": "书写一致的数值出现在没有点到参考样品的分句里", "match": eq[0], **common}
    row_aw = cand.get("row_raw") or cand_aw
    elsewhere = [(r["u"], r["v"], c["v"]) for r in ref_aw for c in row_aw
                 if c["u"] in units and value_close(r["v"], c["v"], tol)]
    if elsewhere:
        return {"verdict": "PARTIAL", "reason": "VALUE_OUTSIDE_SAMPLE_CLAUSE",
                "note": "该行别处写了与参考一致的写法，但所在分句没有点到参考样品",
                "matching_writings": elsewhere[:4], **common}
    if same_u and not attributed:
        return {"verdict": "PARTIAL", "reason": "VALUE_NOT_ATTRIBUTABLE_TO_SAMPLE",
                "note": "候选行没有任何分句点到参考样品，书写比对的数值既不能替参考事实作证，也不能判成该样品的冲突",
                "reference": [[r["u"], r["v"]] for r in ref_aw],
                "candidate": [[c["u"], c["v"]] for c in same_u], **common}
    if same_u:
        return {"verdict": "FAIL", "reason": "NUMERIC_CONFLICT_AS_WRITTEN",
                "reference": [[r["u"], r["v"]] for r in ref_aw],
                "candidate": [[c["u"], c["v"]] for c in same_u],
                "conflict_basis": "同一单位下分句里的数值与参考不同，且全行没有与参考相同的写法", **common}
    return {"verdict": "PARTIAL", "reason": "CANDIDATE_HAS_NO_SAME_UNIT_VALUE",
            "reference": [[r["u"], r["v"]] for r in ref_aw],
            "candidate_units": sorted({c["u"] for c in cand_aw})[:8], **common}


def d5_conditions(ref: dict, cand: dict) -> dict:
    cond = str(ref.get("condition") or "").strip()
    if not cond or cond.lower() in {"none", "n/a", "not stated"}:
        return {"verdict": "N_A", "reason": "参考事实未给必要条件"}
    ref_q = quantity_set(cond)
    cand_text = cand["text"] + " " + " ".join(cand["labels"])
    satisfied, missing = [], []
    for q in ref_q:
        if any(quantities_equal(q, c, 0.02) for c in cand["quantities"]):
            satisfied.append(list(q))
        else:
            missing.append({"need": list(q), "why": "候选文本里没有同量纲同值条件"})
    excluded = {"locator": [], "prose": []}
    terms = [t for t in re.findall(r"[A-Za-z]{4,}", cond)
             if t.lower() not in {"when", "then", "with", "into", "onto", "after", "before", "both"}]
    for term in terms:
        if is_figure_locator(cond, term):
            excluded["locator"].append(term)
            continue
        if term.lower() in D5_PROSE_WORDS:
            excluded["prose"].append(term)
            continue
        if word_with_tail_hits(term, cand_text, INFLECTION_TAILS):
            satisfied.append({"term": term})
            continue
        stem = next((s for s in stem_variants(term)
                     if s != term.lower() and word_with_tail_hits(s, cand_text, DERIVED_TAILS)), None)
        if stem:
            satisfied.append({"term": term, "basis": f"STEM_MATCH:{stem}"})
        elif len(missing) < 8:
            missing.append({"need": term, "why": "候选文本未出现该条件词（含词形变体）"})
    if not ref_q and not terms:
        return {"verdict": "N_A", "reason": "条件字段无可核验要素", "reference_condition": cond[:120]}
    if not ref_q and not satisfied and not missing:
        return {"verdict": "N_A", "reason": "条件字段只写了图表定位号与散文泛词，无实验条件可核",
                "excluded_terms": {k: v[:8] for k, v in excluded.items()},
                "reference_condition": cond[:120]}
    if missing:
        return {"verdict": "PARTIAL" if satisfied else "FAIL",
                "reason": "CONDITIONS_INCOMPLETE", "satisfied": satisfied[:8], "missing": missing[:8],
                "excluded_terms": {k: v[:8] for k, v in excluded.items()},
                "reference_condition": cond[:120]}
    return {"verdict": "PASS", "reason": "ALL_NAMED_CONDITIONS_PRESENT", "satisfied": satisfied[:8],
            "excluded_terms": {k: v[:8] for k, v in excluded.items()}}


def d6_sample_source(ref: dict, cand: dict) -> dict:
    ref_state = fusion.detect_state(" ".join([str(ref.get("sample")), str(ref.get("condition")),
                                              str(ref.get("fact"))]))
    cand_state = fusion.detect_state(" ".join((cand["labels"] or []) + [cand["text"][:400]]))
    prov = cand.get("provenance_class")
    src_note = None
    if prov == "EXTERNAL_CITATION":
        src_note = ("参考事实是本文报告的实验结果，候选记录被判为外部文献引用（文献数据污染），"
                    "不能算本文知识一致")
    if ref_state != "UNSTATED" and cand_state != "UNSTATED" and ref_state != cand_state:
        return {"verdict": "FAIL", "reason": "STATE_MISMATCH", "reference_state": ref_state,
                "candidate_state": cand_state}
    if src_note:
        return {"verdict": "FAIL", "reason": "SOURCE_MISMATCH", "provenance_class": prov,
                "note": src_note}
    if ref_state == "UNSTATED" and cand_state == "UNSTATED":
        return {"verdict": "PARTIAL", "reason": "STATE_UNSTATED_BOTH_SIDES",
                "provenance_class": prov}
    return {"verdict": "PASS", "reason": "STATE_AND_SOURCE_COMPATIBLE",
            "reference_state": ref_state, "candidate_state": cand_state, "provenance_class": prov}


QUOTE_SPLIT_RE = re.compile(r"\s{2,}|[;|｜\n]")
_FRAG_CACHE: dict[tuple, dict] = {}


def quote_fragments(quote: str) -> list[str]:
    """表格行式/跨行引句按单元格与长度切成可定位片段（整句连续包含对这类写法必然失败）。"""
    cells = [c.strip() for c in QUOTE_SPLIT_RE.split(str(quote or "")) if c.strip()]
    out: list[str] = []
    for cell in cells:
        if len(cell) <= 44:
            out.append(cell)
            continue
        buf: list[str] = []
        for word in cell.split():
            buf.append(word)
            if len(" ".join(buf)) >= 40:
                out.append(" ".join(buf))
                buf = []
        if buf:
            if out:
                out[-1] = out[-1] + " " + " ".join(buf)
            else:
                out.append(" ".join(buf))
    return [o for o in out if len(norm_of(o)[0].strip()) >= 5]


def fragments_in(frags: list[str], canon: str) -> tuple[list[tuple[int, int]], list[str]]:
    """返回 (每片段的规范偏移, 未命中的片段原文)；顺序搜索，允许片段之间夹别的单元格。"""
    hits, missing, cursor = [], [], 0
    for f in frags:
        needle = norm_of(f)[0].strip()
        at = canon.find(needle, cursor)
        if at < 0:
            at = canon.find(needle)
        if at < 0:
            missing.append(f)
        else:
            hits.append((at, at + len(needle)))
            cursor = at + len(needle)
    return hits, missing


def fragment_coverage(doc: str, frags: tuple[str, ...], texts: dict) -> dict[str, tuple[int, int]]:
    """同一条参考引句会对几十条候选行重复回盘，按 (文献, 片段组) 缓存逐元素的命中统计。"""
    cache_key = (doc, frags)
    hit = _FRAG_CACHE.get(cache_key)
    if hit is None:
        hit = {aid: (len(h), len(m)) for aid, raw in (texts.get(doc) or {}).items()
               for h, m in [fragments_in(list(frags), norm_of(raw)[0])]}
        _FRAG_CACHE[cache_key] = hit
    return hit


def d7_evidence(ref: dict, cand: dict, texts: dict) -> dict:
    """参考句必须落在候选自己引用的元素里：锚点在场不等于一致。"""
    quote = str(((ref.get("evidence") or {}).get("quote")) or ref.get("fact") or "")
    anchors = [a for a in cand["anchors"] if texts.get(cand["document_id"], {}).get(a)]
    if not quote or not anchors:
        return {"verdict": "FAIL", "reason": "NO_ANCHOR_OR_NO_QUOTE", "checked_elements": anchors}
    needle = norm_of(quote)[0].strip()[:120]
    frags = quote_fragments(quote)
    if not frags:
        return {"verdict": "FAIL", "reason": "QUOTE_NORMALIZES_TO_EMPTY"}
    doc = cand["document_id"]
    doc_texts = texts.get(doc) or {}
    coverage = fragment_coverage(doc, tuple(frags), texts)

    for aid in anchors:
        raw = doc_texts.get(aid) or ""
        canon, starts = norm_of(raw)
        if needle and needle in canon:
            at = canon.find(needle)
            return {"verdict": "PASS", "reason": "REFERENCE_QUOTE_IN_CITED_ELEMENT",
                    "element_id": aid,
                    "verbatim_slice": epi.slice_verbatim(raw, starts, at, at + len(needle))}
        hits, missing = fragments_in(frags, canon)
        if missing or not hits:
            continue
        if all(hits[i][1] <= hits[i + 1][0] + 40 for i in range(len(hits) - 1)):
            longest = max(hits, key=lambda h: h[1] - h[0])
            return {"verdict": "PASS", "reason": "REFERENCE_FRAGMENTS_IN_CITED_ELEMENT",
                    "element_id": aid, "fragments": len(frags), "matched_fragments": hits[:8],
                    "verbatim_slice": epi.slice_verbatim(raw, starts, longest[0], longest[1]),
                    "note": "表格行式原句按片段逐段回盘：全部片段都落在候选自己引用的同一个元素里，"
                            "且顺序与参考写法一致"}

    partial_missing = []
    for aid in anchors:
        hits, missing = fragments_in(frags, norm_of(doc_texts.get(aid) or "")[0])
        if hits and missing:
            raw = doc_texts.get(aid) or ""
            canon, starts = norm_of(raw)
            longest = max(hits, key=lambda h: h[1] - h[0])
            partial_missing = missing
            return {"verdict": "PARTIAL", "reason": "QUOTE_FRAGMENTS_PARTIALLY_PRESENT",
                    "element_id": aid, "fragments": len(frags), "matched": len(hits),
                    "missing_fragments": missing[:6],
                    "verbatim_slice": epi.slice_verbatim(raw, starts, longest[0], longest[1])}

    found = [aid for aid, (n, m) in coverage.items()
             if aid not in anchors and n == len(frags) and m == 0]
    if found:
        return {"verdict": "PARTIAL", "reason": "QUOTE_FRAGMENTS_OUTSIDE_CITED_ELEMENT",
                "fragments": len(frags), "found_in_elements": found[:4],
                "note": "参考原句完整存在于本文 IR 的其他元素里，但候选行没有引用那个元素——"
                        "证据绑定缺失，属抽取侧待修，不算内容冲突"}
    if not any(n for n, _ in coverage.values()):
        return {"verdict": "FAIL", "reason": "QUOTE_NOT_IN_IR",
                "checked_elements": anchors[:8], "fragments": len(frags),
                "missing_fragments": frags[:4],
                "note": "参考引句在该文献的全部 IR 元素里都回盘不到，属参考编撰缺陷，"
                        "单列披露：不据此判抽取错误，也不修改参考集"}
    same_element = ref.get("evidence") or {}
    if same_element.get("element_id") in anchors and not partial_missing:
        return {"verdict": "PARTIAL", "reason": "ANCHOR_ONLY_NO_QUOTE",
                "element_id": same_element.get("element_id")}
    return {"verdict": "FAIL", "reason": "QUOTE_NOT_IN_CITED_ELEMENTS",
            "checked_elements": anchors[:8], "fragments": len(frags),
            "missing_fragments": partial_missing[:6] or frags[:4]}


# ---------------------------------------------------------------- 评分


def evaluable(ref: dict) -> tuple[bool, str | None]:
    cat = str(ref.get("category") or "")
    if cat in UNEVALUABLE_CATEGORIES:
        return False, f"参考类别 {cat} 对 v0.4 载荷不可评，留在召回分母之外"
    if not (ref.get("fact") or ref.get("sample") or ref.get("relation")):
        return False, "参考事实无可用内容"
    return True, None


def candidate_pool(ref: dict, view_rows: list[dict]) -> list[dict]:
    doc = ref.get("document_id")
    samples = label_variants(ref.get("sample"), (split_relation(ref.get("relation"))[0],))
    ref_text = " ".join([str(ref.get("fact") or ""), str(ref.get("relation") or ""),
                         " ".join(samples)])
    ref_keys = [key(s) for s in samples if key(s)]
    element = (ref.get("evidence") or {}).get("element_id")
    out = []
    for cand in view_rows:
        if cand["document_id"] != doc:
            continue
        labels = cand["labels"] or []
        if element and element in cand["anchors"]:
            out.append(cand)
            continue
        if any(rk and (rk in key(l) or key(l) in rk) for rk in ref_keys for l in labels):
            out.append(cand)
            continue
        if quantity_set(ref_text) and any(q in cand["quantities"] for q in quantity_set(ref_text)):
            out.append(cand)
            continue
        ref_aw = [q for q in raw_quantities(ref_text) if q["u"] and not q["dim"]]
        cand_aw = [q for q in raw_quantities(cand["text"]) if q["u"] and not q["dim"]]
        if any(a["u"] == b["u"] and value_close(a["v"], b["v"], 0.15)
               for a in ref_aw for b in cand_aw):
            out.append(cand)
    return out


def strict_ok_without_d1(dims: dict) -> bool:
    """与严格门同构但不看 D1，用来复算「只差主体同一性这一维」的条目。"""
    def v(name):
        return ((dims or {}).get(name) or {}).get("verdict")
    return (v("D6_sample_source") != "FAIL"
            and v("D7_verbatim_evidence") == "PASS"
            and v("D4_value_unit") in ("PASS", "N_A")
            and v("D5_conditions") in ("PASS", "N_A")
            and v("D2_relation_semantics") in ("PASS", "N_A")
            and v("D3_object_identity") in ("PASS", "N_A", "PARTIAL"))


def judge(ref: dict, cand: dict, texts: dict) -> dict:
    samples = label_variants(ref.get("sample"))
    # 参考没写样品字段时，用关系三元组的主语补主体：只补充依据，不会把已站住的判定拉低
    subject_names = [s for s in label_variants(split_relation(ref.get("relation"))[0])
                     if looks_like_sample_name(s) and s not in samples]
    d1_samples = samples + subject_names
    scope_keys = [key(s) for s in samples] or [key(s) for s in d1_samples]
    sc = sample_scoped_quantities(cand, scope_keys)
    valued = dict(cand, quantities=sc["canonical"], row_quantities=list(cand["quantities"]),
                  raw_quantities=sc["raw"], row_raw=sc["row_raw"],
                  quantity_scope=sc["basis"], quantity_fragment=sc["fragment"],
                  scope_text=sc["scope_text"])
    dims = {
        "D1_subject_identity": d1_subject(d1_samples, cand),
        "D2_relation_semantics": d2_relation(ref, cand),
        "D3_object_identity": d3_object(split_relation(ref.get("relation"))[2], cand["labels"]),
        "D4_value_unit": d4_value_unit(ref, valued),
        "D5_conditions": d5_conditions(ref, cand),
        "D6_sample_source": d6_sample_source(ref, cand),
        "D7_verbatim_evidence": d7_evidence(ref, cand, texts),
    }
    dims["D1_subject_identity"]["subject_names_used"] = [str(s)[:40] for s in d1_samples[:6]]
    dims["D1_subject_identity"]["subject_from_relation"] = bool(subject_names) and not samples
    hard_blocks = [n for n in ("D1_subject_identity", "D6_sample_source")
                   if dims[n]["verdict"] == "FAIL"]
    strict_ok = (not hard_blocks
                 and dims["D1_subject_identity"]["verdict"] == "PASS"
                 and strict_ok_without_d1(dims))
    conflict = dims["D4_value_unit"]["reason"] in ("NUMERIC_CONFLICT", "NUMERIC_CONFLICT_AS_WRITTEN")
    unchecked = dims["D4_value_unit"]["verdict"] == "UNCHECKED"
    score = sum(1 for n in DIMENSIONS if dims[n]["verdict"] == "PASS")
    return {"dims": dims, "strict_ok": strict_ok, "hard_blocks": hard_blocks,
            "hard_block_reasons": [dims[n]["reason"] for n in hard_blocks],
            "numeric_conflict": conflict, "numeric_check_unavailable": unchecked,
            "dim_pass_score": score,
            "candidate": {k: cand[k] for k in ("view", "kind", "id", "source_id", "predicate",
                                               "labels", "anchors")}}


def raw_loose(ref: dict, cand: dict, texts: dict) -> str:
    """U12b 的宽松强度：锚点在场 + 词面重叠就算一致（本工具用它复现"修正前"口径）。"""
    element = (ref.get("evidence") or {}).get("element_id")
    bound = bool(element and element in cand["anchors"]) or bool(
        any(key(s) and key(s) in " ".join(key(x) for x in cand["labels"]) for s in label_variants(ref.get("sample"))))
    ref_tokens = {t for t in re.findall(r"[a-z0-9]{4,}", str(ref.get("fact") or "").lower())}
    cand_tokens = {t for t in re.findall(r"[a-z0-9]{4,}", (cand["text"] + " ".join(cand["labels"])).lower())}
    ov = overlap(ref_tokens, cand_tokens)
    if bound and ov >= 0.4:
        return "HIT"
    if bound or ov >= 0.4:
        return "PARTIAL"
    return "MISS"


def grade_fact(ref: dict, view_rows: list[dict], texts: dict) -> dict:
    pool = candidate_pool(ref, view_rows)
    if not pool:
        return {"raw": "MISS", "strict": "NO_MATCH", "strict_dims": None,
                "numeric_check_unavailable": False,
                "candidate": None, "pool_size": 0,
                "strict_note": "同文档内没有任何候选行与该参考事实共享样品名、引用元素或数值"}
    judged = [judge(ref, c, texts) for c in pool]
    blocked = [j for j in judged if j["hard_blocks"]]
    usable = [j for j in judged if not j["hard_blocks"]]
    # 跨样品/外部引用的行不能替参考事实作证，但也不该把整条事实钉死：先在不被硬否决的候选里选最优
    # D1 优先于维度过门数：主体没确认的行（NO_SAMPLE_CLAIM）不许顶替主体同一的行来代表这条判决，
    # 否则报告里「失败的维度」讲的是另一行的事。strict_ok 本身要求 D1=PASS，加这一层不会多放行任何 HIT。
    best = max(usable or judged,
               key=lambda j: (j["strict_ok"],
                              1 if j["dims"]["D1_subject_identity"]["verdict"] == "PASS" else 0,
                              j["dim_pass_score"]))
    strict = "HIT" if best["strict_ok"] else (
        "REJECTED" if best["hard_blocks"] else (
            "CONFLICT" if best["numeric_conflict"] else (
                "PARTIAL" if best["dim_pass_score"] >= 2 or best["numeric_check_unavailable"]
                else "NO_MATCH")))
    raws = [raw_loose(ref, c, texts) for c in pool]
    raw = "HIT" if "HIT" in raws else ("PARTIAL" if "PARTIAL" in raws else "MISS")
    failed = {}
    for name, res in best["dims"].items():
        if res["verdict"] not in ("PASS", "N_A"):
            failed[name] = res["reason"]
    return {"raw": raw, "strict": strict, "strict_dims": best["dims"], "hard_blocks": best["hard_blocks"],
            "hard_block_reasons": best["hard_block_reasons"], "failing_dimensions": failed,
            "numeric_check_unavailable": best["numeric_check_unavailable"],
            "candidate": best["candidate"], "pool_size": len(pool),
            "usable_candidates": len(usable), "candidates_hard_blocked": len(blocked),
            "pool_d1_verdicts": dict(collections.Counter(
                j["dims"]["D1_subject_identity"]["verdict"] for j in judged)),
            "vetoed_candidates": [{"source_id": j["candidate"]["source_id"],
                                   "labels": j["candidate"]["labels"][:3],
                                   "reasons": j["hard_block_reasons"]} for j in blocked[:5]],
            "dim_pass_score": best["dim_pass_score"]}


# ---------------------------------------------------------------- 精确率侧


def grade_precision(view_rows: list[dict], matched_ids: set, texts: dict) -> dict:
    """没对上参考事实的抽取行：只按被引元素里的逐字支持分级，绝不自动判错。"""
    buckets = collections.Counter()
    examples = collections.defaultdict(list)
    for cand in view_rows:
        if cand["id"] in matched_ids:
            buckets["MATCHED_REFERENCE"] += 1
            continue
        blob = cand["text"] + " " + " ".join(cand["labels"])
        canon_needle = key(blob)[:60]
        supported, partial, cited = 0, 0, 0
        for aid in cand["anchors"]:
            raw = texts.get(cand["document_id"], {}).get(aid)
            if not raw:
                continue
            cited += 1
            if canon_needle and canon_needle in key(raw):
                supported += 1
            elif any(tok in raw for tok in re.findall(r"[A-Za-z]{6,}", " ".join(cand["labels"]))[:3]):
                partial += 1
        if cand["kind"] == "RELATION":
            label_hit = sum(1 for aid in cand["anchors"]
                            if any(key(l) and key(l) in key(texts.get(cand["document_id"], {}).get(aid, ""))
                                   for l in (cand["labels"] + cand["subject_labels"] + cand["object_labels"])
                                   if key(l)))
            if label_hit and not supported:
                supported = label_hit
        if not cited:
            key_name = "NO_CITED_ELEMENT"
        elif supported:
            key_name = "SUPPORTED_OUTSIDE_REFERENCE_SET"
        elif partial:
            key_name = "PARTIALLY_SUPPORTED"
        else:
            key_name = "UNSUPPORTED_IN_CITED_ELEMENT"
        buckets[key_name] += 1
        if len(examples[key_name]) < 6:
            examples[key_name].append({"id": cand["id"], "kind": cand["kind"],
                                       "labels": cand["labels"][:3], "anchors": cand["anchors"][:3]})
    return {"buckets": dict(buckets), "examples": dict(examples),
            "rows_total": sum(buckets.values())}


# ------------------------------------------------- 严格未通过的成因归因（§3 T01 十类）


# PI 点名的十类成因，外加两类必须单列的边界：候选池为空（抽取覆盖缺口，不是判据问题）
# 与参考侧书写/引文缺陷（冻结参考不允许改，也不能算成抽取侧错误）。
BUCKET_SUBJECT = "B01_主体身份不一致"
BUCKET_OBJECT = "B02_客体身份不一致"
BUCKET_RELATION = "B03_关系缺失或错误"
BUCKET_VALUE = "B04_数值及单位错误"
BUCKET_CONDITIONS = "B05_实验条件缺失"
BUCKET_EVIDENCE = "B06_证据不足"
BUCKET_SAMPLE_LINK = "B07_样品关联缺失"
BUCKET_SCHEMA = "B08_Schema无法表达"
BUCKET_INAPPLICABLE = "B09_评价器错误要求不适用字段"
BUCKET_JUDGE_DEFECT = "B10_其他评价器实现问题"
BUCKET_EMPTY_POOL = "B11_候选池为空_真实遗漏"
BUCKET_REFERENCE_DEFECT = "B12_参考侧书写或引文缺陷"
BUCKETS = (BUCKET_SUBJECT, BUCKET_OBJECT, BUCKET_RELATION, BUCKET_VALUE, BUCKET_CONDITIONS,
           BUCKET_EVIDENCE, BUCKET_SAMPLE_LINK, BUCKET_SCHEMA, BUCKET_INAPPLICABLE,
           BUCKET_JUDGE_DEFECT, BUCKET_EMPTY_POOL, BUCKET_REFERENCE_DEFECT)

# 主因优先级：先归因「抽取侧怎么改都过不了门」的约束（空池 / 不可评 / 参考侧 / 判据侧），
# 再归因主体，最后才归因下游的条件与证据，免得条件缺失把上游的样品关联缺口盖住。
PRIMARY_PRIORITY = (BUCKET_EMPTY_POOL, BUCKET_SCHEMA, BUCKET_REFERENCE_DEFECT,
                    BUCKET_JUDGE_DEFECT, BUCKET_INAPPLICABLE, BUCKET_SUBJECT,
                    BUCKET_SAMPLE_LINK, BUCKET_RELATION, BUCKET_OBJECT,
                    BUCKET_VALUE, BUCKET_CONDITIONS, BUCKET_EVIDENCE)

BUCKET_MEANING = {
    BUCKET_SUBJECT: "候选行声明的是另一个样品的身份（跨样品/元素集合不相交/状态不符）",
    BUCKET_OBJECT: "参考的客体（物性名/关系宾语）在候选行里根本没出现",
    BUCKET_RELATION: "关系谓词或三元组方向对不上（含端点没对齐）",
    BUCKET_VALUE: "候选行没有同量纲同值的数值，或与参考数值冲突",
    BUCKET_CONDITIONS: "参考点名的实验条件（温度/时间/气氛/配比等）在候选行里缺失",
    BUCKET_EVIDENCE: "候选行引用的元素里找不到参考原句（证据归属不足或挂错元素）",
    BUCKET_SAMPLE_LINK: "数值/结论存在但没挂到样品上：候选行未声明样品，或只写到组分",
    BUCKET_SCHEMA: "该条参考的语义类型在本抽取 Schema 里没有对应字段（不可评，未计入门禁分母）",
    BUCKET_INAPPLICABLE: "严格门要求了参考本身不适用的字段（化学式下标当测量值、图号当实验条件）",
    BUCKET_JUDGE_DEFECT: "评价器自身实现缺口（如单位换算表覆盖不足导致无法比对）",
    BUCKET_EMPTY_POOL: "同文档候选池里没有任何行与该参考共享样品名/引用元素/数值",
    BUCKET_REFERENCE_DEFECT: "冻结参考的书写本身不可判（多值并列、界限写法、单位占位符、引文不在 IR）",
}

# 严格门对各维允许的判决——与 judge() + strict_ok_without_d1 同构；改门必须同步改这里并升 RULER_VERSION。
STRICT_ALLOWED = {"D1_subject_identity": ("PASS",),
                  "D2_relation_semantics": ("PASS", "N_A"),
                  "D3_object_identity": ("PASS", "N_A", "PARTIAL"),
                  "D4_value_unit": ("PASS", "N_A"),
                  "D5_conditions": ("PASS", "N_A"),
                  "D6_sample_source": ("PASS", "PARTIAL", "NO_INPUT"),
                  "D7_verbatim_evidence": ("PASS",)}


def blocking_dims(dims: dict) -> list[str]:
    """返回把这条判决挡在严格门外的维度（非挡门维度不计成因，避免把质量缺口冒充否决理由）。"""
    return [n for n in DIMENSIONS
            if ((dims or {}).get(n) or {}).get("verdict") not in STRICT_ALLOWED[n]]


def dim_bucket(dim: str, res: dict) -> tuple[str, str]:
    """把一个「挡门的维度判决」翻译成成因桶；依据原样带上判据给出的 reason 便于回盘。"""
    v = str((res or {}).get("verdict") or "")
    reason = str((res or {}).get("reason") or "")
    if dim == "D1_subject_identity":
        if v == "NO_INPUT":
            return BUCKET_REFERENCE_DEFECT, "参考既没写样品字段、关系主语也不像样品名，主体无从核对"
        if v == NO_SAMPLE_CLAIM:
            return BUCKET_SAMPLE_LINK, reason
        if v == "PARTIAL":
            return BUCKET_SAMPLE_LINK, reason
        if v == "FAIL":
            return BUCKET_SUBJECT, reason
        return BUCKET_JUDGE_DEFECT, f"D1={v}:{reason}"
    if dim == "D2_relation_semantics":
        return BUCKET_RELATION, reason
    if dim == "D3_object_identity":
        return BUCKET_OBJECT, reason
    if dim == "D4_value_unit":
        if v == "FAIL":
            return BUCKET_VALUE, reason
        if v == "UNCHECKED":
            # 换算表读不出是己方配置缺口，其余「解析不出/多值并列/界限写法/占位符」是参考书写问题
            return (BUCKET_JUDGE_DEFECT if "换算表" in reason else BUCKET_REFERENCE_DEFECT), reason
        if reason in ("VALUE_NOT_ATTRIBUTABLE_TO_SAMPLE", "VALUE_OUTSIDE_SAMPLE_CLAUSE"):
            return BUCKET_SAMPLE_LINK, reason
        if reason == "DIMENSIONLESS_PROPERTY_NOT_ANCHORED":
            return BUCKET_OBJECT, reason
        return BUCKET_VALUE, reason
    if dim == "D5_conditions":
        return BUCKET_CONDITIONS, reason
    if dim == "D6_sample_source":
        return (BUCKET_EVIDENCE if reason == "SOURCE_MISMATCH" else BUCKET_SUBJECT), reason
    if dim == "D7_verbatim_evidence":
        if reason in ("QUOTE_NOT_IN_IR", "QUOTE_NORMALIZES_TO_EMPTY", "ANCHOR_ONLY_NO_QUOTE"):
            return BUCKET_REFERENCE_DEFECT, reason
        return BUCKET_EVIDENCE, reason
    return BUCKET_JUDGE_DEFECT, f"{dim}={v}:{reason}"


def inapplicable_field_demands(ref: dict, dims: dict) -> list[dict]:
    """检测「门要求了参考本身不适用的字段」——只看冻结参考的书写形式，与判据版本无关，
    所以同一把尺子可以量出修复前后各有多少条是被误要求的（B09 的可复核定义）。"""
    out = []
    d4 = (dims or {}).get("D4_value_unit") or {}
    if d4.get("verdict") not in ("PASS", "N_A"):
        write = f"{ref.get('value') or ''} {ref.get('unit') or ''} {ref.get('fact') or ''}"
        if re.search(r"\d", write) and not measurement_values(write):
            out.append({"bucket": BUCKET_INAPPLICABLE, "dimension": "D4_value_unit",
                        "why": "参考的数值写法只有化学式下标/价态/型号/图表定位号，不是测量值",
                        "digit_classes": dict(collections.Counter(
                            d["class"] for d in number_classes(write)))})
    d5 = (dims or {}).get("D5_conditions") or {}
    if d5.get("verdict") not in ("PASS", "N_A"):
        cond = str(ref.get("condition") or "").strip()
        terms = [t for t in re.findall(r"[A-Za-z]{4,}", cond)
                 if t.lower() not in {"when", "then", "with", "into", "onto", "after", "before", "both"}]
        if cond and terms and all(
                is_figure_locator(cond, t) or t.lower() in D5_PROSE_WORDS or t.lower() in D5_LOCATOR_WORDS
                for t in terms) and not quantity_set(cond):
            out.append({"bucket": BUCKET_INAPPLICABLE, "dimension": "D5_conditions",
                        "why": "条件字段只写了图表定位号与散文泛词，无实验条件可核",
                        "terms": terms[:6]})
    return out


def attribute_strict_failures(rows: list[dict], refs_by_id: dict) -> dict:
    """把台账里每一条未严格成立的结果归到成因桶（多标签 + 主因），纯从盘上行与冻结参考重算。"""
    per_row, multi, primary = [], collections.Counter(), collections.Counter()
    by_doc = collections.defaultdict(collections.Counter)
    by_cat = collections.defaultdict(collections.Counter)
    sole, gaps, inapplicable = collections.Counter(), collections.Counter(), []
    for r in rows:
        strict = r["strict"]
        dims = r.get("strict_dims") or {}
        buckets = []
        if strict == "HIT":
            primary["HIT_严格成立"] += 1
            per_row.append({"view": r["view"], "fact_id": r["fact_id"], "strict": strict,
                            "buckets": [], "primary": "HIT_严格成立", "blocking": []})
            continue
        if strict == "UNEVALUABLE":
            buckets = [BUCKET_SCHEMA]
            basis = [(BUCKET_SCHEMA, "D0", str(r.get("unevaluable_reason") or "该类别对本载荷不可评"))]
            blocking = []
        elif not r.get("pool_size"):
            buckets = [BUCKET_EMPTY_POOL]
            basis = [(BUCKET_EMPTY_POOL, "POOL", "候选池为空")]
            blocking = []
        else:
            blocking = blocking_dims(dims)
            basis = []
            seen = set()
            for dim in blocking:
                b, why = dim_bucket(dim, dims.get(dim))
                if b not in seen:
                    buckets.append(b)
                    seen.add(b)
                basis.append((b, dim, why))
            for dim in DIMENSIONS:
                if dim in blocking or not dims.get(dim):
                    continue
                v = dims[dim]["verdict"]
                if v not in ("PASS", "N_A"):
                    gaps[f"{dim}|{v}|{str(dims[dim].get('reason'))[:40]}"] += 1
            for hit in inapplicable_field_demands(refs_by_id.get(r["fact_id"]) or {}, dims):
                if hit["bucket"] not in buckets:
                    buckets.append(hit["bucket"])
                basis.append((hit["bucket"], hit["dimension"], hit["why"]))
                inapplicable.append({"view": r["view"], "fact_id": r["fact_id"], **hit})
        if not buckets:
            buckets = [BUCKET_JUDGE_DEFECT]
            basis.append((BUCKET_JUDGE_DEFECT, "-", f"非 HIT（{strict}）但无门失败，须查判定路径"))
        for b in buckets:
            multi[b] += 1
        pick = next((b for b in PRIMARY_PRIORITY if b in buckets), BUCKET_JUDGE_DEFECT)
        primary[pick] += 1
        by_doc[f"{r['document_id']}|{r['view']}"][pick] += 1
        by_cat[f"{r['document_id']}|{r.get('category')}|{r['view']}"][pick] += 1
        if len(buckets) == 1 and blocking:
            sole[buckets[0]] += 1
        per_row.append({"view": r["view"], "fact_id": r["fact_id"], "document_id": r["document_id"],
                        "category": r.get("category"), "strict": strict, "raw": r.get("raw"),
                        "candidate_row": (r.get("candidate") or {}).get("id"),
                        "candidate_labels": ((r.get("candidate") or {}).get("labels") or [])[:3],
                        "blocking_dimensions": blocking, "buckets": buckets, "primary": pick,
                        "basis": [{"bucket": b, "dimension": d, "reason": w} for b, d, w in basis]})
    return {"rows_total": len(rows),
            "rows_hit": sum(1 for r in rows if r["strict"] == "HIT"),
            "rows_scored": sum(1 for r in rows if r["strict"] != "UNEVALUABLE"),
            "bucket_vocabulary": {b: BUCKET_MEANING[b] for b in BUCKETS},
            "priority_order": list(PRIMARY_PRIORITY),
            "blocking_gate": {k: list(v) for k, v in STRICT_ALLOWED.items()},
            "multi_label_counts": {b: multi.get(b, 0) for b in BUCKETS},
            "primary_counts": dict(primary),
            "primary_by_document": {k: dict(v) for k, v in sorted(by_doc.items())},
            "primary_by_category": {k: dict(v) for k, v in sorted(by_cat.items())},
            "sole_blocking_bucket": dict(sole),
            "non_blocking_quality_gaps": dict(gaps),
            "b09_inapplicable_demands": {"count": len(inapplicable), "rows": inapplicable[:40]},
            "rows": per_row}


def repair_counters(verdicts: list[dict]) -> dict:
    """S02.7 七组判据修复各自的可回盘计数：报告里的每个数字都从台账行重算，不写死文案。"""
    def dv(v, dim, key=None):
        res = (v.get("strict_dims") or {}).get(dim) or {}
        return res.get(key or "verdict")

    scored = [v for v in verdicts if v.get("strict_dims")]
    d4_reason = collections.Counter(str(dv(v, "D4_value_unit", "reason")) for v in scored
                                    if dv(v, "D4_value_unit"))
    digit_cls = collections.Counter()
    for v in scored:
        for k, c in (dv(v, "D4_value_unit", "excluded_digit_classes") or {}).items():
            digit_cls[k] += int(c)
    d5_excl = collections.Counter()
    for v in scored:
        for k, xs in (dv(v, "D5_conditions", "excluded_terms") or {}).items():
            d5_excl[k] += len(xs or [])
    d7_reason = collections.Counter(str(dv(v, "D7_verbatim_evidence", "reason")) for v in scored
                                    if dv(v, "D7_verbatim_evidence"))
    displaced = sorted({f"{v['view']}/{v['fact_id']}" for v in scored
                        if (v.get("pool_d1_verdicts") or {}).get("PASS")
                        and dv(v, "D1_subject_identity") != "PASS"})
    d4_verdict = collections.Counter(dv(v, "D4_value_unit") for v in scored)
    d4_na = collections.Counter(str(dv(v, "D4_value_unit", "reason"))[:70] for v in scored
                                if dv(v, "D4_value_unit") == "N_A")
    return {
        "d1_verdicts": dict(collections.Counter(dv(v, "D1_subject_identity") for v in scored)),
        "d1_no_sample_claim": sum(1 for v in scored
                                  if dv(v, "D1_subject_identity") == NO_SAMPLE_CLAIM),
        "d1_subject_from_relation": sum(1 for v in scored
                                        if dv(v, "D1_subject_identity", "subject_from_relation")),
        "d4_verdicts": dict(d4_verdict),
        "d4_na_reasons": dict(d4_na),
        "d4_excluded_digit_classes": dict(digit_cls),
        "d4_reasons": {k: c for k, c in d4_reason.items() if k},
        "d5_excluded_terms_total": dict(d5_excl),
        "d5_verdicts": dict(collections.Counter(dv(v, "D5_conditions") for v in scored)),
        "d7_verdicts": dict(collections.Counter(dv(v, "D7_verbatim_evidence") for v in scored)),
        "d7_fragment_rescues": d7_reason.get("REFERENCE_FRAGMENTS_IN_CITED_ELEMENT", 0),
        "d7_quote_not_in_ir": sorted({f"{v['view']}/{v['fact_id']}" for v in scored
                                      if dv(v, "D7_verbatim_evidence", "reason") == "QUOTE_NOT_IN_IR"}),
        "dimensionless_pass": d4_reason.get("EQUAL_AS_WRITTEN_DIMENSIONLESS", 0),
        "dimensionless_not_anchored": d4_reason.get("DIMENSIONLESS_PROPERTY_NOT_ANCHORED", 0),
        "subject_confirming_row_displaced": displaced,
    }


def migration_matrix(baseline_rows: list[dict], current_rows: list[dict]) -> dict:
    """S02.6 基线台账 vs 本轮台账的逐条迁移（同一冻结参考集、同一输入，只有判据版本不同）。"""
    base = {(r["view"], r["fact_id"]): r for r in baseline_rows}
    cur = {(r["view"], r["fact_id"]): r for r in current_rows}
    shared = sorted(set(base) & set(cur))
    moves = collections.Counter()
    dim_moves = collections.defaultdict(collections.Counter)
    loosened, tightened = [], []
    for vk in shared:
        b, c = base[vk], cur[vk]
        rank = {"REJECTED": 0, "NO_MATCH": 1, "CONFLICT": 2, "PARTIAL": 3, "HIT": 4,
                "UNEVALUABLE": 0, "MISS": 1}
        if b["strict"] != c["strict"]:
            moves[f"{b['strict']}→{c['strict']}"] += 1
            if rank.get(c["strict"], -1) > rank.get(b["strict"], -1):
                loosened.append({"view": vk[0], "fact_id": vk[1], "from": b["strict"], "to": c["strict"],
                                 "old_basis": str((b.get("strict_dims") or {}).get(
                                     "D1_subject_identity", {}).get("reason"))[:60]})
            else:
                tightened.append({"view": vk[0], "fact_id": vk[1], "from": b["strict"], "to": c["strict"],
                                  "new_basis": str((c.get("strict_dims") or {}).get(
                                      "D1_subject_identity", {}).get("reason"))[:60]})
        for dim in DIMENSIONS:
            vb = ((b.get("strict_dims") or {}).get(dim) or {}).get("verdict")
            vc = ((c.get("strict_dims") or {}).get(dim) or {}).get("verdict")
            if vb != vc:
                dim_moves[dim][f"{vb}→{vc}"] += 1
    return {"baseline_dir": str(BASELINE_DIR),
            "baseline_rows": len(baseline_rows), "current_rows": len(current_rows),
            "comparable": len(shared),
            "only_in_baseline": sorted({f"{a}/{b}" for (a, b) in set(base) - set(cur)})[:20],
            "only_in_current": sorted({f"{a}/{b}" for (a, b) in set(cur) - set(base)})[:20],
            "strict_moves": dict(moves),
            "dimension_moves": {k: dict(v) for k, v in dim_moves.items()},
            "more_permissive": loosened[:40], "more_permissive_count": len(loosened),
            "more_strict": tightened[:40], "more_strict_count": len(tightened),
            "new_strict_hits": sorted({f"{a}/{b}" for (a, b) in shared
                                       if cur[(a, b)]["strict"] == "HIT"
                                       and base[(a, b)]["strict"] != "HIT"}),
            "lost_strict_hits": sorted({f"{a}/{b}" for (a, b) in shared
                                        if base[(a, b)]["strict"] == "HIT"
                                        and cur[(a, b)]["strict"] != "HIT"})}


def controls(per_view: dict, refs: dict, prior: dict, demotions: list[dict],
             prior_demotions: list[dict], attribution: dict, disk_rows_for_ctl: list[dict],
             baseline_manifest: dict, baseline_b09_count: int) -> dict:
    checks = []

    def add(cid, desc, got, want, kind):
        checks.append({"id": cid, "kind": kind, "desc": desc, "observed": got, "expected": want,
                       "pass": got == want})

    texts = rsc.ir_raw_texts()
    exit_verdicts = per_view["U12c出口"]["verdicts"]

    # 1) 跨样品硬否决（真实缺陷样本）
    fu13 = next(r for r in refs["FU003"] if r["fact_id"] == "FU003-RF-013")
    fake_relation = {"view": "U12c出口", "kind": "RELATION", "id": "MUTANT-REL",
                     "document_id": "FU003", "labels": ["Ni-Pd/CeO2-IMP"], "subject_labels": ["Ni-Pd/CeO2-IMP"],
                     "object_labels": ["impregnation method"], "predicate": "PREPARED_BY",
                     "text": "Ni-Pd/CeO2 was prepared by impregnation", "anchors": ["FU003_p2_e0005"],
                     "quantities": quantity_set("Ni-Pd/CeO2 was prepared by impregnation"),
                     "provenance_class": "OWN_RESULT"}
    d1 = d1_subject(label_variants(fu13.get("sample")), fake_relation)
    add("CTL-1", "参考 Cu-Pd/CeO2 不得匹配到 Ni-Pd/CeO2-IMP（跨样品硬否决）",
        d1["verdict"], "FAIL", "positive")
    add("CTL-2", "否决理由必须是 CROSS_SAMPLE，不能只是词面不够像",
        d1["reason"].startswith("CROSS_SAMPLE"), True, "positive")
    comp_row = {"view": "U12c出口", "kind": "RECORD", "id": "MUTANT-COMP", "document_id": "FU003",
                "labels": ["CeO2"], "subject_labels": [], "object_labels": [], "predicate": None,
                "text": "CeO2 shows an electron enrichment", "anchors": [],
                "quantities": quantity_set("CeO2 shows an electron enrichment"),
                "provenance_class": "OWN_RESULT"}
    d1c = d1_subject(["Ni/CeO2"], comp_row)
    add("CTL-1b", "候选只写到参考的组分（CeO2 落在 Ni/CeO2 里、缺主体金属）时不得判主体同一",
        d1c["verdict"], "PARTIAL", "positive")
    add("CTL-1c", "组分包含的降级依据必须点名差异金属",
        d1c["reason"].startswith("COMPONENT_OF_REFERENCE_SAMPLE:METAL_SET_DIFFERS"), True, "positive")
    whole_row = dict(comp_row, id="MUTANT-WHOLE", labels=["Ni/CeO2 (reduced)"])
    d1w = d1_subject(["Ni/CeO2"], whole_row)
    add("CTL-1d", "元素集合与制备路线后缀都对齐的包含写法仍须判同一（负对照，防 1b 把包含一律否掉）",
        d1w["verdict"], "PASS", "negative")

    # 2) 书写等价不是冲突（PI 裁定 40 bar = 4 MPa）
    same_material = {"view": "U12c出口", "kind": "RECORD", "id": "MUTANT-EQ", "document_id": "FU003",
                     "labels": ["Cu-Pd/CeO2"], "subject_labels": [], "object_labels": [],
                     "predicate": None, "text": "reaction at 40 bar", "anchors": [],
                     "quantities": quantity_set("40 bar"), "provenance_class": "OWN_RESULT"}
    ref_bar = {"value": "4", "unit": "MPa", "fact": "run at 4 MPa"}
    ref_wrong = {"value": "1", "unit": "MPa", "fact": "run at 1 MPa"}
    add("CTL-3", "40 bar 与 4 MPa 必须判等价而不是冲突（负对照，防判据过严）",
        d4_value_unit(ref_bar, same_material)["verdict"], "PASS", "negative")
    add("CTL-4", "同量纲不同数值必须判冲突（变异对照，证明 D4 是活的）",
        d4_value_unit(ref_wrong, same_material)["reason"], "NUMERIC_CONFLICT", "positive")

    # 4b) 数值归属：没有任何分句点到该样品时，不得凭空造出该样品的数值一致或冲突
    def valued_view(row, sample_key):
        sc = sample_scoped_quantities(row, [sample_key])
        return dict(row, quantities=sc["canonical"], raw_quantities=sc["raw"], row_raw=sc["row_raw"],
                    row_quantities=quantity_set(row["text"]), quantity_scope=sc["basis"],
                    quantity_fragment=sc["fragment"])

    other_sample_row = {"view": "U12c出口", "kind": "RECORD", "id": "MUTANT-SCOPE",
                        "document_id": "DOC009", "labels": ["M49(30)"], "subject_labels": [],
                        "object_labels": [], "predicate": None,
                        "text": "The gel was aged at 50 °C for 2 h; M56(50) was crystallized for 96 h.",
                        "anchors": [], "quantities": quantity_set(
                            "The gel was aged at 50 °C for 2 h; M56(50) was crystallized for 96 h."),
                        "provenance_class": "OWN_RESULT"}
    ref_96h = {"value": "96", "unit": "h", "fact": "96 h"}
    attr = d4_value_unit(ref_96h, valued_view(other_sample_row, key("M49(30)")))
    add("CTL-4b", "分句里点不到该样品时，别处的数值不得判成该样品的数值冲突",
        attr["reason"], "VALUE_NOT_ATTRIBUTABLE_TO_SAMPLE", "negative")
    twin_row = dict(other_sample_row,
                    text="The gel was aged at 50 °C for 2 h; M49(30) was crystallized for 120 h.",
                    quantities=quantity_set("The gel was aged at 50 °C for 2 h; M49(30) was crystallized for 120 h."))
    add("CTL-4c", "同一分句确实点到该样品、且全行没有参考数值时，冲突必须照常抓出（变异对照）",
        d4_value_unit(ref_96h, valued_view(twin_row, key("M49(30)")))["reason"],
        "NUMERIC_CONFLICT", "positive")

    # 4d) 换算表没有规则的单位：按书写比，且换算失败的 0 值不得互相判等
    def material_row(row_id, doc, labels, text):
        return {"view": "U12c出口", "kind": "RECORD", "id": row_id, "document_id": doc,
                "labels": labels, "subject_labels": [], "object_labels": [], "predicate": None,
                "text": text, "anchors": [], "quantities": quantity_set(text),
                "provenance_class": "OWN_RESULT"}

    eev_same = material_row("MUTANT-EEV", "FU003", ["CeO2"], "CeO2 853.6 eV")
    eev_diff = material_row("MUTANT-EEV2", "FU003", ["CeO2"], "CeO2 900 eV")
    ref_eev = {"value": "853.6", "unit": "eV", "fact": "CeO2 853.6 eV"}
    add("CTL-4d", "eV 在换算表里塌成 0，基准量路径必须为空（防 0=0 假等）",
        bool(quantity_set("853.6 eV")), False, "positive")
    add("CTL-4d2", "换算失败的两个 eV 写法（853.6 对 900）不得判等，必须按书写判冲突（变异对照）",
        d4_value_unit(ref_eev, valued_view(eev_diff, key("CeO2")))["reason"],
        "NUMERIC_CONFLICT_AS_WRITTEN", "positive")
    add("CTL-4d3", "单位缺换算规则但写法完全一致时仍须确认为一致（负对照，防一律不评）",
        d4_value_unit(ref_eev, valued_view(eev_same, key("CeO2")))["reason"],
        "EQUAL_AS_WRITTEN", "negative")
    add("CTL-4e", "有换算规则的书写差异仍须保留（40 bar / 96 h），证明 4d 不是把所有数值丢掉（负对照）",
        bool(quantity_set("40 bar") and quantity_set("96 h")), True, "negative")
    add("CTL-4f", "同一物理量的不同写法须能被认出来（56 m2 g−1 = 56 m2/g；2 wt % = 2wt%）",
        (bool(quantity_set("56 m2 g−1")) and bool(quantity_set("2 wt %"))), True, "positive")
    add("CTL-4g", "换算表没有规则的单位（mmol）不得被凭空造出换算（负对照，防 4f 过泛）",
        bool(quantity_set("1.2 mmol")), False, "negative")
    add("CTL-4j", "mmol 与 mol 之间没有换算规则时不得跨单位判等（防 4d3 被当成换算许可）",
        d4_value_unit({"value": "1.2", "unit": "mmol", "fact": "1.2 mmol"},
                      valued_view(material_row("MUTANT-MOL", "FU003", ["CeO2"], "CeO2 with 0.0012 mol Pd"),
                                  key("CeO2")))["reason"],
        "CANDIDATE_HAS_NO_SAME_UNIT_VALUE", "negative")
    mit_row = material_row("MUTANT-MIT", "DOC009", ["M49(30)"],
                           "M56(50) was crystallized for 96 h; the batch M49(30) ran 120 h.")
    mit_ref = {"value": "96", "unit": "h", "fact": "M49(30) crystallized 96 h"}
    add("CTL-4h", "点到样品的分句给的是别的数，但全行别处写了参考值时，不得判冲突（负对照）",
        d4_value_unit(mit_ref, valued_view(mit_row, key("M49(30)")))["reason"],
        "VALUE_OUTSIDE_SAMPLE_CLAUSE", "negative")
    add("CTL-4i", "全行任何位置都没有参考值时，样品分句里的数值仍须判冲突（变异对照）",
        d4_value_unit({"value": "77", "unit": "h", "fact": "M49(30) crystallized 77 h"},
                      valued_view(mit_row, key("M49(30)")))["reason"],
        "NUMERIC_CONFLICT", "positive")
    add("CTL-4k", "句号仍须拆句：别句里的相等数值不得归属到样品分句（变异对照，防 4d3 把分句规则关掉）",
        d4_value_unit(ref_eev,
                      valued_view(material_row("MUTANT-SENT", "FU003", ["CeO2"],
                                               "CeO2 XPS 900 eV. Other oxide 853.6 eV."),
                                  key("CeO2")))["reason"],
        "NUMERIC_CONFLICT_AS_WRITTEN", "positive")
    add("CTL-4l", "全行没有分句点到参考样品时，书写比对的数值不得判成该样品的冲突",
        d4_value_unit(ref_eev,
                      valued_view(material_row("MUTANT-UNATTR", "FU003", ["Ni-Pd/CeO2"],
                                               "Ni-Pd/CeO2 XPS 900 eV. CeO2 support 853.6 eV."),
                                  key("Cu-Pd/CeO2")))["reason"],
        "VALUE_NOT_ATTRIBUTABLE_TO_SAMPLE", "negative")
    add("CTL-4m", "点到参考样品的分句给了不同 eV 数值时，书写冲突必须照常抓出（变异对照）",
        d4_value_unit(ref_eev,
                      valued_view(material_row("MUTANT-ATTR", "FU003", ["Cu-Pd/CeO2"],
                                               "Cu-Pd/CeO2 XPS 900 eV."),
                                  key("Cu-Pd/CeO2")))["reason"],
        "NUMERIC_CONFLICT_AS_WRITTEN", "positive")
    amb_ref = {"value": "40 / 10 / 800", "unit": "mg / mL / rpm"}
    add("CTL-22", "参考把多个数值与多个单位并列书写时不得按相邻硬配对，须记未核验（不判冲突也不判一致）",
        d4_value_unit(amb_ref,
                      valued_view(material_row("MUTANT-AMB", "FU003", ["Cu-Pd/CeO2"],
                                               "Cu-Pd/CeO2 999 mg"),
                                  key("Cu-Pd/CeO2")))["verdict"],
        "UNCHECKED", "negative")
    add("CTL-22b", "同一候选行配单值参考时，书写冲突必须照常抓出（变异对照，防 22 把所有数值判成未核验）",
        d4_value_unit({"value": "40", "unit": "mg"},
                      valued_view(material_row("MUTANT-AMB2", "FU003", ["Cu-Pd/CeO2"],
                                               "Cu-Pd/CeO2 999 mg"),
                                  key("Cu-Pd/CeO2")))["reason"],
        "NUMERIC_CONFLICT_AS_WRITTEN", "positive")
    add("CTL-22c", "数值自带单位（140 °C, 2 MPa, 1.5 h）时配对无歧义，不得被 22 一并算成未核验（负对照）",
        d4_value_unit({"value": "140 °C, 2 MPa, 1.5 h", "unit": "°C / MPa / h"},
                      valued_view(material_row("MUTANT-INLINE", "FU003", ["Cu-Pd/CeO2"],
                                               "Cu-Pd/CeO2 at 140 °C"),
                                  key("Cu-Pd/CeO2")))["reason"],
        "EQUAL_IN_BASE_UNITS", "negative")
    amb_ids = {r["fact_id"] for rs in refs.values() for r in rs if ambiguous_reference_pairing(r)}
    add("CTL-23", "并列多值参考条目在任一视图都不得落到 CONFLICT（本轮修复在真实数据面上的复验）",
        sorted({v["fact_id"] for b in per_view.values() for v in b["verdicts"]
                if v["strict"] == "CONFLICT" and v["fact_id"] in amb_ids}), [], "positive")
    bare = [v["fact_id"] for b in per_view.values() for v in b["verdicts"] if v["strict"] == "CONFLICT"
            for d4 in [(v.get("strict_dims") or {}).get("D4_value_unit") or {}]
            if d4.get("quantity_scope") != "SAMPLE_SCOPED_FRAGMENT"
            or not d4.get("reference") or not d4.get("candidate")]
    add("CTL-24", "每条 CONFLICT 都必须带「样品分句归属 + 参考数值 + 候选数值」，否则不许宣称冲突",
        bare, [], "positive")

    # 3) 逐字证据维度必须是活的：先找一条参考原句确实落在某元素里的事实
    live = None
    for doc, rs in refs.items():
        doc_texts = texts.get(doc) or {}
        for r in rs:
            needle = norm_of(str(((r.get("evidence") or {}).get("quote"))
                                 or r.get("fact") or ""))[0].strip()[:120]
            if len(needle) < 20:
                continue
            for aid, raw in doc_texts.items():
                if needle in norm_of(raw)[0]:
                    live = (doc, r["fact_id"], aid,
                            [a for a in doc_texts if a != aid and needle not in norm_of(doc_texts[a])[0]][:1])
                    break
            if live:
                break
        if live:
            break
    if not live:
        add("CTL-5", "找不到任何一条参考原句能落在 IR 元素里：D7 判据无法验证",
            "NO_LIVE_D7_CASE", "LIVE_D7_CASE", "positive")
    else:
        l_doc, l_fid, l_aid, l_others = live
        l_ref = next(r for r in refs[l_doc] if r["fact_id"] == l_fid)
        live_cand = {"view": "U12c出口", "kind": "RECORD", "id": "MUTANT-LIVE", "document_id": l_doc,
                     "labels": [], "subject_labels": [], "object_labels": [], "predicate": None,
                     "text": "", "anchors": [l_aid], "quantities": [], "provenance_class": "OWN_RESULT"}
        pos = d7_evidence(l_ref, live_cand, texts)
        add("CTL-5a", f"参考原句确实落在被引元素 {l_aid} 时，D7 必须判 PASS",
            pos["verdict"], "PASS", "positive")
        add("CTL-5b", "PASS 附带的 verbatim_slice 必须是 IR 原文的真实子串（不得是启发式截取）",
            bool(pos.get("verbatim_slice")) and pos["verbatim_slice"] in (texts[l_doc][l_aid] or ""),
            True, "positive")
        if l_others:
            mutant = dict(live_cand, anchors=l_others)
            add("CTL-5c", "把承载原句的元素换成不含该句的元素（变异对照），D7 必须不再 PASS",
                d7_evidence(l_ref, mutant, texts)["verdict"] != "PASS", True, "positive")

    r047 = next((v for v in exit_verdicts if v["fact_id"] == "DOC009-RF-047"), {})
    r047_dims = (r047.get("strict_dims") or {})
    r047_d7 = r047_dims.get("D7_verbatim_evidence") or {}
    add("CTL-6", "已知伪命中 DOC009-RF-047 在严格口径下必须降级，不得仍记 HIT",
        r047.get("strict") != "HIT", True, "positive")
    add("CTL-6b", "降级必须由具名维度证据支撑，不能只给一个总分",
        bool(r047.get("failing_dimensions")), True, "positive")
    if r047_d7.get("verdict") == "PASS":
        add("CTL-6c", "DOC009-RF-047 的 D7 PASS 必须带 IR 原文里真实存在的子串",
            r047_d7.get("verbatim_slice")
            in (texts.get("DOC009") or {}).get(r047_d7.get("element_id"), ""), True, "positive")
    else:
        add("CTL-6c", "DOC009-RF-047 的 D7 未通过时必须给出不通过理由",
            bool(r047_d7.get("reason")), True, "positive")

    # 4) 关系方向翻转必须被抓到
    flipped = {"view": "U12c出口", "kind": "RELATION", "id": "MUTANT-FLIP", "document_id": "FU003",
               "labels": ["impregnation", "Cu-Pd/CeO2"], "subject_labels": ["impregnation"],
               "object_labels": ["Cu-Pd/CeO2"], "predicate": "PREPARED_BY",
               "text": "impregnation prepared Cu-Pd/CeO2", "anchors": ["FU003_p2_e0005"],
               "quantities": [], "provenance_class": "OWN_RESULT"}
    add("CTL-7", "主客体互换的关系边必须判 DIRECTION_FLIPPED 而非一致",
        d2_relation(fu13, flipped)["reason"], "DIRECTION_FLIPPED", "positive")

    # 5) 外部引用不得当作本文结果
    ext = {"view": "U12c出口", "kind": "RECORD", "id": "MUTANT-EXT", "document_id": "FU003",
           "labels": ["Cu-Pd/CeO2"], "subject_labels": [], "object_labels": [], "predicate": None,
           "text": "Cu-Pd/CeO2 was prepared by impregnation", "anchors": ["FU003_p2_e0005"],
           "quantities": [], "provenance_class": "EXTERNAL_CITATION"}
    add("CTL-8", "被 T04 判为外部文献引用的记录，来源维度必须否决",
        d6_sample_source(fu13, ext)["reason"], "SOURCE_MISMATCH", "positive")

    # 6) 严格 HIT 必须有可回盘的逐字证据；标签必须与维度证据一致
    for view, block in per_view.items():
        ungrounded, mislabelled = [], []
        for v in block["verdicts"]:
            dims = v.get("strict_dims") or {}
            d7 = dims.get("D7_verbatim_evidence") or {}
            if v["strict"] == "HIT":
                raw = (texts.get(v["document_id"]) or {}).get(d7.get("element_id"), "")
                if d7.get("verdict") != "PASS" or not d7.get("verbatim_slice") \
                        or d7["verbatim_slice"] not in raw:
                    ungrounded.append(v["fact_id"])
            if v["strict"] == "REJECTED" and not v.get("hard_block_reasons"):
                mislabelled.append(v["fact_id"])
            if v["strict"] == "CONFLICT" and (dims.get("D4_value_unit") or {}).get("reason") \
                    not in ("NUMERIC_CONFLICT", "NUMERIC_CONFLICT_AS_WRITTEN"):
                mislabelled.append(v["fact_id"])
        add(f"CTL-9:{view}", f"{view} 每个严格 HIT 都必须附 IR 原文里真实存在的子串", ungrounded, [],
            "positive")
        add(f"CTL-10:{view}", "REJECTED 必须记硬否决理由、CONFLICT 必须记数值冲突证据", mislabelled, [],
            "positive")
        add(f"CTL-10b:{view}", "两口径不嵌套的条数必须落进 summary（严格 HIT 但宽松未 HIT）",
            block["summary"].get("strict_hit_not_loose"),
            sum(1 for v in block["verdicts"] if v["strict"] == "HIT" and v["raw"] != "HIT"), "positive")

    # 7) 每条评分都要留维度证据，且分区计数守恒
    scored_rows = [v for b in per_view.values() for v in b["verdicts"] if v["strict"] != "UNEVALUABLE"]
    add("CTL-11", "每个可评参考事实都必须带七维逐维判定",
        sorted({len(v["strict_dims"]) for v in scored_rows if v.get("strict_dims")}), [7], "positive")
    for view, block in per_view.items():
        counts = {k: v for k, v in block["summary"]["strict"].items() if k != "UNEVALUABLE"}
        add(f"CTL-12:{view}", f"{view} 严格分区计数之和必须等于可评参考事实数",
            sum(counts.values()), block["summary"]["evaluable_facts"], "positive")
        raw_counts = {k: v for k, v in block["summary"]["raw"].items() if k != "UNEVALUABLE"}
        add(f"CTL-13:{view}", f"{view} 宽松分区计数之和必须等于可评参考事实数",
            sum(raw_counts.values()), block["summary"]["evaluable_facts"], "positive")

    # 8) 三处已知伪 HIT 必须全部降级，且降级理由可回溯
    for fid in ("FU003-RF-013", "FU003-RF-014", "DOC009-RF-047"):
        prior_verdict = (prior.get(fid) or {}).get("verdict")
        row = next((v for v in per_view["U12c出口"]["verdicts"] if v["fact_id"] == fid), None)
        add(f"CTL-14:{fid}", "U12b 曾判 HIT 的已知伪命中必须在严格口径下降级",
            (prior_verdict == "HIT") and (row or {}).get("strict") != "HIT", True, "positive")
    exit_by_id = {v["fact_id"]: v for v in exit_verdicts}
    prior_hit = {fid for fid, row in prior.items() if row.get("verdict") == "HIT"}
    listed = {d["fact_id"] for d in prior_demotions if d["view"] == "U12c出口"}
    unaccounted = sorted(fid for fid in prior_hit
                         if fid in exit_by_id
                         and exit_by_id[fid]["strict"] not in ("HIT", "UNEVALUABLE")
                         and fid not in listed)
    add("CTL-15", "U12b 记过 HIT 的事实必须完整落入 仍严格成立 / 已列降级 / 不可评 三类，不得静默漏项",
        unaccounted, [], "positive")
    add("CTL-15b", "降级清单只能包含 U12b 确实记过 HIT 的事实（不得凭空降级）",
        sorted(d["fact_id"] for d in prior_demotions
               if (prior.get(d["fact_id"]) or {}).get("verdict") != "HIT"), [], "positive")
    add("CTL-15c", "仍判严格 HIT 的事实不得出现在降级清单里",
        sorted(fid for fid in listed if (exit_by_id.get(fid) or {}).get("strict") == "HIT"), [],
        "positive")

    # 9) 精确率侧分桶：与召回侧选择的候选集合交叉对账
    for view, block in per_view.items():
        prec = block["precision"]
        chosen = {v["candidate"]["id"] for v in block["verdicts"] if v.get("candidate")}
        add(f"CTL-16:{view}", f"{view} 精确率侧 MATCHED_REFERENCE 桶必须等于召回侧选中的候选行数",
            prec["buckets"].get("MATCHED_REFERENCE", 0),
            len(chosen & {r["id"] for r in block["rows"]}), "positive")
        add(f"CTL-16b:{view}", f"{view} 精确率分桶之和必须等于候选行总数（每行只落一桶）",
            prec["rows_total"], len(block["rows"]), "positive")

    # 10) 冻结参考集原样使用
    add("CTL-17", "冻结参考集事实数必须等于 U12b 台账记录的 177 条",
        sum(len(v) for v in refs.values()), 177, "positive")
    # 10b) 硬否决只能否决"跨样品候选"，不能掩盖同文档里存在的合格候选
    for view, block in per_view.items():
        bad = [v["fact_id"] for v in block["verdicts"]
               if v["strict"] == "REJECTED" and v.get("usable_candidates")]
        add(f"CTL-19:{view}", f"{view} REJECTED 只能出现在没有任何未被硬否决候选的事实上", bad, [],
            "positive")
    # 11) 融合表 identifier 冲突必须可见（消歧后缀只是记账，不是修复）
    for view, block in per_view.items():
        collided = sorted({r["source_id"] for r in block["rows"] if r.get("id_collision")})
        add(f"CTL-18:{view}", f"{view} 业务 id 重复的行数必须写进 summary，不得靠后缀悄悄抹平",
            block["summary"].get("duplicate_source_ids"), len(collided), "positive")
    # 12) 严格七维必须「可满足」：用参考事实自己构造一条完全自洽的候选行去打火门
    #     （只作判据自检，不进任何评分台账，也不回填抽取）
    firing, probes = [], 0
    for doc, rs in refs.items():
        for r in rs:
            ev = r.get("evidence") or {}
            aid, quote = ev.get("element_id"), str(ev.get("quote") or "")
            raw = (texts.get(doc) or {}).get(aid)
            nd = norm_of(quote)[0].strip()[:120] if quote else ""
            if not raw or not r.get("sample") or len(nd) < 20 or nd not in norm_of(raw)[0]:
                continue
            _, _, obj = split_relation(r.get("relation"))
            body = " ".join(str(x) for x in (quote, r.get("fact"), r.get("condition"),
                                             r.get("property"), obj) if x)
            labels = (label_variants(r.get("sample")) + label_variants(obj)
                      + label_variants(r.get("property")))
            probe = {"view": "SELF-TEST", "kind": "RECORD", "id": f"PROBE-{r['fact_id']}",
                     "source_id": f"PROBE-{r['fact_id']}", "document_id": doc, "labels": labels,
                     "subject_labels": [], "object_labels": [], "predicate": None,
                     "text": body, "anchors": [aid], "quantities": quantity_set(body),
                     "provenance_class": "OWN_RESULT"}
            probes += 1
            res = judge(r, probe, texts)
            if res["strict_ok"]:
                firing.append((doc, r["fact_id"], r, probe))
    add("CTL-20", "严格七维必须可满足：自洽探针（原文引句+该样品+该数值）至少要打火成功一次，"
                  f"否则严格口径的全部 MISS 都没有意义（探针 {probes} 条）",
        bool(firing), True, "positive")
    add("CTL-20c", "自洽探针打火率不得低于 30%：探针是用参考事实自身的样品写法、原文引句和数值构造的，"
                   "打火率塌下去说明某一维被做成了恒假门，而不是判据变严",
        len(firing) * 10 >= probes * 3, True, "positive")

    def scrub_factory(samps):
        def scrub(x):
            t = str(x)
            for s in samps:
                t = t.replace(s, "ZZZ-OTHER")
            return t
        return scrub

    survivors = []
    for doc, fid, r, probe in firing:
        samps = label_variants(r.get("sample"))
        scrub = scrub_factory(samps)
        mutated = dict(probe, labels=[scrub(l) for l in probe["labels"]],
                       text=scrub(probe["text"]) + " ZZZ-OTHER",
                       quantities=quantity_set(scrub(probe["text"])))
        if judge(r, mutated, texts)["strict_ok"]:
            survivors.append(fid)
    add("CTL-20b", "把自洽探针里所有样品写法都换成 ZZZ-OTHER，七维必须全部不再站住（变异对照，"
                   "证明 D1 主体同一性真的在把关）",
        survivors, [], "positive")
    rf27 = next(r for r in refs["FU003"] if r["fact_id"] == "FU003-RF-027")
    txt27 = ("CeO2 suggests an electron enrichment at the Ni nanoparticles "
             "by electron transfer from the reduced support.")
    comp27 = {"view": "T03融合表", "kind": "FACT", "id": "MUTANT-RF27-COMP",
              "source_id": "MUTANT-RF27-COMP", "document_id": "FU003", "labels": ["CeO2"],
              "subject_labels": [], "object_labels": [], "predicate": None,
              "text": txt27, "anchors": ["FU003_p4_e0001"], "quantities": quantity_set(txt27),
              "provenance_class": "OWN_RESULT"}
    add("CTL-25", "候选只写到参考样品的组分（参考 Ni/CeO2 对候选 CeO2）时，逐字证据站住也不得记严格成立（真实缺陷样本）",
        judge(rf27, comp27, texts)["strict_ok"], False, "positive")
    whole27 = dict(comp27, id="MUTANT-RF27-WHOLE", source_id="MUTANT-RF27-WHOLE",
                   labels=["Ni/CeO2", "CeO2"])
    add("CTL-25b", "同一候选把样品写成参考的 Ni/CeO2 时七维必须站住（变异对照，防 25 把 D1 门做成恒假）",
        judge(rf27, whole27, texts)["strict_ok"], True, "negative")
    bad_subject_hit = sorted({f"{v['view']}/{v['fact_id']}" for b in per_view.values() for v in b["verdicts"]
                             if v["strict"] == "HIT"
                             and ((v.get("strict_dims") or {}).get("D1_subject_identity") or {})
                             .get("verdict") != "PASS"})
    add("CTL-26", "两视图里任何严格 HIT 的 D1 主体同一性都必须是 PASS（本轮修复在真实数据面上的复验）",
        bad_subject_hit, [], "positive")
    wrong_bucket = sorted({f"{v['view']}/{v['fact_id']}→{v['strict']}" for b in per_view.values()
                           for v in b["verdicts"]
                           if v.get("strict_dims") and v["strict"] != "HIT"
                           and strict_ok_without_d1(v["strict_dims"])
                           and ((v["strict_dims"].get("D1_subject_identity") or {}).get("verdict") != "PASS")
                           and v["strict"] in ("REJECTED", "CONFLICT")})
    add("CTL-27", "只差主体同一性一维的条目必须停在 PARTIAL/NO_MATCH，不得塞进 REJECTED/CONFLICT"
                  "（D1 没判 FAIL 就不是跨样品否决，错桶等于伪造否决）",
        wrong_bucket, [], "positive")

    # ============ F1–F7 逐条修复的正面 / 负面 / 变异对照（夹具用独立 document_id，不碰真实台账）============
    fake_texts = {"CTLFAKE": {
        "CTLFAKE_e1": ("Table entry: Ni/CeO2 catalyst   calcined at 500 C   CO2 conversion 82 %"),
        "CTLFAKE_e2": "An unrelated line about a centrifuge tube and a membrane filter.",
        "CTLFAKE_e3": ("The Ni/CeO2 catalyst was calcined in air at 600 C for 6 h; "
                       "the methane flow was 30 mL/min."),
        "CTLFAKE_e4": ("Ni/CeO2 catalyst shows a CO2 conversion of 82 % after calcination at 500 C "
                       "for 4 h in a flowing hydrogen stream."),
        "CTLFAKE_e5": "CeO2 carrier was examined after reduction; nothing else is stated here.",
    }}

    def fake_ref(**kw):
        base = {"fact_id": "CTL-REF", "document_id": "CTLFAKE", "category": "PERFORMANCE",
                "sample": "Ni/CeO2", "property": "", "value": "", "unit": "", "condition": "",
                "relation": "", "fact": "Ni/CeO2 catalyst", "notes": "",
                "evidence": {"element_id": "CTLFAKE_e1", "quote": "Ni/CeO2 catalyst"}}
        return {**base, **kw}

    def fake_row(labels, text, *, anchors=("CTLFAKE_e1",), kind="RECORD", row_id="CTL-ROW",
                 predicate=None, subject=None, obj=None, provenance="OWN_RESULT"):
        return {"view": "U12c出口", "kind": kind, "id": row_id, "source_id": row_id,
                "document_id": "CTLFAKE", "labels": list(labels),
                "subject_labels": [subject] if subject else [],
                "object_labels": [obj] if obj else [], "predicate": predicate,
                "text": text, "anchors": list(anchors), "quantities": quantity_set(text),
                "provenance_class": provenance}

    # F1：参考没写样品字段时按关系三元组主语补主体，但属性名绝不能当主体
    r_f1 = fake_ref(sample="", relation="Ni/CeO2 —PREPARED_BY→ impregnation method",
                    fact="Ni/CeO2 was prepared by impregnation",
                    evidence={"element_id": "CTLFAKE_e5",
                              "quote": "CeO2 carrier was examined after reduction"})
    j_f1 = judge(r_f1, fake_row(["Ni/CeO2"], "Ni/CeO2 catalyst", row_id="CTL-ROW-F1"), fake_texts)
    add("CTL-28", "参考缺 sample 字段时，关系主语（写得像样品名）可补为主体并判同一",
        (j_f1["dims"]["D1_subject_identity"]["verdict"],
         j_f1["dims"]["D1_subject_identity"].get("subject_from_relation")),
        ("PASS", True), "positive")
    r_f1b = fake_ref(sample="", relation="Pd loading —CONTROLS→ hydrogen uptake",
                     fact="Higher Pd loading lowers the hydrogen uptake",
                     evidence={"element_id": "CTLFAKE_e5",
                               "quote": "CeO2 carrier was examined after reduction"})
    j_f1b = judge(r_f1b, fake_row(["Ni/CeO2"], "Ni/CeO2 catalyst", row_id="CTL-ROW-F1B"), fake_texts)
    add("CTL-28b", "「Pd loading」这类带元素符号的属性名不得被补成主体（FU003-RF-061 泄漏的永久防护）",
        [looks_like_sample_name(x) for x in ("Pd loading", "Ni/CeO2", "M56(30)", "CO2 conversion")],
        [False, True, True, False], "positive")
    add("CTL-28c", "属性名当主语时 D1 不得判 PASS（变异对照，防 28 的回退通道被泛化）",
        j_f1b["dims"]["D1_subject_identity"]["verdict"] == "PASS", False, "positive")

    # F2：候选未声明样品 → 第三态，既不钉死也不放行；真跨样品仍必须否决
    j_f2 = judge(fake_ref(sample="Ni/CeO2", value="82", unit="", property="CO2 conversion",
                          fact="CO2 conversion of 82 %"),
                 fake_row(["CO2 conversion"], "CO2 conversion of 82 % measured",
                          anchors=("CTLFAKE_e2",), row_id="CTL-ROW-F2"), fake_texts)
    add("CTL-29", "候选行只写测量名、没声明样品时 D1 记 NO_SAMPLE_CLAIM（不是跨样品，也不是放行）",
        j_f2["dims"]["D1_subject_identity"]["verdict"], NO_SAMPLE_CLAIM, "positive")
    add("CTL-29b", "未声明样品的候选行不得被当成主体硬否决（不进 hard_blocks、也不记严格成立）",
        (j_f2["hard_blocks"], j_f2["strict_ok"]), ([], False), "positive")
    j_f2c = judge(fake_ref(sample="Ni/CeO2", relation="Ni/CeO2 —PREPARED_BY→ impregnation method",
                           fact="Ni/CeO2 was prepared by impregnation"),
                  fake_row(["Cu-Pd/CeO2-IMP"], "Cu-Pd/CeO2-IMP was prepared by impregnation",
                           row_id="CTL-ROW-F2C"), fake_texts)
    add("CTL-29c", "真跨样品（参考 Ni/CeO2 对候选 Cu-Pd/CeO2-IMP）仍必须硬否决"
                   "（负对照，防 F2 把 D1 门放空）",
        (j_f2c["dims"]["D1_subject_identity"]["verdict"], j_f2c["hard_blocks"]),
        ("FAIL", ["D1_subject_identity"]), "negative")
    bad_bucket2 = sorted({f"{v['view']}/{v['fact_id']}" for b in per_view.values()
                          for v in b["verdicts"]
                          if ((v.get("strict_dims") or {}).get("D1_subject_identity") or {})
                          .get("verdict") == NO_SAMPLE_CLAIM and v["strict"] == "REJECTED"})
    add("CTL-29d", "真实台账里 D1 未声明样品的条目一律不得落在 REJECTED 桶（错桶等于伪造否决）",
        bad_bucket2, [], "positive")

    # F3：化学式下标 / 型号 / 图号不是测量值
    for cid, val, cls in (("CTL-30", "Ni2", "formula_subscript"),
                          ("CTL-30b", "MCM-49", "model_code"),
                          ("CTL-30c", "Fig. 3", "locator")):
        got = d4_value_unit(fake_ref(value=val, unit="", property=""),
                            fake_row(["Ni/CeO2"], fake_texts["CTLFAKE"]["CTLFAKE_e4"]))
        add(cid, f"参考数值写法只有{CLASS_NOTE[cls]}时数值维度记不适用，不拿去配对也不判冲突",
            (got["verdict"], (got.get("excluded_digit_classes") or {}).get(cls)),
            ("N_A", 1), "positive")
    j_f3n = judge(fake_ref(value="500", unit="°C", fact="calcined at 500 °C",
                           evidence={"element_id": "CTLFAKE_e3",
                                     "quote": "The Ni/CeO2 catalyst was calcined in air at 600 C"}),
                  fake_row(["Ni/CeO2"], fake_texts["CTLFAKE"]["CTLFAKE_e3"],
                           anchors=("CTLFAKE_e3",), row_id="CTL-ROW-F3N"), fake_texts)
    add("CTL-30d", "参考是真测量值时候选侧不同数值仍必须判冲突（负对照，F3 的不适用不是免检）",
        j_f3n["dims"]["D4_value_unit"]["reason"], "NUMERIC_CONFLICT", "negative")

    # F4：无量纲一致要同时满足「分句点到样品 + 属性名在场 + 数值相同」
    j_f4 = judge(fake_ref(value="82", unit="", property="CO2 conversion",
                          fact="CO2 conversion of 82 %",
                          evidence={"element_id": "CTLFAKE_e4",
                                    "quote": "Ni/CeO2 catalyst shows a CO2 conversion of 82 %"}),
                 fake_row(["Ni/CeO2"], fake_texts["CTLFAKE"]["CTLFAKE_e4"],
                          anchors=("CTLFAKE_e4",), row_id="CTL-ROW-F4"), fake_texts)
    add("CTL-31", "无量纲数值按书写一致放行（参考 82 对抽取 82 %），三个条件齐备才算成立",
        j_f4["dims"]["D4_value_unit"]["reason"], "EQUAL_AS_WRITTEN_DIMENSIONLESS", "positive")
    j_f4b = judge(fake_ref(value="82", unit="", property="CO2 conversion",
                           fact="CO2 conversion of 82 %"),
                  fake_row(["Ni/CeO2"], "Ni/CeO2 was calcined at 82 °C for 4 h",
                           anchors=("CTLFAKE_e2",), row_id="CTL-ROW-F4B"), fake_texts)
    add("CTL-31b", "候选把同一个数字写成带量纲单位（82 °C）时不得算比值一致（跨量纲防护）",
        j_f4b["dims"]["D4_value_unit"]["reason"], "CANDIDATE_HAS_NO_SAME_DIMENSIONLESS_VALUE",
        "negative")
    j_f4c = judge(fake_ref(value="82", unit="", property="CO2 conversion",
                           fact="CO2 conversion of 82 %"),
                  fake_row(["Ni/CeO2"], "Ni/CeO2 has a Ni content of 82 % after reduction",
                           anchors=("CTLFAKE_e2",), row_id="CTL-ROW-F4C"), fake_texts)
    add("CTL-31c", "候选行没写该属性名时，裸数字相同也不判一致（属性锚定缺失记部分成立）",
        j_f4c["dims"]["D4_value_unit"]["reason"], "DIMENSIONLESS_PROPERTY_NOT_ANCHORED", "positive")

    # F5：图表定位号与散文泛词不是实验条件；真实参数词永不被排除；词形变体要认出
    j_f5 = judge(fake_ref(condition="as shown in Figure 5", fact="Ni/CeO2 catalyst",
                           evidence={"element_id": "CTLFAKE_e5",
                                     "quote": "CeO2 carrier was examined after reduction"}),
                 fake_row(["Ni/CeO2"], fake_texts["CTLFAKE"]["CTLFAKE_e5"], row_id="CTL-ROW-F5"),
                 fake_texts)
    add("CTL-32", "条件字段只写图号与散文泛词时记不适用，并把排除项逐条留痕",
        (j_f5["dims"]["D5_conditions"]["verdict"],
         bool((j_f5["dims"]["D5_conditions"].get("excluded_terms") or {}).get("locator")),
         bool((j_f5["dims"]["D5_conditions"].get("excluded_terms") or {}).get("prose"))),
        ("N_A", True, True), "positive")
    j_f5b = judge(fake_ref(condition="calcined in flowing hydrogen at 500 °C",
                           fact="Ni/CeO2 was calcined in air at 600 C",
                           evidence={"element_id": "CTLFAKE_e3",
                                     "quote": "The Ni/CeO2 catalyst was calcined in air at 600 C"}),
                  fake_row(["Ni/CeO2"], fake_texts["CTLFAKE"]["CTLFAKE_e3"],
                           anchors=("CTLFAKE_e3",), row_id="CTL-ROW-F5B"), fake_texts)
    d5b = j_f5b["dims"]["D5_conditions"]
    add("CTL-32b", "真实实验参数词（hydrogen）永不被排除项吞掉：条件缺失仍须点名（负对照）",
        (d5b["verdict"] != "N_A",
         any(str(m.get("need")) == "hydrogen" for m in d5b.get("missing") or []),
         not any(d5b.get("excluded_terms", {}).get(k) for k in ("locator", "prose"))),
        (True, True, True), "negative")
    j_f5c = judge(fake_ref(condition="XRD characterization of the fresh sample",
                           fact="Ni/CeO2 was characterized by XRD",
                           evidence={"element_id": "CTLFAKE_e5",
                                     "quote": "CeO2 carrier was examined after reduction"}),
                  fake_row(["Ni/CeO2"], "The Ni/CeO2 catalyst was characterized by XRD",
                           row_id="CTL-ROW-F5C"), fake_texts)
    add("CTL-32c", "参考写 characterization、抽取写 characterized 时必须认出同一条件词（词形变体）",
        any(isinstance(s, dict) and str(s.get("basis", "")).startswith("STEM_MATCH")
            for s in j_f5c["dims"]["D5_conditions"].get("satisfied") or []), True, "positive")
    add("CTL-32d", "词形变体不得把不同化学品并成同一个词（hydrogen/methane 都不能命中 hydrolysis/methanol）",
        [word_with_tail_hits(s, "hydrolysis and methanol were used", DERIVED_TAILS)
         for s in stem_variants("hydrogen") + stem_variants("methane")],
        [0] * (len(stem_variants("hydrogen")) + len(stem_variants("methane"))), "negative")
    add("CTL-32d2", "同一套词尾白名单仍须认出真实屈折（characterization 对 characterized）",
        word_with_tail_hits("characteriz", "the catalyst was characterized by XRD", DERIVED_TAILS) > 0,
        True, "positive")

    # F6：表格行式原句按片段回盘；挂错元素不得算通过；IR 里找不到要披露
    frag_ref = fake_ref(evidence={"element_id": "CTLFAKE_e1",
                                  "quote": "Ni/CeO2 catalyst | calcined at 500 C | "
                                           "CO2 conversion 82 %"})
    j_f6 = judge(frag_ref, fake_row(["Ni/CeO2"], fake_texts["CTLFAKE"]["CTLFAKE_e1"],
                                    row_id="CTL-ROW-F6"), fake_texts)
    add("CTL-33", "表格行式参考原句按片段逐段回盘：全部片段落在候选自己引用的元素里才算证据成立",
        j_f6["dims"]["D7_verbatim_evidence"]["reason"],
        "REFERENCE_FRAGMENTS_IN_CITED_ELEMENT", "positive")
    j_f6a = judge(fake_ref(evidence={"element_id": "CTLFAKE_e1",
                                     "quote": "Ni/CeO2 catalyst   calcined at 500 C   "
                                              "CO2 conversion 82 %"}),
                  fake_row(["Ni/CeO2"], fake_texts["CTLFAKE"]["CTLFAKE_e1"],
                           row_id="CTL-ROW-F6A"), fake_texts)
    add("CTL-33a", "单元格用空格相连的写法能整句连续回盘时按整句成立（片段判据只在整句不连续时接手）",
        j_f6a["dims"]["D7_verbatim_evidence"]["reason"],
        "REFERENCE_QUOTE_IN_CITED_ELEMENT", "positive")
    j_f6b = judge(frag_ref, fake_row(["Ni/CeO2"], fake_texts["CTLFAKE"]["CTLFAKE_e5"],
                                     anchors=("CTLFAKE_e5",), row_id="CTL-ROW-F6B"), fake_texts)
    add("CTL-33b", "同样内容挂到不含该原句的元素上时不得算证据成立（变异对照）",
        j_f6b["dims"]["D7_verbatim_evidence"]["verdict"], "PARTIAL", "negative")
    add("CTL-33c", "片段齐备但落在别的元素里时必须点名那个元素，供专家分辨是绑定错而非内容错",
        bool(j_f6b["dims"]["D7_verbatim_evidence"].get("found_in_elements")), True, "positive")
    j_f6d = judge(fake_ref(evidence={"element_id": "CTLFAKE_e2",
                                     "quote": "a nonexistent sentence about a rotary evaporator bath"}),
                  fake_row(["Ni/CeO2"], fake_texts["CTLFAKE"]["CTLFAKE_e2"],
                           anchors=("CTLFAKE_e2",), row_id="CTL-ROW-F6D"), fake_texts)
    add("CTL-33d", "参考引句在 IR 全文都回盘不到时必须记参考侧缺陷，不据此判抽取错误",
        j_f6d["dims"]["D7_verbatim_evidence"]["reason"], "QUOTE_NOT_IN_IR", "positive")

    # F7 + 归因：冻结口径的门要能从盘上复算，归因不得有空桶或凭空计数
    gate_violations, unexplained = [], []
    for r in disk_rows_for_ctl:
        dims = r.get("strict_dims") or {}
        if r["strict"] == "HIT" and (blocking_dims(dims) or r.get("hard_blocks")):
            gate_violations.append(f"{r['view']}/{r['fact_id']}")
        if r["strict"] not in ("HIT", "UNEVALUABLE") and r.get("pool_size") and not blocking_dims(dims):
            unexplained.append(f"{r['view']}/{r['fact_id']}")
    add("CTL-34", "从盘上重算：任何 strict=HIT 的行七个门都必须真的成立（口径冻结的可执行定义）",
        sorted(gate_violations), [], "positive")
    add("CTL-34b", "从盘上重算：未严格成立且有候选池的行必须至少有一个挡门维度（不得有说不清的失败）",
        sorted(unexplained), [], "positive")
    add("CTL-34c", "本轮判据版本必须与基线不同（同版本重跑不得冒充修复）",
        RULER_VERSION != str(baseline_manifest.get("ruler_version") or ""), True, "positive")
    recount_multi = collections.Counter(b for row in attribution["rows"] for b in row["buckets"])
    add("CTL-35", "归因的多标签计数必须与逐行明细逐桶相等（报告数字不得写死）",
        {b: c for b, c in recount_multi.items() if c},
        {b: c for b, c in attribution["multi_label_counts"].items() if c}, "positive")
    add("CTL-35b", "每条未严格成立的可评行都必须落进至少一个成因桶（归因不得留黑洞）",
        sorted({f"{r['view']}/{r['fact_id']}" for r in attribution["rows"]
                if r["strict"] != "HIT" and not r["buckets"]}), [], "positive")
    add("CTL-36", "修复后本轮台账里「门要求了参考不适用字段」的条目必须为 0（F3/F5 的复验）",
        attribution["b09_inapplicable_demands"]["count"], 0, "positive")
    add("CTL-36b", "同一个不适用探测器必须在基线台账上打火成功（证明 CTL-36 不是恒真的空检）",
        baseline_b09_count > 0, True, "positive")
    add("CTL-37", "最优候选行必须优先取主体同一的行（未声明样品的行不得顶替主体同一的行代表这条判决）",
        sorted({f"{r['view']}/{r['fact_id']}" for r in disk_rows_for_ctl
                if (r.get("pool_d1_verdicts") or {}).get("PASS")
                and ((r.get("strict_dims") or {}).get("D1_subject_identity") or {}).get("verdict")
                != "PASS"}), [], "positive")

    for view, block in per_view.items():
        bad_hit = [v["fact_id"] for v in block["verdicts"]
                   if v["strict"] == "HIT"
                   and ((v.get("strict_dims") or {}).get("D4_value_unit") or {}).get("verdict")
                   not in ("PASS", "N_A")]
        add(f"CTL-21:{view}", f"{view} 严格 HIT 不得建立在「未核验/仅部分」的数值维度上", bad_hit, [],
            "positive")
    return {"checks": checks, "all_pass": all(c["pass"] for c in checks),
            "strict_ruler_self_consistency": {"probes": probes, "firing": len(firing),
                                              "mutation_survivors": len(survivors),
                                              "firing_ids": [f"{d}/{fid}" for d, fid, _, _ in firing][:20]},
            "positive_controls": sum(1 for c in checks if c["kind"] == "positive"),
            "negative_controls": sum(1 for c in checks if c["kind"] == "negative"),
            "failed": [c["id"] for c in checks if not c["pass"]]}


def load_prior_verdicts() -> dict:
    if not U12B_AGREEMENT.exists():
        return {}
    d = json.loads(U12B_AGREEMENT.read_text(encoding="utf-8"))
    block = (d.get("architectures") or {}).get("S02.6出口") or {}
    out = {}
    for doc, sub in (block.get("documents") or {}).items():
        for fid, row in (sub.get("verdicts") or {}).items():
            out[fid] = {"document_id": doc, "verdict": row.get("verdict"),
                        "attribute": (row.get("attribute") or {}).get("verdict"),
                        "relation": (row.get("relation") or {}).get("verdict")}
    return out


# ---------------------------------------------------------------- 主流程


def resolve_documents() -> tuple[str, ...]:
    """文献范围＝冻结参考集里有 facts_<doc>.json 的 ∩ 出口 records.jsonl 里真实出现过的。

    交集为空必须炸：只在一侧出现的文献，评分要么没有参考事实可比，要么评分对象根本不在出口里。
    """
    have = sorted(p.name[len("facts_"):-len(".json")] for p in REF_DIR.glob("facts_*.json"))
    exit_docs = sorted({str(r["document_id"]) for r in read_jsonl(EX / "records.jsonl")})
    both = tuple(d for d in have if d in set(exit_docs))
    if not both:
        raise SystemExit(f"FAIL_NO_DOCUMENTS: 参考集 {REF_DIR} 有 facts 的文献 {have}；出口 {EX / 'records.jsonl'} "
                         f"的文献 {exit_docs}；交集为空，无法评分。")
    if dropped := [d for d in have if d not in both] + [d for d in exit_docs if d not in have]:
        print(json.dumps({"documents_note": {"采用": list(both), "参考集有而出口无": [d for d in have if d not in both],
                                            "出口有而参考集无": [d for d in exit_docs if d not in both]}},
                         ensure_ascii=False), flush=True)
    return both


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--views", default="U12c出口,T03融合表")
    args = ap.parse_args()

    started = datetime.now(timezone.utc)
    if OUT.resolve() == BASELINE_DIR.resolve():
        raise SystemExit(f"FAIL_BASELINE_IS_OUTPUT: 输出目录 {OUT} 与对照基线相同，"
                         "会把历史台账写掉；请用 P5_T06_OUT_DIR 指定本轮独立目录。")
    OUT.mkdir(parents=True, exist_ok=True)
    texts = rsc.ir_raw_texts()
    roles = {r["row_uid"]: r for r in read_jsonl(ROLES)}
    global DOCS
    DOCS = resolve_documents()

    frozen_sha = {}
    refs = {}
    for doc in DOCS:
        path = REF_DIR / f"facts_{doc}.json"
        if not path.exists():
            raise SystemExit(f"FAIL_NO_REFERENCE_SET: 冻结参考集缺失 {path}")
        frozen_sha[path.name] = digest(path)
        refs[doc] = [{**r, "document_id": r.get("document_id") or doc}
                     for r in json.loads(path.read_text(encoding="utf-8"))]
    ledger = json.loads(U12B_SUMMARY.read_text(encoding="utf-8")) if U12B_SUMMARY.exists() else {}
    recorded = (ledger.get("reference_set") or {}).get("sha256") or {}
    frozen_unchanged = all(recorded.get(name) == value for name, value in frozen_sha.items())
    if not frozen_unchanged:
        raise SystemExit(f"FAIL_REFERENCE_SET_CHANGED: 冻结参考集 sha256 与 U12b 台账（{U12B_SUMMARY}）不一致，"
                         f"停止评分。新批次需先重跑 U12b 或用 P5_U12B_DIR 指向该批台账。")

    prior = load_prior_verdicts()
    # 基线台账在任何写盘之前读入：本轮数字与 S02.6 的逐条迁移必须对着冻结的历史结果算，不能对空文件算。
    baseline_rows = read_jsonl(BASELINE_DIR / "fact_verdicts.jsonl")
    baseline_manifest = {}
    if (BASELINE_DIR / "revalidation_manifest.json").exists():
        try:
            baseline_manifest = json.loads(
                (BASELINE_DIR / "revalidation_manifest.json").read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SystemExit(f"FAIL_BASELINE_MANIFEST_UNREADABLE: {exc}")
    inputs = [REF_DIR / f"facts_{d}.json" for d in DOCS] + [
        EX / "records.jsonl", EX / "relations.jsonl", ENT / "science_facts.jsonl",
        ENT / "unified_entities.jsonl", ENT / "relation_projection.jsonl", ROLES,
        U12B_AGREEMENT, U12B_SUMMARY]
    inputs_before = {str(p): digest(p) for p in inputs if p.exists()}

    loaders = {"U12c出口": lambda: load_view_exit(roles), "T03融合表": lambda: load_view_fused(roles)}
    per_view = {}
    for view in [v.strip() for v in args.views.split(",") if v.strip()]:
        rows = loaders[view]()
        verdicts = []
        matched_ids = set()
        for doc in DOCS:
            for ref in refs[doc]:
                ok, why = evaluable(ref)
                if not ok:
                    verdicts.append({"view": view, "fact_id": ref["fact_id"], "document_id": doc,
                                     "category": ref.get("category"), "raw": "UNEVALUABLE",
                                     "strict": "UNEVALUABLE", "unevaluable_reason": why,
                                     "strict_dims": None, "candidate": None, "pool_size": 0,
                                     "failing_dimensions": {}})
                    continue
                res = grade_fact(ref, rows, texts)
                if res.get("candidate"):
                    matched_ids.add(res["candidate"]["id"])
                verdicts.append({"view": view, "fact_id": ref["fact_id"], "document_id": doc,
                                 "category": ref.get("category"),
                                 "reference_fact": ref.get("fact"),
                                 "reference_sample": ref.get("sample"), **res})
        raw_counts = dict(collections.Counter(v["raw"] for v in verdicts))
        strict_counts = dict(collections.Counter(v["strict"] for v in verdicts))
        scored = [v for v in verdicts if v["strict"] != "UNEVALUABLE"]
        by_category = {}
        for v in scored:
            cell = by_category.setdefault(f"{v['document_id']}|{v['category']}",
                                          {"facts": 0, "raw_HIT": 0, "strict_HIT": 0,
                                           "strict_REJECTED": 0, "strict_CONFLICT": 0})
            cell["facts"] += 1
            if v["raw"] == "HIT":
                cell["raw_HIT"] += 1
            if v["strict"] == "HIT":
                cell["strict_HIT"] += 1
            if v["strict"] == "REJECTED":
                cell["strict_REJECTED"] += 1
            if v["strict"] == "CONFLICT":
                cell["strict_CONFLICT"] += 1
        per_view[view] = {
            "rows": rows, "verdicts": verdicts,
            "summary": {
                "reference_facts": len(verdicts), "evaluable_facts": len(scored),
                "unevaluable_facts": len(verdicts) - len(scored),
                "strict_hit_not_loose": sum(1 for v in verdicts
                                           if v["strict"] == "HIT" and v["raw"] != "HIT"),
                "duplicate_source_ids": len({r["source_id"] for r in rows if r.get("id_collision")}),
                "raw": raw_counts, "strict": strict_counts,
                "numeric_check_unavailable": sum(1 for v in scored
                                                 if v.get("numeric_check_unavailable")),
                "strict_dims_D4": dict(collections.Counter(
                    (v.get("strict_dims") or {}).get("D4_value_unit", {}).get("verdict")
                    for v in verdicts)),
                "d4_unchecked_reasons": dict(collections.Counter(
                    (v.get("strict_dims") or {}).get("D4_value_unit", {}).get("reason")
                    for v in verdicts
                    if (v.get("strict_dims") or {}).get("D4_value_unit", {}).get("verdict") == "UNCHECKED")),
                "d4_scope_basis": dict(collections.Counter(
                    (v.get("strict_dims") or {}).get("D4_value_unit", {}).get("quantity_scope")
                    for v in scored)),
                "recall_raw": round(raw_counts.get("HIT", 0) / len(scored), 4) if scored else None,
                "recall_strict": round(strict_counts.get("HIT", 0) / len(scored), 4) if scored else None,
                "by_document": {doc: {
                    "facts": sum(1 for v in scored if v["document_id"] == doc),
                    "raw_HIT": sum(1 for v in scored if v["document_id"] == doc and v["raw"] == "HIT"),
                    "strict_HIT": sum(1 for v in scored if v["document_id"] == doc and v["strict"] == "HIT"),
                    "strict_REJECTED": sum(1 for v in scored
                                           if v["document_id"] == doc and v["strict"] == "REJECTED"),
                    "strict_CONFLICT": sum(1 for v in scored
                                           if v["document_id"] == doc and v["strict"] == "CONFLICT"),
                } for doc in DOCS},
                "by_category": by_category,
                "repair": repair_counters(verdicts),
            },
            "precision": grade_precision(rows, matched_ids, texts),
        }

    def demote(view, v, basis):
        return {"view": view, "fact_id": v["fact_id"], "document_id": v["document_id"],
                "category": v.get("category"), "demotion_basis": basis,
                "raw": v["raw"], "strict": v["strict"],
                "failing_dimensions": v.get("failing_dimensions"),
                "hard_block_reasons": v.get("hard_block_reasons"),
                "prior_u12b_verdict": (prior.get(v["fact_id"]) or {}).get("verdict"),
                "reference_fact": v.get("reference_fact"), "candidate": v.get("candidate")}

    demotions, prior_demotions = [], []
    for view, block in per_view.items():
        for v in block["verdicts"]:
            if v["raw"] == "HIT" and v["strict"] != "HIT":
                demotions.append(demote(view, v, "LOOSE_HIT_REJECTED_BY_SEVEN_DIMENSIONS"))
            if (prior.get(v["fact_id"]) or {}).get("verdict") == "HIT" and v["strict"] != "HIT" \
                    and v["strict"] != "UNEVALUABLE":
                prior_demotions.append(demote(view, v, "U12B_HIT_NOT_CONFIRMED_STRICT"))

    unit_conversion_gaps = dict(UNCONVERTED)

    files = {
        "fact_verdicts": write_jsonl(OUT / "fact_verdicts.jsonl",
                                     [v for b in per_view.values() for v in b["verdicts"]]),
        "strict_demotions": write_jsonl(OUT / "fact_revalidation_demotions.jsonl", demotions),
        "prior_demotions": write_jsonl(OUT / "fact_revalidation_prior_demotions.jsonl",
                                       prior_demotions),
    }

    # 归因与自检一律从盘上读回的台账行出发：报告数字与被评对象必须是同一份文件，不能各算各的。
    disk_rows = read_jsonl(OUT / "fact_verdicts.jsonl")
    refs_by_id = {r["fact_id"]: r for rs in refs.values() for r in rs}
    attribution = attribute_strict_failures(disk_rows, refs_by_id)
    baseline_b09 = 0
    for r in baseline_rows:
        if r["strict"] in ("HIT", "UNEVALUABLE"):
            continue
        baseline_b09 += len(inapplicable_field_demands(
            refs_by_id.get(r["fact_id"]) or {}, r.get("strict_dims") or {}))
    migration = migration_matrix(baseline_rows, disk_rows)
    files["attribution"] = write_jsonl(OUT / "fact_revalidation_attribution.jsonl",
                                       attribution["rows"])
    attribution_report = {k: v for k, v in attribution.items() if k != "rows"}
    attribution_report["rows_file"] = str(OUT / "fact_revalidation_attribution.jsonl")
    attribution_report["baseline_inapplicable_demands"] = baseline_b09
    attribution_report["migration"] = migration
    attr_path = OUT / "t01_attribution.json"
    attr_path.write_text(json.dumps(attribution_report, ensure_ascii=False, indent=1),
                         encoding="utf-8", newline="\n")
    files["attribution_report"] = {"path": str(attr_path),
                                   "top_level_keys": sorted(attribution_report),
                                   "sha256": digest(attr_path)}
    ctl = controls(per_view, refs, prior, demotions, prior_demotions,
                   attribution, disk_rows, baseline_manifest, baseline_b09)

    recount = collections.Counter((r["view"], r["strict"]) for r in disk_rows)
    known = {}
    for fid in ("FU003-RF-013", "FU003-RF-014", "DOC009-RF-047"):
        row = next((r for r in disk_rows if r["fact_id"] == fid and r["view"] == "U12c出口"), {})
        known[fid] = {"prior_u12b": (prior.get(fid) or {}).get("verdict"),
                      "raw": row.get("raw"), "strict": row.get("strict"),
                      "failing_dimensions": row.get("failing_dimensions"),
                      "reference_fact": row.get("reference_fact")}

    all_refs = [r for rs in refs.values() for r in rs]
    multi_val = [r["fact_id"] for r in all_refs if ambiguous_reference_pairing(r)]
    proj_ids = collections.Counter(r["source_id"] for r in per_view["T03融合表"]["rows"]
                                   if r["kind"] == "RELATION")
    dup_proj = {k: c for k, c in proj_ids.items() if c > 1}
    unsupported_units = collections.Counter()
    unsupported_refs = collections.Counter()
    for r in all_refs:
        unit_field = str(r.get("unit") or "").split("(")[0]
        segs = [s.strip() for s in re.split(r"[/;,]", unit_field) if s.strip() not in {"", "-"}]
        bad = [s for s in segs if not quantity_set(f"1 {s}")]
        if bad:
            unsupported_refs[r["fact_id"]] += 1
        for s in bad:
            unsupported_units[s] += 1
    exit_scored = [v for v in per_view["U12c出口"]["verdicts"] if v["strict"] != "UNEVALUABLE"]
    scope_by_doc = {doc: {
        "可评事实": sum(1 for v in exit_scored if v["document_id"] == doc),
        "有分句点到样品": sum(1 for v in exit_scored if v["document_id"] == doc
                             and (v.get("strict_dims") or {}).get("D4_value_unit", {})
                             .get("quantity_scope") == "SAMPLE_SCOPED_FRAGMENT"),
        "整行都点不到样品": sum(1 for v in exit_scored if v["document_id"] == doc
                              and (v.get("strict_dims") or {}).get("D4_value_unit", {})
                              .get("quantity_scope") == "NO_FRAGMENT_NAMES_THE_SAMPLE"),
        "主体被跨样品否决": sum(1 for v in exit_scored if v["document_id"] == doc
                              and v["strict"] == "REJECTED"),
    } for doc in DOCS}
    si1_rej = [v for v in exit_scored if v["document_id"] == "FU001-SI1" and v["strict"] == "REJECTED"]
    si1_reasons = collections.Counter((v.get("strict_dims") or {}).get("D1_subject_identity", {})
                                      .get("reason") for v in si1_rej)
    si1_cand_labels = [list(k) for k, _ in collections.Counter(
        tuple(sorted(((v.get("candidate") or {}).get("labels") or [])[:2]))
        for v in si1_rej).most_common(3)]
    si1_ref_samples = sorted({str(v.get("reference_sample")) for v in si1_rej
                              if v.get("reference_sample")})[:4]
    rf038 = [v for v in disk_rows if v["fact_id"] == "FU003-RF-038"]
    conflict_rows = [{"view": v["view"], "fact_id": v["fact_id"],
                      "sample": v.get("reference_sample"),
                      "reference_numbers": ((v.get("strict_dims") or {}).get("D4_value_unit") or {}).get("reference"),
                      "candidate_numbers": ((v.get("strict_dims") or {}).get("D4_value_unit") or {}).get("candidate"),
                      "attributed_fragment": (((v.get("strict_dims") or {}).get("D4_value_unit") or {})
                                              .get("scope_fragment") or "")[:160],
                      "candidate_row": (v.get("candidate") or {}).get("id"),
                      "candidate_labels": ((v.get("candidate") or {}).get("labels") or [])[:4],
                      "reference_fact": str(v.get("reference_fact"))[:150]}
                     for v in disk_rows if v["strict"] == "CONFLICT"]
    d1_reason_dist = collections.Counter(
        str((((v.get("strict_dims") or {}).get("D1_subject_identity") or {}).get("reason")
             or "none").split(":")[0]) for v in disk_rows)
    rf027 = [{"view": v["view"], "strict": v["strict"], "raw": v["raw"],
              "D1": ((v.get("strict_dims") or {}).get("D1_subject_identity") or {}).get("reason"),
              "D7": ((v.get("strict_dims") or {}).get("D7_verbatim_evidence") or {}).get("reason"),
              "candidate": (v.get("candidate") or {}).get("id"),
              "labels": ((v.get("candidate") or {}).get("labels") or [])[:3]}
             for v in disk_rows if v["fact_id"] == "FU003-RF-027"]
    d1_only_blockers = [{"view": v["view"], "fact_id": v["fact_id"],
                         "candidate": (v.get("candidate") or {}).get("id"),
                         "strict": v["strict"],
                         "D1": ((v.get("strict_dims") or {}).get("D1_subject_identity") or {}).get("reason")}
                        for v in disk_rows
                        if v.get("strict_dims") and v["strict"] != "HIT"
                        and strict_ok_without_d1(v["strict_dims"])
                        and ((v.get("strict_dims") or {}).get("D1_subject_identity") or {})
                        .get("verdict") != "PASS"]

    findings = [
        {"id": "FIND-T06-001", "severity": "JUDGE",
         "title": "跨样品匹配是伪 HIT 的主因",
         "detail": "FU003-RF-013/014 的参考主体是 Cu-Pd/CeO2、Co-Pd/CeO2，被匹配的抽取关系主体是 "
                   "Ni-Pd/CeO2-IMP。旧判据只看 PREPARED_BY 相同 + 共享 Pd/CeO2 词干，主体支持度记到 1.0。",
         "fix": "D1 主体同一性：元素集合与制备路线后缀都必须相容，否则整条否决（不降级为部分一致）。"},
        {"id": "FIND-T06-002", "severity": "JUDGE",
         "title": "锚点在场被当成了内容一致",
         "detail": "DOC009-RF-047 的参考内容是 quench/洗涤/120 °C 干燥步骤，被匹配的行是 "
                   "“hydrothermally synthesized using cyclohexylamine as an OSDA”，两者只是引用同一段。",
         "fix": "D7 逐字文本证据：参考原句必须出现在候选自己引用的元素里，只剩“同一元素”时最多记 PARTIAL。"},
        {"id": "FIND-T06-004", "severity": "DATA",
         "title": "融合表 relation_projection 的 relation_id 不唯一",
         "detail": f"融合表 {sum(proj_ids.values())} 条投影关系里 {len(dup_proj)} 个 relation_id 重复"
                   f"（{'、'.join(f'{k}×{c}' for k, c in list(sorted(dup_proj.items()))[:4])}）："
                   "id 只按文档内序号生成，跨批合并时没有加命名空间。按该 id 对账会把不同关系当成同一条。",
         "fix": "本工具在内存里用 #n 后缀消歧并把重复数写进 summary.duplicate_source_ids，不改 T03 产物；"
                "id 生成规则需 T03 侧修复（属工程缺陷，不在本单元静默修复）。"},
        {"id": "FIND-T06-003", "severity": "CLAIM_LIMIT",
         "title": "本批评语只是抽样参考集上的对齐度，不是全文准确率",
         "detail": f"{len(all_refs)} 条参考事实由人工按 IR 原文编撰，覆盖三篇文献的一部分可核事实；未编撰到的抽取行"
                   "只能按逐字支持分级（不计错），因此 recall/precision 都受参考集边界限制。",
         "fix": "报告里同时给出未评数、不可评数与候选池规模，禁止把该数字宣称为全文真实准确率或召回率。"},
        {"id": "FIND-T06-005", "severity": "COVERAGE",
         "title": "出口行很少点到参考样品：数值无法归属，冲突与一致都不能主张",
         "detail": f"严格判据要求数值出现在点到该样品的分句里。逐篇统计（U12c 出口）："
                   f"{json.dumps(scope_by_doc, ensure_ascii=False)}。"
                   f"FU001-SI1 的 {len(si1_rej)} 条 REJECTED 理由分布为 "
                   f"{json.dumps(dict(si1_reasons), ensure_ascii=False)}；"
                   f"这些行最常挂的标签是 {json.dumps(si1_cand_labels, ensure_ascii=False)}，"
                   f"而参考样品写作 {json.dumps(si1_ref_samples, ensure_ascii=False)}——"
                   "即 SI 表格行被融合成了元素级/物性级记录，主体位置没有带上参考里的催化剂编号，"
                   "所以既不能替参考事实作证，也不能判成该样品的冲突。这是抽取侧主体绑定缺口，不是评分尺度问题。",
         "fix": "保留否决并记账，不放宽 D1；样品编号进主体属 T03 实体归一化侧待修项，已列入汇报。"},
        {"id": "FIND-T06-006", "severity": "UPSTREAM",
         "title": "上游单位换算表覆盖不足，数值维度只能按书写比对或记未核验",
         "detail": f"参考字段里出现的单位中，换算表读不出量纲的单位段有 "
                   f"{json.dumps(dict(unsupported_units.most_common(12)), ensure_ascii=False)}，"
                   f"涉及 {len(unsupported_refs)} 条参考事实；"
                   f"评分路径里因换算失败而塌成 0 的写法计数 {json.dumps(unit_conversion_gaps, ensure_ascii=False)}；"
                   f"因此 D4 记 UNCHECKED 的条数为 "
                   f"{per_view['U12c出口']['summary']['numeric_check_unavailable']} 条（其中"
                   f"「解析不出可用单位」{per_view['U12c出口']['summary']['d4_unchecked_reasons'].get('参考数值解析不出可用单位', 0)} 条、"
                   f"「数值与单位并列多值」{per_view['U12c出口']['summary']['d4_unchecked_reasons'].get('参考数值与单位并列多值，配对无法唯一确定', 0)} 条）。",
         "fix": "只统一书写（负号/wt %/m2 g−1/∼），不新增换算规则；缺规则的单位按同单位同数值判等，"
                "读不出就记 UNCHECKED，绝不按 0=0 或跨单位判等。单位表扩充属配置侧（config/quantity_definitions.yaml）待议。"},
        {"id": "FIND-T06-007", "severity": "RESULT",
         "title": "严格口径 HIT≈0 的构成拆解（不是把命中藏进了其他桶）",
         "detail": f"U12c 出口 {json.dumps(per_view['U12c出口']['summary']['strict'], ensure_ascii=False)}；"
                   f"T03 融合表 {json.dumps(per_view['T03融合表']['summary']['strict'], ensure_ascii=False)}。"
                   f"其中硬否决 {sum(1 for v in exit_scored if v['strict'] == 'REJECTED')} 条（D1/D6 主体或来源不符），"
                   f"数值未核验 {per_view['U12c出口']['summary']['numeric_check_unavailable']} 条，"
                   f"分句点不到样品 {per_view['U12c出口']['summary']['d4_scope_basis'].get('NO_FRAGMENT_NAMES_THE_SAMPLE', 0)} 条，"
                   f"其余为部分维度成立。严格七维可满足性由自洽探针证明："
                   f"{ctl['strict_ruler_self_consistency']['probes']} 条探针里 "
                   f"{ctl['strict_ruler_self_consistency']['firing']} 条打火成功、"
                   f"抹掉样品名后残留命中 {ctl['strict_ruler_self_consistency']['mutation_survivors']} 条。",
         "fix": "低严格命中是判据变活的直接后果；每类不可评原因都落进 manifest 与逐条 verdicts，可回盘复核。"},
        {"id": "FIND-T06-008", "severity": "JUDGE",
         "title": "本轮新发现并修掉的两个判据缺陷：小数点被当句读、多值参考被按相邻配对",
         "detail": f"分句切分原来把所有句点当分隔符，\"CeO2 853.6 eV\" 被拆成 \"CeO2 853\"+\"6 eV\"，"
                   "样品自己的数值从归属分句里消失，一致的写法被误报成「数值在样品分句之外」；"
                   f"另一类是参考把多个数值与多个单位并列书写（如 value \"40 / 10 / 800\" + unit \"mg / mL / rpm\"），"
                   "按书写相邻硬配会得到 \"800 mg\" 这种参考里不存在的配对，把候选行里真实写着的 40 mg 判成冲突。"
                   f"修正后该条从盘上读回为 "
                   f"{json.dumps([(v['view'], v['strict'], (v.get('strict_dims') or {}).get('D4_value_unit', {}).get('reason')) for v in rf038], ensure_ascii=False)}。"
                   f"此类多值参考共 {len(multi_val)} 条："
                   f"{', '.join(multi_val[:8])}{' …' if len(multi_val) > 8 else ''}。",
         "fix": "小数点不再拆句（CTL-4k 证明句号仍拆句）；多值参考一律记 UNCHECKED，不判一致也不判冲突"
                "（CTL-22/22b/22c 分别钉住未核验、单值仍判冲突、自带单位仍可正常比对）。"},
        {"id": "FIND-T06-009", "severity": "EXPERT_REVIEW",
         "title": "冻结参考集上站得住的数值冲突（须专家裁定，不是判据问题）",
         "detail": f"严格口径下仍有 {len(conflict_rows)} 条 CONFLICT 判决（两视图去重后 "
                   f"{len({c['fact_id'] for c in conflict_rows})} 条参考事实）："
                   f"{json.dumps(conflict_rows, ensure_ascii=False)}。"
                   "这类冲突的含义是「抽取行把该样品和这个数值绑在了一起，而参考原句给的是另一个数」，"
                   "指向抽取侧的主体—取值绑定缺陷；是否文献本身另有说明，须由专家对照原文裁定，"
                   "本工具不改写任何抽取数据。",
         "fix": "冲突逐条落进 fact_verdicts.jsonl（含参考数值、候选数值、样品分句原文），供 T08 专家审计页呈现。"},
        {"id": "FIND-T06-010", "severity": "JUDGE",
         "title": "残余宽松判据：名称包含被当成主体同一（组分顶替主体），已收紧",
         "detail": f"D1 原来只要候选名与参考样品名互为子串就判 PASS，于是参考 Ni/CeO2 能被候选 CeO2 顶替"
                   f"（缺主体金属 Ni），这正是 §7 禁止的跨样品匹配。本轮改为包含关系仍须核对元素集合与制备路线后缀，"
                   f"且严格成立必须 D1 判 PASS。台账中「其余六维都过门、只差主体同一性」的条目复算为 "
                   f"{len(d1_only_blockers)} 条："
                   f"{json.dumps(d1_only_blockers[:6], ensure_ascii=False)}；"
                   f"其中 FU003-RF-027 的读回明细为 {json.dumps(rf027, ensure_ascii=False)}；"
                   f"台账里 D1 依据分布 {json.dumps(dict(d1_reason_dist), ensure_ascii=False)}；"
                   f"两视图严格分区 "
                   f"{json.dumps({k: b['summary']['strict'] for k, b in per_view.items()}, ensure_ascii=False)}。"
                   f"该降级不是把命中藏进别的桶：D1 为 PARTIAL 的条目在 failing_dimensions 里逐条点名，"
                   f"且自洽探针仍有 {ctl['strict_ruler_self_consistency']['firing']}/"
                   f"{ctl['strict_ruler_self_consistency']['probes']} 条打火成功、"
                   f"抹掉样品名后残留 {ctl['strict_ruler_self_consistency']['mutation_survivors']} 条，"
                   "证明门是活的而非恒假。",
         "fix": "CTL-1b/1c/1d 钉住包含关系的降级与放行边界，CTL-25/25b 用真实缺陷样本 FU003-RF-027 钉住"
                "「组分顶替主体不得算严格成立」，CTL-26 在真实台账上复验任何严格 HIT 的 D1 都是 PASS，"
                "CTL-20c 防止收紧把某一维做成恒假门。"},
        {"id": "FIND-T06-011", "severity": "JUDGE",
         "title": "修复 F1/F2：主体判定补齐回退通道，并把「没声明样品」从跨样品否决里分出来",
         "detail": f"两类此前被混为「跨样品否决」的条目已分开：候选行根本没写样品身份的记 "
                   f"{NO_SAMPLE_CLAIM}（本轮台账 {json.dumps({v: b['summary']['repair']['d1_no_sample_claim'] for v, b in per_view.items()}, ensure_ascii=False)} 条），"
                   f"候选只写到参考组分/系列的记 PARTIAL（依据见 fact_verdicts.jsonl 的 D1.reason）；"
                   f"真跨样品仍判 FAIL。严格 REJECTED 从基线的 "
                   f"{json.dumps({k: (v or {}).get('summary', {}).get('strict', {}).get('REJECTED') for k, v in (baseline_manifest.get('views') or {}).items()}, ensure_ascii=False)} "
                   f"降到本轮 "
                   f"{json.dumps({v: b['summary']['strict'].get('REJECTED', 0) for v, b in per_view.items()}, ensure_ascii=False)}，"
                   f"降幅全部来自「本就不该算否决」的条目，不是把否决藏进别的桶（CTL-29d/CTL-27 逐条复验）。"
                   f"参考没写 sample 字段时按关系三元组主语补主体，本轮由主语补出主体的条目 "
                   f"{json.dumps({v: b['summary']['repair']['d1_subject_from_relation'] for v, b in per_view.items()}, ensure_ascii=False)} 条；"
                   f"「Pd loading」这类带元素符号的属性名被永久排除在主体之外（CTL-28b/28c），"
                   f"该防护来自基线自洽探针打火后残留的 FU003-RF-061。",
         "fix": "D1 增加第三态与组分降级；主体回退只补充依据、不拉低已站住的判定；"
                "CTL-28/28b/28c/29/29b/29c/29d 钉住放行与否决边界。"},
        {"id": "FIND-T06-012", "severity": "JUDGE",
         "title": "修复 F3：化学式下标、价态、型号、图表定位号不再被当成测量值",
         "detail": f"参考写法里的数字现在先分类再决定是否进入数值比对：本轮 D4 记不适用 "
                   f"{json.dumps({v: b['summary']['repair']['d4_verdicts'].get('N_A', 0) for v, b in per_view.items()}, ensure_ascii=False)} 条，"
                   f"被排除的非测量数字累计 "
                   f"{json.dumps({v: b['summary']['repair']['d4_excluded_digit_classes'] for v, b in per_view.items()}, ensure_ascii=False)}；"
                   "这些条目此前会走「解析不出可用单位」或直接配对，制造出参考里不存在的等式或冲突。"
                   "负对照 CTL-30d 证明真测量值（500 °C vs 600 °C）仍判冲突，不适用不等于免检。",
         "fix": "number_classes 分类 + D4 只使用「测量值」类别，排除项逐条留痕在 "
                "excluded_digit_classes / digits 字段，可回盘到参考原文。"
                "本轮复验暴露的残余缺口已修：原先「数值不可核」要等旧解析器 raw_quantities 也读不出才生效，"
                "于是 \"B2O3\" 被读成 bo3=3.0、\"with\" 被读成 -49，评价器就拿这种凭空读数去要求候选行；"
                "现在归类判据优先于旧读数（本轮台账 B09 命中 "
                f"{attribution['b09_inapplicable_demands']['count']} 条，基线台账用同一个与判据版本无关的探测器命中 "
                f"{baseline_b09} 条，CTL-36/36b 双向钉住）。"},
        {"id": "FIND-T06-013", "severity": "JUDGE",
         "title": "修复 F4：无量纲比值按「属性名锚定 + 样品分句 + 数值相同」三条件判等",
         "detail": f"参考给比值/占比而单位字段为空时，本轮按书写判等放行 "
                   f"{json.dumps({v: b['summary']['repair']['dimensionless_pass'] for v, b in per_view.items()}, ensure_ascii=False)} 条，"
                   f"属性名没出现在候选行里而记部分成立 "
                   f"{json.dumps({v: b['summary']['repair']['dimensionless_not_anchored'] for v, b in per_view.items()}, ensure_ascii=False)} 条；"
                   "带量纲单位的同数字（82 °C 对 82）绝不判一致（CTL-31b），"
                   "百分号这类无量纲书写不再被当成「带单位」而漏配；"
                   "单位按整段取（°C 不会被读成 °），且「候选没有可配无量纲数值」排在「属性名未锚定」之前，"
                   "避免把跨量纲问题报成锚定问题。",
         "fix": "number_classes 用 UNIT_TOKEN_RE 取完整单位段，measurement_values 按 "
                "DIMENSIONLESS_UNIT_TEXTS 区分量纲与百分号写法；D4 无量纲分支先判有无同值、"
                "再判属性锚定、再判样品归属，缺一不判成立（CTL-31/31b/31c）。"},
        {"id": "FIND-T06-014", "severity": "JUDGE",
         "title": "修复 F5：条件维度不再把图号与散文泛词当实验条件，词形变体可以认出",
         "detail": f"条件字段只写「as shown in Fig. 5 / reported conditions」这类内容时记不适用 "
                   f"{json.dumps({v: b['summary']['repair']['d5_verdicts'].get('N_A', 0) for v, b in per_view.items()}, ensure_ascii=False)} 条，"
                   f"被排除的定位号/散文词计数 "
                   f"{json.dumps({v: b['summary']['repair']['d5_excluded_terms_total'] for v, b in per_view.items()}, ensure_ascii=False)}；"
                   "排除项全部落在 excluded_terms 字段里逐词留痕。负对照 CTL-32b 证明真实参数词"
                   "（如 hydrogen）不会被排除逻辑吞掉，条件缺失仍逐条点名；"
                   "CTL-32d 证明词形变体不会把 hydrogen/methane 并成 hydrolysis/methanol 这类不同化学品，"
                   "CTL-32d2 证明同一套词尾白名单仍能认出真实屈折。",
         "fix": "is_figure_locator + D5_LOCATOR_WORDS/D5_PROSE_WORDS 过滤并留痕；"
                "条件词匹配改用 word_with_tail_hits（原词只接受屈折词尾 INFLECTION_TAILS，"
                "stem_variants 派生的词根额外接受派词尾 DERIVED_TAILS），"
                "因此 methan 不再命中 methanol，而 calcination↔calcined、"
                "characterization↔characterized 这类同词形变化仍可认出。"
                "已知边界：词尾白名单是词法判据，不做领域同义（impregnation 对 incipient 仍算缺失），"
                "只会偏严，不会造成假通过。"},
        {"id": "FIND-T06-015", "severity": "JUDGE",
         "title": "修复 F6：表格行式参考原句按片段逐段回盘，挂错元素与 IR 里找不到分别披露",
         "detail": f"整句连续包含对表格行写法必然失败（单元格之间夹着其他列），本轮改为片段化匹配后 "
                   f"片段齐备落在候选自己引用的元素里而成立的条目 "
                   f"{json.dumps({v: b['summary']['repair']['d7_fragment_rescues'] for v, b in per_view.items()}, ensure_ascii=False)} 条，"
                   f"原句完整存在但候选没引用那个元素（证据绑定缺失）"
                   f" {json.dumps({v: b['summary']['repair']['d7_verdicts'].get('QUOTE_FRAGMENTS_OUTSIDE_CITED_ELEMENT', 0) for v, b in per_view.items()}, ensure_ascii=False)} 条，"
                   f"参考引句在该文献全部 IR 元素里都回盘不到（参考编撰缺陷，不改参考集）"
                   f" {json.dumps({v: b['summary']['repair']['d7_quote_not_in_ir'] for v, b in per_view.items()}, ensure_ascii=False)}。"
                   "自洽探针打火数从基线 "
                   f"{(baseline_manifest.get('self_checks') or {}).get('strict_ruler_self_consistency', {}).get('firing')} "
                   f"条升到本轮 {ctl['strict_ruler_self_consistency']['firing']} 条，"
                   "说明放行的是真实可对上的证据，不是放松了要求。",
         "fix": "quote_fragments/fragments_in/fragment_coverage 三级回盘，"
                "PARTIAL 记录 missing_fragments 与 found_in_elements，"
                "CTL-33/33a/33b/33c/33d 分别钉住片段成立、整句成立、挂错元素、点名元素、IR 里查不到。"},
        {"id": "FIND-T06-016", "severity": "RESULT",
         "title": "修复后的诚实结论：严格召回仍为 0，瓶颈已从评价器转到抽取侧主体—事实绑定",
         "detail": f"两视图严格 HIT "
                   f"{sum(1 for b in per_view.values() for v in b['verdicts'] if v['strict'] == 'HIT')} 条，"
                   f"严格召回 {json.dumps({v: b['summary']['recall_strict'] for v, b in per_view.items()}, ensure_ascii=False)}"
                   f"（宽松 {json.dumps({v: b['summary']['recall_raw'] for v, b in per_view.items()}, ensure_ascii=False)} 未变）。"
                   f"归因显示抽取侧仍是主因：主因桶 "
                   f"{json.dumps(attribution['primary_counts'], ensure_ascii=False)}；"
                   f"多标签命中 "
                   f"{json.dumps({k: c for k, c in attribution['multi_label_counts'].items() if c}, ensure_ascii=False)}。"
                   "门是活的：探针打火 "
                   f"{ctl['strict_ruler_self_consistency']['firing']}/"
                   f"{ctl['strict_ruler_self_consistency']['probes']} 条、"
                   f"抹掉样品名后残留 {ctl['strict_ruler_self_consistency']['mutation_survivors']} 条，"
                   "因此 0 是抽取结果，不是判据恒假。",
         "fix": "T01 只负责把「评价器缺陷」与「抽取缺陷」分开并冻结口径；"
                "提升严格召回属 T02（实体—实验事实关联）与 T04（全文覆盖与定向补充）的范围。"},
        {"id": "FIND-T06-017", "severity": "JUDGE",
         "title": "§3 十类成因归因已固化为脚本内可重算分类器（不再是一次性人工表格）",
         "detail": f"归因从盘上 fact_verdicts.jsonl 与冻结参考重算，输出 "
                   f"fact_revalidation_attribution.jsonl（{len(attribution['rows'])} 行）与 "
                   f"t01_attribution.json。其中「评价器错误要求不适用字段」用与判据版本无关的探测器定义："
                   f"基线台账命中 {baseline_b09} 条、本轮命中 "
                   f"{attribution['b09_inapplicable_demands']['count']} 条（CTL-36/36b 双向钉住）。"
                   f"不可评条目 {attribution['multi_label_counts'].get(BUCKET_SCHEMA, 0)} 条按 B08 记录，"
                   f"未进入严格召回分母；候选池为空 {attribution['multi_label_counts'].get(BUCKET_EMPTY_POOL, 0)} 条"
                   f"按 B11 记录（属抽取覆盖，不是判据问题）。"
                   f"另单列 B12「参考侧书写或引文缺陷」{attribution['multi_label_counts'].get(BUCKET_REFERENCE_DEFECT, 0)} 条："
                   "PI 的十类里没有这一格，但多值并列、界限写法、单位占位符、引文不在 IR 既不能算抽取错误，"
                   "也不能靠改判据消掉（参考集按指令不得修改），故显式披露而不是塞进其他桶。",
         "fix": "STRICT_ALLOWED 把严格门写成可执行表；blocking_dims/dim_bucket/"
                "inapplicable_field_demands/attribute_strict_failures 组成分类器，"
                "CTL-34/34b/35/35b 保证计数与逐行明细逐桶相等且无黑洞。"},
    ]

    def md_table(header, rows):
        out = ["| " + " | ".join(header) + " |", "|" + "|".join(["---"] * len(header)) + "|"]
        out += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
        return "\n".join(out)

    strict_vocab = {"HIT": "七维全过（严格成立）", "PARTIAL": "部分维度成立",
                    "REJECTED": "主体或来源被硬否决（含跨样品）", "CONFLICT": "同主体同分句数值不相容",
                    "NO_MATCH": "候选池里没有一条维度站住", "UNEVALUABLE": "该条参考对本载荷不可评"}
    wall_s = round((datetime.now(timezone.utc) - started).total_seconds(), 2)
    inputs_unmodified_now = all(digest(pathlib.Path(p)) == h for p, h in inputs_before.items())
    lines = [f"# S02.7 T01 评价器缺陷修复与重评（同一冻结参考集 {len(all_refs)} 条，口径 "
             f"{RULER_VERSION}）", "",
             f"- 生成时间 {datetime.now(timezone.utc).isoformat()}；wall {wall_s} s；LLM 调用 0 次",
             f"- 输出目录 {OUT}；对照基线 {BASELINE_DIR}（只读，本轮未写回）",
             f"- 参考集：{sum(len(v) for v in refs.values())} 条，逐篇 "
             f"{json.dumps({d: len(v) for d, v in refs.items()}, ensure_ascii=False)}，"
             f"sha 与 U12b 台账一致 = {frozen_unchanged}；评分前后 sha 未变 = {inputs_unmodified_now}",
             "- 参考事实只用于评分，从未进入任何抽取 Prompt；本工具不修改抽取数据",
             "", "## 1. 判据修正（本轮改动，均在判据层）", ""]
    for i, rule in enumerate(RULES_DOC, 1):
        lines.append(f"{i}. {rule}")
    lines += ["", "## 2. 原始口径 vs 严格口径（分开报告，两套数字都落盘）", ""]
    for view, b in per_view.items():
        s = b["summary"]
        lines += [f"### {view}（候选行 {len(b['rows'])} 条）", "",
                  md_table(["口径", "HIT", "PARTIAL", "MISS/NO_MATCH", "REJECTED", "CONFLICT",
                            "UNEVALUABLE", "召回"],
                           [["宽松 raw", s["raw"].get("HIT", 0), s["raw"].get("PARTIAL", 0),
                             s["raw"].get("MISS", 0), "—", "—", s["raw"].get("UNEVALUABLE", 0),
                             s["recall_raw"]],
                            ["严格 strict", s["strict"].get("HIT", 0), s["strict"].get("PARTIAL", 0),
                             s["strict"].get("NO_MATCH", 0), s["strict"].get("REJECTED", 0),
                             s["strict"].get("CONFLICT", 0), s["strict"].get("UNEVALUABLE", 0),
                             s["recall_strict"]]]), ""]
    lines += ["## 3. 逐篇严格分布（U12c 出口）", "",
              md_table(["文献", "可评", "宽松 HIT", "严格 HIT", "REJECTED", "CONFLICT"],
                       [[d, c["facts"], c["raw_HIT"], c["strict_HIT"], c["strict_REJECTED"],
                         c["strict_CONFLICT"]]
                        for d, c in per_view["U12c出口"]["summary"]["by_document"].items()]),
              "", "词汇：" + "；".join(f"`{k}` = {v}" for k, v in strict_vocab.items()), "",
              "## 4. 已知伪命中的处置（U12b 曾判 HIT）", "",
              md_table(["fact_id", "U12b", "宽松", "严格", "失败的维度→理由"],
                       [[fid, k["prior_u12b"], k["raw"], k["strict"],
                         "; ".join(f"{a.split('_')[0]}={r}" for a, r in
                                   sorted((k["failing_dimensions"] or {}).items()))]
                        for fid, k in known.items()]),
              "", f"宽松→严格降级台账 {len(demotions)} 条；U12b 曾记 HIT 但未能在严格口径复现 "
              f"{len(prior_demotions)} 条（含不可评已排除）。", "",
              "## 5. 降级依据分布", "",
              md_table(["视图", "依据", "条数"],
                       [[v, r, c] for (v, r), c in sorted(collections.Counter(
                           (d["view"], d["demotion_basis"]) for d in prior_demotions).items())]), "",
              "## 6. 严格成立的新知识（逐条可回盘）", ""]
    strict_hits_rows = [r for r in disk_rows if r["strict"] == "HIT"]
    if not strict_hits_rows:
        lines += ["- 本批两视图严格口径下没有一条 HIT（见第 8 节构成拆解与 FIND-T06-010）。",
                  f"- 其余六维都过严格门、只差主体同一性一维的条目 {len(d1_only_blockers)} 条："
                  f"{json.dumps(d1_only_blockers[:6], ensure_ascii=False)}",
                  f"- 台账 D1 依据分布：{json.dumps(dict(d1_reason_dist), ensure_ascii=False)}"]
    for r in strict_hits_rows:
        d7 = (r["strict_dims"] or {}).get("D7_verbatim_evidence") or {}
        lines += [f"- `{r['view']}` **{r['fact_id']}** — {str(r.get('reference_fact'))[:160]}",
                  f"  - 候选行 `{(r.get('candidate') or {}).get('id')}`，"
                  f"标签 {json.dumps(((r.get('candidate') or {}).get('labels') or [])[:3], ensure_ascii=False)}",
                  f"  - 逐字证据元素 `{d7.get('element_id')}`：「{d7.get('verbatim_slice')}」"]
    lines += ["", "## 7. 站得住的数值冲突（须专家对照原文裁定）", ""]
    if not conflict_rows:
        lines.append("- 无")
    for c in conflict_rows:
        lines += [f"- `{c['view']}` **{c['fact_id']}** 样品 `{c['sample']}`：参考 "
                  f"{json.dumps(c['reference_numbers'], ensure_ascii=False)} vs 抽取行 "
                  f"{json.dumps(c['candidate_numbers'], ensure_ascii=False)}",
                  f"  - 候选行 `{c['candidate_row']}`，归属分句「{c['attributed_fragment'][:120]}」",
                  f"  - 参考原句：{c['reference_fact']}"]
    lines += ["", "## 8. 严格口径偏低的构成拆解（不是把命中藏进别的桶）", "",
              md_table(["视图", "数值未核验", "分句点到样品", "分句点不到样品", "D4 判决分布"],
                       [[v, s["numeric_check_unavailable"],
                         s["d4_scope_basis"].get("SAMPLE_SCOPED_FRAGMENT", 0),
                         s["d4_scope_basis"].get("NO_FRAGMENT_NAMES_THE_SAMPLE", 0),
                         json.dumps(s["strict_dims_D4"], ensure_ascii=False)]
                        for v, s in ((k, b["summary"]) for k, b in per_view.items())]), "",
              "未核验原因：" + "；".join(
                  f"{k} {v} 条" for k, v in
                  per_view["U12c出口"]["summary"]["d4_unchecked_reasons"].items()),
              f"；并列多值参考条目 {len(multi_val)} 条；换算表读不出的单位段 "
              f"{len(unsupported_units)} 种，涉及 {len(unsupported_refs)} 条参考事实。", "",
              "## 9. 严格未通过的成因归因（§3 十类 + 两类必须单列的边界）", "",
              f"口径版本 `{RULER_VERSION}`；分类器：blocking_dims / dim_bucket / "
              "inapplicable_field_demands；明细见 fact_revalidation_attribution.jsonl。", "",
              md_table(["成因桶", "多标签命中", "作为主因", "只被这一桶挡住", "定义"],
                       [[b, attribution["multi_label_counts"].get(b, 0),
                         attribution["primary_counts"].get(b, 0),
                         attribution["sole_blocking_bucket"].get(b, 0), BUCKET_MEANING[b]]
                        for b in BUCKETS]
                       + [["HIT_严格成立", "—", attribution["primary_counts"].get("HIT_严格成立", 0),
                           "—", f"七维全过；本轮共 {attribution['rows_hit']} 行（两视图合计）"]]), "",
              "主因优先级（先归因「抽取侧怎么改都过不了门」的约束，再归因主体，最后下游）："
              + " → ".join(attribution["priority_order"]), "",
              md_table(["文献|视图", "主因分布"],
                       [[k, json.dumps(v, ensure_ascii=False)]
                        for k, v in attribution["primary_by_document"].items()]), "",
              f"不可评按 B08 记录 {attribution['multi_label_counts'].get(BUCKET_SCHEMA, 0)} 条"
              f"（未计入严格召回分母）；不适用字段误要求：基线 "
              f"{baseline_b09} 条 → 本轮 {attribution['b09_inapplicable_demands']['count']} 条；"
              f"不挡严格门的质量缺口（部分对上但不否决）："
              f"{json.dumps(attribution['non_blocking_quality_gaps'], ensure_ascii=False)}", "",
              "## 10. S02.6 基线 → 本轮的逐条迁移（同一冻结参考集与同一输入，只有判据不同）", "",
              f"- 基线目录 {BASELINE_DIR}（只读）；基线台账 {len(baseline_rows)} 行，"
              f"本轮 {len(disk_rows)} 行，可比对 {migration['comparable']} 行；"
              f"基线口径版本 `{baseline_manifest.get('ruler_version')}` → 本轮 `{RULER_VERSION}`",
              f"- 判决迁移：{json.dumps(migration['strict_moves'], ensure_ascii=False)}"
              f"（更宽松 {migration['more_permissive_count']} 条 / 更严格 {migration['more_strict_count']} 条）",
              f"- 严格 HIT 迁移：新增 {json.dumps(migration['new_strict_hits'], ensure_ascii=False)}，"
              f"丢失 {json.dumps(migration['lost_strict_hits'], ensure_ascii=False)}",
              "- 逐维判决迁移（基线→本轮）：",
              md_table(["维度", "迁移"], [[d, json.dumps(m, ensure_ascii=False)]
                                          for d, m in migration["dimension_moves"].items()]), "",
              "## 11. 判据自检", "",
              f"- 严格门（冻结定义，改任一判据须升 RULER_VERSION）："
              + "；".join(f"`{d}`∈{v}" for d, v in STRICT_ALLOWED.items()) + "，且 D1/D6 不硬否决",
              f"- 控制项 {len(ctl['checks'])} 条（正面 {ctl['positive_controls']}、负面对照 "
              f"{ctl['negative_controls']}），失败 {json.dumps(ctl['failed'])}",
              f"- 严格七维可满足性探针：{ctl['strict_ruler_self_consistency']['probes']} 条构造自检、"
              f"{ctl['strict_ruler_self_consistency']['firing']} 条打火成功、"
              f"抹掉样品名后残留命中 {ctl['strict_ruler_self_consistency']['mutation_survivors']} 条",
              f"- 从盘上重算分区：{json.dumps({f'{a}|{b}': n for (a, b), n in sorted(recount.items())}, ensure_ascii=False)}",
              f"- 口径已冻结为 `{RULER_VERSION}`：严格门写成 STRICT_ALLOWED 可执行表并写入清单 "
              f"`strict_gate`；历史结果按同一冻结参考集与同一输入在只读基线 "
              f"{BASELINE_DIR.parent.name}/{BASELINE_DIR.name}/ 上重评，逐条迁移见第 10 节（可比对 {migration['comparable']} 行，"
              f"基线台账 {migration['baseline_rows']} 行）。此后任何门或维度规则改动都必须升 RULER_VERSION "
              "并另起一轮，不得原地改写本轮台账",
              "", "## 12. 结论边界", "",
              f"- 上述召回/一致度只是这套 {len(all_refs)} 条抽样参考集上的对齐度，"
              "不是三篇文献全文的真实准确率或召回率；",
              "- 未评与不可评条数已单列，NEEDS_REVIEW 类终态未被引入，正式抽取终态仍为 VALID / FAILED；",
              "- 判据改动只在本工具内，不改 P4、S01、历史 Run、src/、scripts/、tests/、config/pipeline*.yaml。", ""]

    md_path = OUT / "T06_SUMMARY.md"
    md_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    files["summary_markdown"] = {"path": str(md_path), "rows": len(lines),
                                 "sha256": digest(md_path)}

    manifest = {
        "unit": "P5-S02.7 T01 评价器缺陷修复、评价口径冻结与历史结果重评",
        "ruler_version": RULER_VERSION,
        "strict_gate": {k: list(v) for k, v in STRICT_ALLOWED.items()},
        "created_at": datetime.now(timezone.utc).isoformat(),
        "wall_seconds": round((datetime.now(timezone.utc) - started).total_seconds(), 2),
        "llm_calls": 0,
        "dimensions": list(DIMENSIONS),
        "rules": list(RULES_DOC),
        "reference_set": {"facts": sum(len(v) for v in refs.values()),
                          "by_document": {d: len(v) for d, v in refs.items()},
                          "sha256": frozen_sha,
                          "matches_u12b_ledger": frozen_unchanged,
                          "dir": str(REF_DIR)},
        "documents": {"values": list(DOCS),
                      "basis": "参考集里 facts_<doc>.json 存在的文献 ∩ 出口 records.jsonl 出现过的 document_id",
                      "exit": str(EX), "chain_root": str(S026), "u12b_ledger": str(U12B_DIR)},
        "prior_u12b_verdicts_loaded": len(prior),
        "unit_conversion_gaps": unit_conversion_gaps,
        "numeric_attribution_by_document": scope_by_doc,
        "reference_units_without_conversion_rule": dict(unsupported_units.most_common()),
        "multi_valued_reference_facts": {"count": len(multi_val), "fact_ids": multi_val},
        "known_false_hits": known,
        "strict_conflicts": conflict_rows,
        "d1_subject_basis_distribution": dict(d1_reason_dist),
        "subjects_pending_identity": d1_only_blockers,
        "subjects_pending_identity_count": len(d1_only_blockers),
        "baseline": {"dir": str(BASELINE_DIR), "rows": len(baseline_rows),
                     "unit": baseline_manifest.get("unit"),
                     "ruler_version": baseline_manifest.get("ruler_version"),
                     "strict_partitions": baseline_manifest.get("views") and {
                         k: (v or {}).get("summary", {}).get("strict")
                         for k, v in baseline_manifest["views"].items()},
                     "read_only": True},
        "migration": migration,
        "attribution": attribution_report,
        "views": {view: {"summary": b["summary"], "precision": b["precision"],
                         "candidate_rows": len(b["rows"]),
                         "demotions": sum(1 for d in demotions if d["view"] == view),
                         "prior_demotions": sum(1 for d in prior_demotions if d["view"] == view)}
                  for view, b in per_view.items()},
        "recount_from_disk": {"{0}|{1}".format(k[0], k[1]): v for k, v in recount.items()},
        "findings": findings,
        "self_checks": ctl,
        "outputs": files,
        "inputs_sha256_before": inputs_before,
        "inputs_sha256_after": {p: digest(pathlib.Path(p)) for p in inputs_before},
    }
    manifest["inputs_unmodified"] = (manifest["inputs_sha256_before"]
                                     == manifest["inputs_sha256_after"])
    strict_hits = sum(1 for b in per_view.values() for v in b["verdicts"] if v["strict"] == "HIT")
    manifest["strict_hits"] = strict_hits
    manifest["zero_strict_hit_finding"] = (strict_hits == 0)
    manifest["result"] = ("PASS" if ctl["all_pass"] and manifest["inputs_unmodified"] else "FAIL")
    (OUT / "revalidation_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"result": manifest["result"],
                      "prior_demotions": {v: sum(1 for d in prior_demotions if d["view"] == v)
                                          for v in per_view},
                      "views": {v: {"raw": b["summary"]["raw"], "strict": b["summary"]["strict"],
                                    "recall_raw": b["summary"]["recall_raw"],
                                    "recall_strict": b["summary"]["recall_strict"],
                                    "rows": len(b["rows"])} for v, b in per_view.items()},
                      "known_false_hits": known,
                      "strict_hits": strict_hits,
                      "ruler_version": RULER_VERSION,
                      "attribution_primary": attribution["primary_counts"],
                      "attribution_multi_label": {k: c for k, c in
                                                  attribution["multi_label_counts"].items() if c},
                      "baseline_b09_inapplicable": baseline_b09,
                      "migration_strict_moves": migration["strict_moves"],
                      "migration_dimension_moves": migration["dimension_moves"],
                      "numeric_check_unavailable": {v: b["summary"]["numeric_check_unavailable"]
                                                    for v, b in per_view.items()},
                      "strict_ruler_self_consistency": ctl.get("strict_ruler_self_consistency"),
                      "controls_failed": ctl["failed"],
                      "inputs_unmodified": manifest["inputs_unmodified"],
                      "outputs": {k: v["path"] for k, v in files.items()}},
                     ensure_ascii=False, indent=1))
    return 0 if manifest["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
