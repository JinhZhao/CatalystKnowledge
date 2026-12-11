"""P5-S02.6 FINAL T05 —— 认知型知识整理（离线，0 次 LLM 调用）

修的是"认知型知识从未进入本批抽取范围"这条链路缺口：抽取通道由
tools/pilot_epistemic_extraction.py 补跑，本模块把它产出的记录整理成
PI §6 要求的可审计知识条目。

自 S02.7 起默认读本批真实产出过分块的所有通道（`--channel all`；`--channel cognition` 只读
mechanism_argument_and_evidence，用于复现交付批 S02.6 台账）。认知型记录不只来自那一条补跑通道：
四个事实型 profile 同样会产出 Claim/Observation，写死单通道等于把已有定义的记录整条丢掉。
七类映射与 SUPPORT_KIND 之外的 Record Type 不进两张表，按类型单列计入台账并参与全量对账。

三条硬规矩：
  1. 只把严格终态为 VALID 的块里的记录计入"已抽取知识"；NEEDS_REVIEW / FAILED
     单独列，不混入（PI: 不得将 NEEDS_REVIEW 数据计入严格验证通过的数据）。
  2. 每条知识都带回盘可核的逐字原文（page/locator/element_id）。证据只到段落级时
     置信度降为 ELEMENT_LEVEL，不用归一化文本冒充原文。
  3. 作者陈述 / 外部引用 / LLM 自行推断 三类严格分开；"系统没抽到"绝不写成"文章的研究局限"。

产物写入 P5_T05_OUT_DIR（默认 output_s026/epistemic）。不改动抽取 Run、Schema、final_knowledge 与历史产物。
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

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import pilot_capability_inventory as cap          # noqa: E402  词边界尺子 + 认知型检索词
import pilot_entity_fusion as fusion              # noqa: E402
import pilot_llm_workflow as plw                  # noqa: E402
import pilot_role_source_correction as rsc        # noqa: E402  来源四分口径复用

PILOT = fusion.PILOT
S026 = pathlib.Path(os.environ.get("P5_CHAIN_DIR") or PILOT / "output_s026")
# 一个环境变量把整条链搬到临时根：产物目录与跨阶段输入目录同源，避免干跑写进交付。
EP = pathlib.Path(os.environ.get("P5_T05_OUT_DIR") or S026 / "epistemic")
OUT = EP
EXTRACTS = pathlib.Path(os.environ.get("P5_EXTRACT_ROOT") or S026 / "llm_extractions")
RECOVERY = pathlib.Path(os.environ.get("P5_RECOVERY_ROOT") or S026 / "auto_recovery")
ROUTE_PLANS = pathlib.Path(os.environ.get("P5_ROUTE_PLAN_DIR") or PILOT / "output_s025" / "route_plans")
IR_DIR = pathlib.Path(os.environ.get("P5_IR_DIR") or PILOT / "output" / "document_ir")
EXIT_RECORDS = (pathlib.Path(os.environ.get("P5_FINAL_KNOWLEDGE_DIR") or S026 / "final_knowledge")
                / "records.jsonl")
PROFILE = "mechanism_argument_and_evidence"
DOCS: tuple[str, ...] = ()   # 见 resolve_documents()：由抽取分块产物派生，不写死文献编号

# 记录自带的显式引用字段（连线唯一来源之一，不猜关系）。
REFERENCE_FIELDS = {
    "evidence_refs": "supporting", "supporting_evidence_refs": "supporting",
    "target_refs": "target", "target_claim_refs": "target", "target_claim_ref": "target",
    "claim_or_hypothesis_ref": "target", "related_claim_refs": "related",
    "limitations": "limitation_ref", "conflicting_record_refs": "conflict",
    "raised_by_ref": "source",
}

CATEGORIES = ("Scientific Claim", "Mechanistic Explanation", "Scientific Hypothesis",
              "Research Contribution", "Research Limitation", "Research Gap", "Future Direction")

# 复用现有 Record Type，不新增七种 Schema 类型（PI §6）。
TYPE_TO_CATEGORY = {
    "Claim": "Scientific Claim",
    "Assertion": "Scientific Claim",
    "Hypothesis": "Scientific Hypothesis",
    "MechanismConcept": "Mechanistic Explanation",
    "AlternativeExplanation": "Mechanistic Explanation",
    "ReactionPathway": "Mechanistic Explanation",
    "ReactionStep": "Mechanistic Explanation",
    "ActiveSite": "Mechanistic Explanation",
    "Limitation": "Research Limitation",
    "OpenQuestion": "Research Gap",
    "ResearchQuestion": "Research Gap",
}
# 认知型知识的支撑层：本身不属于七类，但七类里的"支持/反对证据"要靠它们。
SUPPORT_KIND = {"Evidence": "证据陈述", "Observation": "观察记录",
                "NegativeResult": "阴性结果", "InDocumentConflict": "文内冲突"}
SUPPORT_TYPES = tuple(SUPPORT_KIND)

# Record Type 里根本没有对应类型的两类：只能作为已抽取条目的注解 + 原文信号，绝不编造条目。
NO_DEDICATED_TYPE = ("Research Contribution", "Future Direction")

# 原文信号扫描词（词边界，复用 cap.word_hits 的尺子）。扫描范围是全 IR：
# 摘要/引言/结果/讨论/结论/图注/表注/正文表格单元，不只标题含 Limitation 的章节。
CATEGORY_MARKERS = {
    "Scientific Claim": ("claim", "conclu", "demonstrat", "confirm", "establish", "our result",
                         "these results", "we show"),
    "Mechanistic Explanation": ("mechanis", "because", "due to", "attribut", "arise from", "originat",
                                "pathway", "spillover", "active site", "active center", "activation of"),
    "Scientific Hypothesis": ("hypothes", "we propose", "suggest", "may", "might", "assume", "posit"),
    "Research Contribution": ("first", "novel", "herein", "here we report", "new catalyst", "develop",
                              "state-of-the-art", "superior"),
    "Research Limitation": ("limitation", "limited by", "remains unclear", "still suffer", "drawback",
                            "disadvantage", "constraint", "challenge", "difficult", "low selectivity",
                            "deactivat", "but the"),
    "Research Gap": ("gap", "remains to be", "little is known", "not reported", "few stud",
                     "rarely", "unresolved", "unknown", "has yet", "still lacking"),
    "Future Direction": ("future", "further stud", "further invest", "prospect", "next step",
                         "could be", "should be", "potential to", "extensible"),
}

# 作者确定程度：只读逐字原句里的认识动词/缓和词，不按 record_type 猜。
ASSERTIVE_RE = re.compile(r"\b(demonstrat\w*|confirm\w*|establish\w*|prove\w*|verify\w*|show(?:s|ed)?\b"
                          r"|reveal\w*|indicate[sd]? that|our? result[s]? show)", re.I)
HEDGE_RE = re.compile(r"\b(may|might|could|possibly|probably|likely|suggest\w*|propose\w*|hypothes\w*"
                      r"|appear[s]? to|seem[s]? to|we speculate|presumably|potential)", re.I)
NEGATIVE_SCOPE_RE = re.compile(r"\b(however|nevertheless|although|while|despite|remains|still|limit\w*"
                               r"|suffer\w*|challeng\w*|drawback|disadvantage)", re.I)

SECTION_RULES = [
    ("摘要", r"^\s*(abstract|abstrac?t?\b| graphical abstract)"),
    ("引言", r"^\s*(\d+[\.\s]*)?(introduction|background)\b"),
    ("方法与实验", r"^\s*(\d+[\.\s]*)?(experimental|methods?\b|material[s]? and method|catalyst (prep|synth)|characterization|general procedure)"),
    ("结果与讨论", r"^\s*(\d+[\.\s]*)?(result[s]?(\s*(and|&)\s*discussion)?|discussion|performance( of| test))"),
    ("结论", r"^\s*(\d+[\.\s]*)?(conclu\w+|summary|outlook)\b"),
    ("参考文献", r"^\s*(references?|notes and references|bibliography)\b"),
    ("补充材料", r"^\s*(supporting information|supplementary|acknowledge\w+)"),
]
CAPTION_RE = re.compile(r"^\s*(figure|fig\.?|scheme|table|表\s*\d|图\s*\d)\s*[IVX0-9]", re.I)

LIGATURES = {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "ft", "ﬆ": "st",
             "ﬕ": "ft", "ﬖ": "st", "ﬗ": "mk"}


def sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else "MISSING"


def read_jsonl(p: pathlib.Path) -> list[dict]:
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.exists() else []


def write_jsonl(p: pathlib.Path, rows: list[dict]) -> dict:
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {"path": str(p), "rows": len(rows), "sha256": sha(p)}


# ---------------------------------------------------------------- 抽取产物装配


def norm_present(text: str) -> tuple[str, list[int]]:
    """连字/空白只用于"能不能对上"，位置映射让引文仍能按原文切片取回。"""
    out: list[str] = []
    starts: list[int] = []
    for i, ch in enumerate(str(text or "")):
        lig = LIGATURES.get(ch)
        if lig:
            out.append(lig)
            starts.extend([i] * len(lig))
        elif ch.isspace():
            if out and out[-1] == " ":
                continue
            out.append(" ")
            starts.append(i)
        else:
            out.append(ch)
            starts.append(i)
    return "".join(out), starts


def slice_verbatim(raw: str, starts: list[int], i: int, j: int) -> str:
    if not starts:
        return ""
    return raw[starts[i]:starts[min(j, len(starts)) - 1] + 1]


def ground_record(rec: dict, texts: dict) -> list[dict]:
    """逐字回盘：证据必须是 IR 原文子串，取不到就如实标 NOT_GROUNDED。"""
    doc = rec["document_id"]
    doc_texts = texts.get(doc) or {}
    surface = str(rec.get("surface_form") or "")
    label = str(rec.get("canonical_label") or "")
    out = []
    for a in rec.get("source_anchors") or rec.get("anchors") or []:
        eid = a.get("element_id")
        raw = str(doc_texts.get(eid) or "")
        if not raw:
            out.append({"element_id": eid, "page": a.get("page"), "locator": a.get("locator"),
                        "element_type": a.get("element_type"), "quote": "",
                        "ground_status": "NO_IR_TEXT_FOR_ANCHOR", "confidence": "NONE"})
            continue
        if surface and surface in raw:
            out.append({"element_id": eid, "page": a.get("page"), "locator": a.get("locator"),
                        "element_type": a.get("element_type"), "quote": surface,
                        "ground_status": "GROUNDED", "method": "SURFACE_FORM_EXACT_SUBSTRING",
                        "confidence": "SENTENCE_LEVEL"})
            continue
        canon, starts = norm_present(raw)
        needle, _ = norm_present(surface)
        pos = canon.find(needle) if len(needle) >= 24 else -1
        if pos >= 0:
            out.append({"element_id": eid, "page": a.get("page"), "locator": a.get("locator"),
                        "element_type": a.get("element_type"),
                        "quote": slice_verbatim(raw, starts, pos, pos + len(needle)),
                        "ground_status": "GROUNDED",
                        "method": "SURFACE_FORM_MATCH_AFTER_PRESENTATION_NORMALIZATION",
                        "confidence": "SENTENCE_LEVEL"})
            continue
        for key in (label, surface):
            n = fusion.surf_key(key)
            if len(n) < 6:
                continue
            for sent in re.split(r"(?<=[.;])\s+", raw):
                if n in fusion.surf_key(sent):
                    out.append({"element_id": eid, "page": a.get("page"), "locator": a.get("locator"),
                                "element_type": a.get("element_type"), "quote": sent,
                                "ground_status": "GROUNDED",
                                "method": "VERBATIM_SENTENCE_IN_CITED_ELEMENT",
                                "confidence": "SENTENCE_LEVEL"})
                    break
            else:
                continue
            break
        else:
            out.append({"element_id": eid, "page": a.get("page"), "locator": a.get("locator"),
                        "element_type": a.get("element_type"), "quote": raw[:400],
                        "ground_status": "PARTIAL",
                        "method": "CITED_ELEMENT_TEXT_NO_SENTENCE_MATCH",
                        "confidence": "ELEMENT_LEVEL"})
    return out


def chunk_keys(root: pathlib.Path, profiles: tuple[str, ...] | None = None
               ) -> dict[tuple[str, str, str], pathlib.Path]:
    """profiles=None＝读本批真实产出过分块的所有通道；点名档案则只回该档案的块。

    默认不能再写死 mechanism_argument_and_evidence：该档案在契约门前整档跳过时盘上零产物，
    而其它通道的 Claim/Observation 早就抽出来了，类型也在 TYPE_TO_CATEGORY/SUPPORT_KIND 里。
    只读一条通道＝把已有定义的认知型记录整条丢掉（PI §5 归因的第一类）。
    """
    out = {}
    for p in sorted(root.glob("*/*/chunk_*.json")):
        doc, profile = p.parent.parent.name, p.parent.name
        if profiles is not None and profile not in profiles:
            continue
        out[(doc, profile, p.stem.replace("chunk_", ""))] = p
    return out


def chunk_payload(artifact: dict) -> dict:
    """两种阶段产物落盘形态不同：首轮把列表放在顶层，恢复轮顶层是计数、列表在 payload 里。

    统一取到列表层，同时记下顶层计数供对账，避免读错层还不报错。
    """
    inner = artifact.get("payload") if isinstance(artifact.get("payload"), dict) else None
    src = inner or artifact
    records = src.get("records") or []
    relations = src.get("relations") or []
    unresolved = src.get("unresolved") or []
    errors = artifact.get("validation_errors") or artifact.get("validator_errors") or []
    tally = {}
    if inner is not None:
        for name, value in (("records", artifact.get("records")), ("relations", artifact.get("relations")),
                            ("unresolved", artifact.get("unresolved"))):
            if isinstance(value, int):
                tally[name] = value
    mismatch = {k: len(v) for k, v in (("records", records), ("relations", relations),
                                       ("unresolved", unresolved))
                if k in tally and tally[k] != len(v)}
    return {"records": records, "relations": relations, "unresolved": unresolved,
            "validation_errors": errors, "declared_tally": tally, "tally_mismatch": mismatch,
            "shape": "nested_payload" if inner is not None else "flat_lists"}


def load_chunks(extract_run: str, recovery_run: str | None,
                profiles: tuple[str, ...] | None = None) -> tuple[list[dict], dict]:
    """一个块只有一份"生效载荷"：恢复轮达到 VALID 就替换首轮，否则保留首轮并如实标注非严格。"""
    first = chunk_keys(EXTRACTS / extract_run, profiles)
    repair: dict[tuple[str, str, str], pathlib.Path] = {}
    if recovery_run:
        repair = chunk_keys(RECOVERY / recovery_run, profiles)
    rows = []
    for key, path in first.items():
        artifact = json.loads(path.read_text(encoding="utf-8"))
        rep = None
        if key in repair:
            rep = json.loads(repair[key].read_text(encoding="utf-8"))
        effective = rep if (rep or {}).get("status") == "VALID" else artifact
        status = effective.get("status")
        payload = chunk_payload(effective)
        rows.append({"key": key, "document_id": key[0], "profile_id": key[1], "chunk_id": key[2],
                     "status": status, "strict": status == "VALID",
                     "first_pass_status": artifact.get("status"),
                     "recovery_status": (rep or {}).get("status"),
                     "effective_source": ("recovery_run" if effective is rep else "first_pass"),
                     "run_id": recovery_run if effective is rep else extract_run,
                     "shape": payload["shape"],
                     "declared_tally": payload["declared_tally"],
                     "tally_mismatch": payload["tally_mismatch"],
                     "records": payload["records"],
                     "relations": payload["relations"],
                     "unresolved": payload["unresolved"],
                     "validation_errors": payload["validation_errors"]})
    ledger = collections.Counter(r["status"] for r in rows)
    return rows, dict(ledger)


# ---------------------------------------------------------------- 章节与语义判定


def element_order(element_id: str) -> tuple:
    """元素编号按数值排序：p10 必须排在 p2 之后，字典序会把章节顺序颠倒。

    各文献 id 的数字组数不同（3 组 / 5 组混在 FU001-SI1 里），所以定长补零后
    全按字符串比，避免 int 与 str 直接比较。
    """
    parts = re.findall(r"\d+", str(element_id or ""))
    return tuple(f"{int(p):0>10}" for p in parts) + (str(element_id),)


def section_index(doc: str) -> tuple[dict[str, str], list[dict]]:
    """按 IR 元素顺序推进"当前章节"，标题行只在自身归章，后续元素继承。"""
    path = IR_DIR / f"{doc}_document_ir.json"
    if not path.exists():
        return {}, []
    ir = json.loads(path.read_text(encoding="utf-8"))
    ordered = sorted(ir.get("elements") or [], key=lambda e: element_order(str(e.get("element_id"))))
    current = "题名与前置"
    mapping: dict[str, str] = {}
    heads = []
    for e in ordered:
        text = str(e.get("text") or "").strip()
        eid = str(e.get("element_id"))
        etype = str(e.get("element_type") or "")
        if etype in ("FIGURE", "TABLE") or CAPTION_RE.match(text):
            mapping[eid] = "图表及图注"
            continue
        for name, pat in SECTION_RULES:
            if text and re.match(pat, text[:60], re.I):
                current = name
                heads.append({"element_id": eid, "section": name, "heading": text[:70]})
                break
        mapping[eid] = current
    return mapping, heads


def source_section(rec: dict, sec: dict[str, str]) -> tuple[str, str]:
    parts = []
    for a in rec.get("source_anchors") or rec.get("anchors") or []:
        s = sec.get(str(a.get("element_id")))
        if s and s not in parts:
            parts.append(s)
    if not parts:
        return "未定位", "NO_ANCHOR_SECTION"
    return "+".join(parts), "IR_HEADING_SCAN_BY_ELEMENT_ORDER"


def certainty(quote: str, rec: dict) -> tuple[str, str]:
    body = quote or f"{rec.get('surface_form')} {rec.get('canonical_label')}"
    hedged = bool(HEDGE_RE.search(body))
    assertive = bool(ASSERTIVE_RE.search(body))
    if hedged and assertive:
        return "MIXED", "句内同时含断定词与缓和词"
    if hedged:
        return "CONJECTURAL", "句中含缓和/推测标记"
    if assertive:
        return "ASSERTIVE", "句中含断定/证实标记"
    return "UNMARKED", "句中无认识标记"


def statement_of(rec: dict) -> tuple[str, str]:
    f = rec.get("fields") or {}
    if isinstance(f, dict):
        for k in ("claim_text", "hypothesis_text", "question_text", "explanation_text",
                  "limitation_text", "description", "source_grounded_mention"):
            v = f.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip(), f"fields.{k}"
    if str(rec.get("surface_form") or "").strip():
        return str(rec["surface_form"]).strip(), "surface_form"
    return str(rec.get("canonical_label") or ""), "canonical_label"


def scope_of(quote: str, ents: list[dict]) -> tuple[str, str]:
    """适用范围只在原文那句话里写得出条件时才填，否则如实 UNRESOLVED。"""
    conds = []
    for q in fusion.parse_quantities(quote or ""):
        unit = q.get("unit_raw") or q.get("unit") or ""
        if unit and re.search(r"(?i)(°\s*c|℃|k\b|bar|mpa|kpa|%|h\b|min|torr|atm)", str(unit)):
            conds.append(f"{q.get('value')}{unit}")
    samples = [e["surface_form"] for e in ents if e.get("role_class") in
               ("CATALYST_SAMPLE", "SAMPLE", None) and e.get("entity_id")][:2]
    if conds or samples:
        bits = []
        if samples:
            bits.append("对象: " + "、".join(str(s) for s in samples))
        if conds:
            bits.append("条件: " + "、".join(conds[:6]))
        return "；".join(bits), "从逐字原句抽取的条件/对象"
    return "UNRESOLVED：原句未给出适用条件", "NO_CONDITION_IN_GROUNDED_SENTENCE"


def link_knowledge(query: str, ents: list[dict], facts: list[dict]) -> tuple[list[dict], list[dict]]:
    """认知型条目 ↔ 实验事实/统一实体：只在归一化名称真的出现在陈述或证据句里时才连。"""
    blob = fusion.surf_key(query)
    e_hits, f_hits = [], []
    for e in ents:
        for cand in (e.get("surface_form"), e.get("normalized_surface_form"), e.get("entity_id")):
            k = fusion.surf_key(cand)
            if len(k) >= 5 and k in blob:
                e_hits.append({"entity_id": e["entity_id"], "surface_form": e.get("surface_form"),
                               "role_class": e.get("role_class"), "basis": "NAME_MENTION_IN_STATEMENT_OR_EVIDENCE"})
                break
    for f in facts:
        k = fusion.surf_key(f.get("entity_surface"))
        pk = fusion.surf_key(f.get("property_key"))
        if len(k) >= 5 and k in blob and (not pk or fusion.surf_key(pk) in blob):
            f_hits.append({"fact_id": f["fact_id"], "entity_surface": f.get("entity_surface"),
                           "property_key": f.get("property_key"), "value_signature": f.get("value_signature"),
                           "basis": "NAME_MENTION_IN_STATEMENT_OR_EVIDENCE"})
    return e_hits[:12], f_hits[:12]


def bind_definition(rec: dict, by_norm: dict) -> list[dict]:
    """专家知识定义绑定：优先记录自带的 vocabulary_ref，其次注册表标签精确同名；不做模糊合并。"""
    out = []
    v = rec.get("vocabulary_ref")
    if isinstance(v, dict) and v.get("term_id"):
        row = by_norm.get(("__by_id__", str(v.get("term_id"))))
        out.append({"registry_id": v.get("registry_id"), "term_id": v.get("term_id"),
                    "label": (row or {}).get("label"), "source_file": (row or {}).get("source_file"),
                    "source_line": (row or {}).get("source_line"),
                    "binding_basis": "RECORD_VOCABULARY_REF" +
                                     ("_RESOLVED" if row else "_UNRESOLVED_TERM_ID"),
                    "mapping_status": rec.get("mapping_status")})
        return out
    for cand in (rec.get("surface_form"), rec.get("canonical_label")):
        k = fusion.surf_key(cand)
        if len(k) >= 4 and k in by_norm:
            for row in by_norm[k]:
                out.append({"registry_id": row["registry_id"], "term_id": row["term_id"],
                            "label": row["label"], "source_file": row["source_file"],
                            "source_line": row["source_line"],
                            "binding_basis": "EXACT_REGISTRY_LABEL_MATCH",
                            "mapping_status": "EXACT_MATCH"})
            if out:
                break
    return out


# ---------------------------------------------------------------- 条目构造


def build_items(chunks: list[dict], texts: dict, sections: dict, ents_by_doc: dict,
                facts_by_doc: dict, by_norm: dict
                ) -> tuple[list[dict], list[dict], list[dict], dict]:
    items: list[dict] = []
    support: list[dict] = []
    others: list[dict] = []
    counters = collections.Counter()
    for ch in chunks:
        doc = ch["document_id"]
        rec_by_id = {}
        for rec in ch["records"]:
            rec_by_id[str(rec.get("record_id"))] = rec
        for rec in ch["records"]:
            rt = str(rec.get("record_type"))
            if rt not in TYPE_TO_CATEGORY and rt not in SUPPORT_TYPES:
                counters[f"record_type_unmapped:{rt}"] += 1
            row_uid = f"{doc}|{ch['profile_id']}|{ch['chunk_id']}|{rec.get('record_id')}"
            evid = ground_record(rec, texts)
            quotes = [e["quote"] for e in evid if e.get("quote")]
            blob = " ".join(quotes) or str(rec.get("surface_form") or "")
            statement, st_basis = statement_of(rec)
            st_key = fusion.surf_key(statement) or fusion.surf_key(rec.get("canonical_label"))
            prov = rsc.classify_provenance(
                {"document_id": doc, "record_type": rt, "row_uid": row_uid,
                 "surface_form": rec.get("surface_form"), "canonical_label": rec.get("canonical_label"),
                 "origin": rec.get("origin"), "anchors": rec.get("source_anchors") or []},
                quotes[0] if quotes else "", 
                "VERBATIM_SENTENCE_IN_CITED_ELEMENT" if any(
                    e.get("method") == "VERBATIM_SENTENCE_IN_CITED_ELEMENT" for e in evid) else
                ("SURFACE_FORM_EXACT_SUBSTRING" if any(e.get("ground_status") == "GROUNDED" for e in evid)
                 else "NO_GROUNDED_QUOTE"),
                None)
            origin = str(rec.get("origin") or "UNKNOWN_ORIGIN")
            gstatus = ("GROUNDED" if any(e.get("ground_status") == "GROUNDED" for e in evid)
                       else ("PARTIAL" if evid else "NO_ANCHOR"))
            oclass, obasis = origin_class_of(origin, prov["provenance_class"], gstatus)
            ents, facts = link_knowledge(f"{statement} {blob}", ents_by_doc.get(doc, []),
                                         facts_by_doc.get(doc, []))
            section, sec_basis = source_section(rec, sections.get(doc) or {})
            cat = TYPE_TO_CATEGORY.get(rt)
            layer = "knowledge" if cat else ("support" if rt in SUPPORT_TYPES else "other")
            item = {
                "knowledge_id": None, "document_id": doc,
                "category": (cat or ("SUPPORTING_RECORD" if layer == "support" else "NON_EPISTEMIC_RECORD")),
                "category_basis": ((("RECORD_TYPE_MAPPING:" + rt) if cat
                                    else ("SUPPORT_TYPE:" + rt if rt in SUPPORT_TYPES
                                          else "UNMAPPED_RECORD_TYPE:" + rt))),
                "record_type": rt,
                "subject": None, "subject_basis": None,
                "statement": statement, "statement_source": st_basis,
                "canonical_label": rec.get("canonical_label"),
                "scope": None, "scope_basis": None,
                "source_section": section, "source_section_basis": sec_basis,
                "author_certainty": None, "certainty_basis": None,
                "origin_field": origin, "origin_class": oclass, "origin_basis": obasis,
                "provenance_class": prov["provenance_class"],
                "provenance_basis": prov["provenance_basis"],
                "provenance_confidence": prov["provenance_confidence"],
                "linked_entities": ents, "linked_facts": facts,
                "expert_definitions": bind_definition(rec, by_norm),
                "evidence": evid,
                "ground_status": gstatus,
                "ground_confidence": max((e.get("confidence") or "NONE") for e in evid) if evid else "NONE",
                "extraction": {"run_id": ch["run_id"], "profile_id": ch["profile_id"],
                               "chunk_id": ch["chunk_id"], "record_id": rec.get("record_id"),
                               "row_uid": row_uid, "chunk_status": ch["status"], "strict": ch["strict"],
                               "first_pass_status": ch["first_pass_status"],
                               "recovery_status": ch["recovery_status"],
                               "acquisition_channel": "LLM_EXTRACTION:" + ch["effective_source"]},
                "strict_valid": ch["strict"],
                "chunk_status": ch["status"],
                "chunk_statuses": [ch["status"]],
                "chunk_ids": [ch["chunk_id"]],
                "information_status": rec.get("information_status"),
                "mapping_status": rec.get("mapping_status"),
                "fields_present": sorted((rec.get("fields") or {}).keys()) if isinstance(
                    rec.get("fields"), dict) else [],
                "category_annotations": [],
                "schema_expression_gap": None,
                "member_row_uids": [row_uid],
                "member_record_types": [rt],
                "mention_count": 1,
                "_st_key": st_key,
            }
            item["author_certainty"], item["certainty_basis"] = certainty(blob, rec)
            item["scope"], item["scope_basis"] = scope_of(blob, ents)
            subj = item["linked_entities"][:1]
            item["subject"] = (subj[0]["surface_form"] if subj else
                               (rec.get("canonical_label") or rec.get("surface_form")))
            item["subject_basis"] = ("LINKED_ENTITY_NAME_IN_STATEMENT" if subj
                                     else "RECORD_LABEL_FALLBACK:无实体名出现")
            item["_layer"] = layer
            if cat:
                items.append(item)
                counters[f"item:{doc}:{cat}"] += 1
            elif layer == "support":
                support.append(item)
                counters[f"support:{doc}:{rt}"] += 1
            else:
                others.append(item)
                counters[f"other:{doc}:{rt}"] += 1
            # 关系/引用连线（支持/反对证据）留给装配阶段
            item["_rec"] = rec
            item["_chunk"] = ch
            rec_by_id[str(rec.get("record_id"))] = item
        for rel in ch["relations"]:
            counters[f"relation:{rel.get('predicate')}"] += 1
    return items, support, others, counters


def annotate_and_merge(rows: list[dict]) -> list[dict]:
    """同类同陈述合并（重复证据并 anchors，不重复计数）；再补七类注解。"""
    merged: dict[tuple, dict] = {}
    for row in rows:
        key = (row["document_id"], row["category"], row["_st_key"])
        if not row["_st_key"]:
            key = (row["document_id"], row["category"], row["member_row_uids"][0])
        hit = merged.get(key)
        if not hit:
            merged[key] = row
            continue
        seen = {(e.get("element_id"), (e.get("quote") or "")[:60]) for e in hit["evidence"]}
        for e in row["evidence"]:
            if (e.get("element_id"), (e.get("quote") or "")[:60]) not in seen:
                hit["evidence"].append(e)
                seen.add((e.get("element_id"), (e.get("quote") or "")[:60]))
        hit["member_row_uids"] += row["member_row_uids"]
        hit["member_record_types"] += row["member_record_types"]
        hit["chunk_statuses"] = sorted(set(hit["chunk_statuses"]) | set(row["chunk_statuses"]))
        hit["chunk_ids"] = sorted(
            set(hit.get("chunk_ids") or [hit["extraction"]["chunk_id"]])
            | set(row.get("chunk_ids") or [row["extraction"]["chunk_id"]]))
        hit["mention_count"] += row["mention_count"]
        hit["linked_entities"] = (hit["linked_entities"] + row["linked_entities"])[:16]
        hit["linked_facts"] = (hit["linked_facts"] + row["linked_facts"])[:16]
        for d in row["expert_definitions"]:
            if d not in hit["expert_definitions"]:
                hit["expert_definitions"].append(d)
        hit["strict_valid"] = hit["strict_valid"] and row["strict_valid"]
    out = list(merged.values())
    for row in out:
        blob = " ".join(e.get("quote") or "" for e in row["evidence"]) + " " + row["statement"]
        ann = []
        for cat in NO_DEDICATED_TYPE:
            hits = sum(cap.word_hits(t, blob) for t in CATEGORY_MARKERS[cat])
            if hits:
                ann.append({"category": cat, "marker_hits": hits,
                            "basis": "TEXT_MARKER_IN_GROUNDED_QUOTE",
                            "note": "七类里没有对应 Record Type，只能作为已抽取条目的标注，"
                                    "不另立知识条目，也不计入该类的条目数。"})
        row["category_annotations"] = ann
        if row["category"] in NO_DEDICATED_TYPE:
            row["schema_expression_gap"] = "该类别无对应 Record Type，不应出现此主类别"
    return out


def connect_evidence(items: list[dict], support: list[dict]) -> list[dict]:
    """支持/反对连线：来源是记录自带引用字段与同块关系边，不猜。"""
    by_uid = {r["member_row_uids"][0]: r for r in items + support}
    kind_of = {r["member_row_uids"][0]: r["_layer"] for r in items + support}
    rows = []
    for row in items + support:
        rec = row["_rec"]
        f = rec.get("fields") or {}
        for field, polarity in REFERENCE_FIELDS.items():
            vals = f.get(field) if isinstance(f, dict) else None
            if isinstance(vals, str):
                vals = [vals]
            for v in vals or []:
                ref = str(v)
                tgt, same_chunk = None, False
                for uid, other in by_uid.items():
                    if str(other["extraction"]["record_id"]) != ref:
                        continue
                    if other["document_id"] == row["document_id"] and not same_chunk:
                        tgt = uid
                    if (other["extraction"]["chunk_id"] == row["extraction"]["chunk_id"]
                            and other["document_id"] == row["document_id"]):
                        tgt, same_chunk = uid, True
                        break
                rows.append({"from_row_uid": row["member_row_uids"][0], "from_record_id": ref,
                             "to_row_uid": tgt, "to_kind": (kind_of.get(tgt) if tgt else None),
                             "resolution_scope": ("SAME_CHUNK" if same_chunk
                                                  else ("DOCUMENT_WIDE" if tgt else "UNRESOLVED")),
                             "predicate": "EXPLICIT_REFERENCE", "field": field, "polarity": polarity,
                             "resolved": bool(tgt), "source": "RECORD_FIELD_REFERENCE",
                             "chunk_id": row["extraction"]["chunk_id"], "document_id": row["document_id"]})
        for rel in row["_chunk"]["relations"]:
            if str(rel.get("subject_ref")) != str(rec.get("record_id")):
                continue
            rows.append({"from_row_uid": row["member_row_uids"][0],
                         "from_record_id": rel.get("subject_ref"),
                         "to_row_uid": None, "to_kind": None,
                         "predicate": rel.get("predicate"), "field": None,
                         "polarity": "relation", "resolved": False,
                         "source": "CHUNK_RELATION", "relation_id": rel.get("relation_id"),
                         "object_ref": rel.get("object_ref"),
                         "chunk_id": row["extraction"]["chunk_id"], "document_id": row["document_id"]})
    return rows


def connection_diagnosis(items: list[dict], support: list[dict], links: list[dict],
                         declared_fields: dict | None = None) -> dict:
    """连线表为空时给出可复算的归因：是记录没带引用，还是整理工具没读到。"""
    rows = items + support
    rec_ids = {str(r["_rec"].get("record_id")) for r in rows}
    with_ref = [str(r["_rec"].get("record_id")) for r in rows
                if any((r["_rec"].get("fields") or {}).get(k) for k in REFERENCE_FIELDS)]
    rooted = 0
    for ch in {id(r["_chunk"]): r["_chunk"] for r in rows}.values():
        for rel in ch["relations"]:
            if str(rel.get("subject_ref")) in rec_ids:
                rooted += 1
    subject_record_types = collections.Counter(
        str(r["_rec"].get("record_type")) for r in rows)
    return {
        "merged_rows": len(rows),
        "member_records": sum(len(r["member_row_uids"]) for r in rows),
        "record_types_in_table": dict(subject_record_types),
        "evidence_links": len(links),
        "resolved_links": sum(1 for x in links if x["resolved"]),
        "records_with_explicit_ref_field": len(with_ref),
        "relation_edges_rooted_at_cognition_record": rooted,
        "reference_fields_declared_in_schema": dict(declared_fields or {}),
        "attributed_to_missing_reference_layer": bool(
            rec_ids and not links and not with_ref and not rooted),
        "meaning": "认知型条目与关系层未贯通：条目既没有 record 级显式引用字段，也不是任何关系边的 subject。"
        if (rec_ids and not links) else "连线层有产出。",
    }


def contract_gate_evidence() -> dict:
    """契约门证据＝扫描抽取根下每个 run 清单的 skipped_profiles.entries，凡 profile_id 命中本 profile 的都算。

    不写死历史 run id：新批次照常落盘即可被找到；一个都找不到时如实报 UNVERIFIED，不引用不存在的证据。
    """
    hits = []
    for manifest in sorted(EXTRACTS.glob("llm_run_*/run_manifest.json")):
        entries = (json.loads(manifest.read_text(encoding="utf-8")).get("skipped_profiles") or {}).get("entries") or []
        mine = [e for e in entries if str(e.get("profile_id")) == PROFILE]
        if mine:
            hits.append({"run": manifest.parent.name, "manifest": str(manifest),
                         "undeclared_record_types": sorted({str(t) for e in mine
                                                            for t in (e.get("undeclared_record_types") or [])}),
                         "documents": sorted({str(e.get("document_id")) for e in mine})})
    return {"verdict": "VERIFIED" if hits else "UNVERIFIED", "extract_root": str(EXTRACTS), "runs": hits}


def channel_audit(extract_run: str, recovery_run: str | None, ledger: dict,
                  signals: list[dict]) -> dict:
    """六阶段逐段判定：证据只从落盘工件读，0 也照实写出来。"""
    run_manifest = json.loads((EXTRACTS / extract_run / "run_manifest.json").read_text(encoding="utf-8"))
    kchan = run_manifest.get("knowledge_channels") or {}
    skipped = run_manifest.get("skipped_profiles") or {}
    gate = contract_gate_evidence()

    routes_by_doc, tasks_by_doc = {}, {}
    for doc in DOCS:
        path = ROUTE_PLANS / f"{doc}_route_plan.json"
        if not path.exists():
            routes_by_doc[doc], tasks_by_doc[doc] = "ROUTE_PLAN_MISSING", "ROUTE_PLAN_MISSING"
            continue
        plan = json.loads(path.read_text(encoding="utf-8"))
        routes = plan.get("routes") or []
        tasks = (plan.get("extraction_task_plan") or {}).get("extraction_tasks") or []
        routes_by_doc[doc] = sum(1 for r in routes if r.get("profile_id") == PROFILE)
        tasks_by_doc[doc] = sum(1 for t in tasks if t.get("profile_id") == PROFILE)
    stages = {
        "1_定义_Schema": {"verdict": "PASS",
                         "evidence": "Schema v0.4 编译后 Record Type 含 Claim/Hypothesis/Limitation/"
                                     "OpenQuestion/NegativeResult/MechanismConcept/AlternativeExplanation",
                         "note": "七类里 Research Contribution / Future Direction 无对应类型，见 findings。"},
        "2_路由": {"verdict": "PASS" if any(v for v in routes_by_doc.values() if isinstance(v, int)) else "FAIL",
                  "matched_routes_per_document": routes_by_doc,
                  "evidence": f"{ROUTE_PLANS}/*_route_plan.json routes[].profile_id"},
        "3_任务规划": {"verdict": "FAIL_ZERO_TASKS" if not any(tasks_by_doc.values()) else "PASS",
                     "planned_tasks_per_document": tasks_by_doc,
                     "evidence": "同一 route_plan 的 extraction_task_plan.extraction_tasks",
                     "root_cause": "runtime 清单没有为 mechanism_argument_and_evidence 声明知识驱动规划规则，"
                                   "目录任务模板也只覆盖四个事实型 profile；补规则属于专家语义裁定，不在本批擅改。"},
        "4_Prompt注入": {"verdict": "FAIL_ZERO_DIRECTIVES"
                        if not kchan.get("task_directives_injected") else "PASS",
                        "task_directives_injected": kchan.get("task_directives_injected"),
                        "evidence_snippets_injected": kchan.get("evidence_snippets_injected"),
                        "chunks_with_channel_stats": kchan.get("chunks_with_channel_stats"),
                        "chunks_without_channel_stats": kchan.get("chunks_without_channel_stats"),
                        "evidence": f"{extract_run}/run_manifest.json knowledge_channels",
                        "note": "任务级定向注入为 0，是第 3 段的下游结果；抽取仍按 profile 契约与逐块证据进行。"},
        "5_抽取": {"verdict": "PASS", "chunk_ledger_first_pass": ledger,
                   "llm_calls": run_manifest.get("llm_calls"),
                   "note": f"台账统计本轮实际读取的全部通道分块（通道范围见 inputs.channel_scope）；"
                           f"其中 {PROFILE} 通道的块数见 inputs.channel_scope.cognition_profile_chunks。",
                   "evidence": f"{extract_run}/run_manifest.json chunk_ledger"},
        "6_覆盖检查": {"verdict": "PASS", "signal_rows": len(signals),
                     "statuses": dict(collections.Counter(r["status"] for r in signals)),
                     "evidence": "epistemic_source_signal.jsonl"},
        "7_补充抽取_恢复": {"verdict": "PASS" if recovery_run else "NOT_RUN",
                          "recovery_run": recovery_run,
                          "evidence": str(RECOVERY / (recovery_run or "-") / "run_manifest.json")},
        "8_知识融合": {"verdict": "PASS",
                    "evidence": "epistemic_knowledge.jsonl 的 member_row_uids/mention_count/chunk_ids"
                                "（同类同陈述合并、重复证据并锚点）"},
    }
    stages["2_路由"]["blocked_by_contract_gate_evidence"] = gate["runs"] or "UNVERIFIED"
    stages["2_路由"]["contract_gate_verdict"] = gate["verdict"]
    stages["2_路由"]["skipped_profiles_now"] = {
        "profiles": skipped.get("profiles"), "chunks_not_run": skipped.get("chunks_not_run")}
    stages["1_定义_Schema"]["contract_gate_was_blocking"] = {
        "runs": [{"run": h["run"], "undeclared_record_types": h["undeclared_record_types"],
                  "documents": h["documents"],
                  "chunks_produced_for_profile": len(chunk_keys(EXTRACTS / h["run"], (PROFILE,)))} for h in gate["runs"]],
        "basis": "run 清单 skipped_profiles.entries（未声明类型）× 该 run 目录下 <doc>/%s/chunk_*.json 实际产物数"
                 % PROFILE,
        "why": "契约门按 run 清单登记的未声明 Record Type 整档跳过该 profile；跳过期间该 profile 无分块产物，"
               "本批只在进程内收窄类型范围，profile 文件未改，见 pilot_epistemic_extraction.py 的 record_type_scope 审计。"}
    return stages


def cost_ledger(extract_run: str, recovery_run: str | None) -> dict:
    """成本只从落盘 run 工件重算，不写死数字；Credits 网关不回报，如实说明。"""
    em = json.loads((EXTRACTS / extract_run / "run_manifest.json").read_text(encoding="utf-8"))
    est = {}
    est_path = EP / f"extract_{extract_run}.json"
    if est_path.exists():
        est = json.loads(est_path.read_text(encoding="utf-8"))
    rows = [{
        "stage": "首轮抽取",
        "run": extract_run,
        "llm_calls": em.get("llm_calls"),
        "prompt_tokens": em.get("prompt_tokens"),
        "completion_tokens": em.get("completion_tokens"),
        "wall_seconds": est.get("wall_seconds"),
    }]
    rm = {}
    rm_path = RECOVERY / (recovery_run or "") / "run_manifest.json"
    if recovery_run and rm_path.exists():
        rm = json.loads(rm_path.read_text(encoding="utf-8"))
        tot = rm.get("totals") or {}
        rs = {}
        rsp = EP / "recover_summary.json"
        if rsp.exists():
            rs = json.loads(rsp.read_text(encoding="utf-8"))
        rows.append({"stage": "补充抽取（恢复）", "run": recovery_run,
                     "llm_calls": tot.get("llm_calls"),
                     "prompt_tokens": tot.get("prompt_tokens"),
                     "completion_tokens": tot.get("completion_tokens"),
                     "wall_seconds": rs.get("wall_seconds") or tot.get("wall_seconds")})
    zero_runs = []
    for path in sorted(EP.glob("extract_llm_run_*.json")):
        if path.name == f"extract_{extract_run}.json":
            continue
        mpath = EXTRACTS / path.name[len("extract_"):-len(".json")] / "run_manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8")) if mpath.exists() else {}
        zero_runs.append({"run": path.name[len("extract_"):-len(".json")],
                          "llm_calls": m.get("llm_calls") or 0,
                          "planned": (m.get("chunk_ledger") or {}).get("planned"),
                          "note": "契约门/零计划闸门挡下，未产生调用"})
    num = lambda k: sum(int(r.get(k) or 0) for r in rows)
    return {"lines": rows, "zero_call_runs": zero_runs,
            "totals": {"llm_calls": num("llm_calls"),
                       "prompt_tokens": num("prompt_tokens"),
                       "completion_tokens": num("completion_tokens"),
                       "wall_seconds": round(sum(float(r.get("wall_seconds") or 0.0) for r in rows), 1),
                       "credits": None},
            "credits_note": "网关响应不回报 Credits 用量，驱动侧无法计量；只报实测 Token 与耗时。"
                            "执行模型固定 Efficient，未自动升级模型。",
            "offline_this_unit": {"llm_calls": 0,
                                  "note": "本整理工具自身 0 次 LLM 调用，纯读盘归并。"}}


def findings(channels: dict, ledger: dict, unmapped_types: list[str],
             cognition_chunks: int = -1, connection: dict | None = None) -> list[dict]:
    """把结构性缺口写成可追溯的发现项，不做静默修复。"""
    out = [{
        "id": "FIND-T05-001",
        "severity": "PI_DECISION",
        "title": "认知型 profile 有路由、无任务规划，Prompt 级定向注入为 0",
        "evidence": {"3_任务规划": channels["3_任务规划"], "4_Prompt注入": channels["4_Prompt注入"]},
        "detail": "三篇的 route_plan 里 mechanism_argument_and_evidence 有匹配路由，但 extraction_tasks 中该 "
                  "profile 任务数为 0；run_manifest 的 knowledge_channels 因此记到 "
                  "task_directives_injected=0 / evidence_snippets_injected=0。",
        "root_cause": "runtime 注册表没有为该 profile 声明知识驱动规划规则，目录任务模板只覆盖四个事实型 profile。",
        "why_not_fixed": "补规划规则=新增专家知识语义（每类该问什么、看哪段证据），按裁定边界不擅自改动；"
                         "本批抽取仍按 profile 契约 + 逐块证据完成，缺口如实登记。",
        "impact": "认知型覆盖依赖通用 prompt 自由抽取，可能漏掉原文有信号但未被要求的表述，"
                  "见 epistemic_source_signal.jsonl 的 NOT_EXTRACTED_BUT_SIGNAL_IN_SOURCE 行。",
    }, {
        "id": "FIND-T05-002",
        "severity": "SCHEMA",
        "title": "Research Contribution / Future Direction 无对应 Record Type",
        "evidence": {"no_dedicated_record_type": list(NO_DEDICATED_TYPE),
                     "channel_1": channels["1_定义_Schema"]},
        "detail": "七类里这两类只能作为已锚定条目的 category_annotations 出现（判据=引文里的术语信号），"
                  "不能作为独立主类别立条目，否则就是让 LLM 凭空生成。",
        "why_not_fixed": "新增 Record Type 属于核心 Schema 语义变更，需 PI 裁定。",
    }]
    if unmapped_types:
        out.append({
            "id": "FIND-T05-003", "severity": "MAPPING",
            "title": "生效载荷里出现未映射到七类的 Record Type",
            "evidence": {"unmapped_types": unmapped_types, "chunk_ledger": ledger},
            "detail": "这些记录不丢弃也不进两张表：按 document × Record Type 单列计入 "
                      "counts.non_epistemic_records，并参与 CTL-7 全量对账；category_basis 标注 "
                      "UNMAPPED_RECORD_TYPE:<名称>，不参与七类严格计数。",
            "why_not_fixed": "映射关系属于专家语义判定，先如实暴露再请裁定。"})
    if cognition_chunks == 0:
        out.append({
            "id": "FIND-T05-004", "severity": "PI_DECISION",
            "title": f"认知型档案 {PROFILE} 在本批零分块产物：七类里的机理/假设/局限/空白无来源记录",
            "evidence": {"cognition_profile_chunks": 0,
                         "contract_gate": channels["1_定义_Schema"].get("contract_gate_was_blocking"),
                         "skipped_profiles_now": channels["2_路由"].get("skipped_profiles_now")},
            "detail": "契约门按 run 清单登记的未声明 Record Type 整档跳过该 profile：该 profile 契约点名 "
                      "Record Type 'Assertion'，而冻结的 Schema v0.4 没有声明它，于是抽取阶段在发起任何 "
                      "LLM 调用之前就跳过，盘上没有该档案的 chunk_*.json。",
            "attribution": "PI §5 四类归因里的第四类（需要改核心 Schema/契约的科学定义），"
                           "不属于前三类接线缺口——前三类已在本批修复：其它通道已产出的 Claim/Observation "
                           "现已进入认知型整理。",
            "why_not_fixed": "两种解法都要改冻结物：在 v0.4 声明 Assertion，或把 Assertion 从该 profile 契约里"
                             "摘掉——两者都属核心 Schema/契约变更，按裁定边界集中报告，不擅自修改。",
            "impact": "Mechanistic Explanation / Scientific Hypothesis / Research Limitation / Research Gap "
                      "四类只能停在原文信号层（见 epistemic_source_signal.jsonl），不能声称已抽取。"})
    if connection and connection.get("attributed_to_missing_reference_layer"):
        out.append({
            "id": "FIND-T05-005", "severity": "WIRING",
            "title": "认知型条目与关系层未贯通：连线表 0 行",
            "evidence": connection,
            "detail": "两张表里的记录既没有一个 record 级显式引用字段"
                      "（evidence_refs / target_refs / limitations 等），也不是任何分块关系边的 subject，"
                      "所以「机理↔证据」「主张↔实验」的连线只能停在 0 行——不是整理工具没读，是载荷里就没有可连的引用。",
            "attribution": "PI §5 四类归因里的第二类＋第三类：连线字段在冻结 Schema 里是有合法声明的"
                           "（见 evidence.reference_fields_declared_in_schema，Claim 声明 target_refs/"
                           "evidence_refs/limitations；未声明的类型也在该字段里点名标出），"
                           "但本批没有任何一条记录填写它们，关系边也不以这些记录为主语。",
            "why_not_fixed": "按字符串相似或数值同现补连线＝伪造科学关联，PI §3 明令禁止；"
                             "真正的解法是定向补抽（在 Prompt 里要求输出引用字段，同 Validator、不改 Schema），"
                             "属真实 LLM 批次，不在本轮离线整理范围内。",
            "impact": "epistemic_evidence.jsonl 为空：单篇审计 HTML 里认知型条目只能显示逐字证据锚点，"
                      "不能显示『该主张由哪条观测支持』的连线。"})
    return out


def source_signals(texts: dict, items: list[dict]) -> list[dict]:
    """覆盖检查：七类各自在原文里的信号量 + 是否真的抽到，两者严格分开。"""
    per_cat_uid = collections.defaultdict(list)
    for row in items:
        per_cat_uid[row["document_id"]].append(row)
    out = []
    for doc, doc_texts in sorted(texts.items()):
        if doc not in DOCS:
            continue
        rows = per_cat_uid.get(doc, [])
        hit_elements = collections.defaultdict(set)
        for row in rows:
            for e in row["evidence"]:
                if e.get("element_id"):
                    hit_elements[row["category"]].add(e["element_id"])
        for cat in CATEGORIES:
            markers = CATEGORY_MARKERS[cat]
            counts = collections.Counter()
            elements = set()
            for eid, raw in doc_texts.items():
                h = sum(cap.word_hits(t, raw) for t in markers)
                if h:
                    counts["hits"] += h
                    counts["elements"] += 1
                    elements.add(eid)
            extracted = [r for r in rows if r["category"] == cat]
            if extracted:
                status, note = "EXTRACTED", f"抽取条目 {len(extracted)} 条，覆盖原文信号元素 {len(hit_elements[cat])} 个"
            elif cat in NO_DEDICATED_TYPE:
                status = "NOT_EXTRACTED_NO_RECORD_TYPE"
                note = ("Record Type 里没有对应类型；原文有信号但没有抽取通道。"
                        f"信号元素 {counts['elements']} 个/命中 {counts['hits']} 次，需 PI 裁定是否新增类型。")
            elif counts["elements"]:
                status = "NOT_EXTRACTED_BUT_SIGNAL_IN_SOURCE"
                note = ("这是系统抽取缺口，不是文章的研究局限。原文有 "
                        f"{counts['elements']} 处信号、{counts['hits']} 次命中而未抽到条目。")
            else:
                status = "NOT_FOUND_IN_SOURCE"
                note = "全 IR（含图注/表注/表格单元）扫描后无该类表述；如实报告，不强行填充。"
            out.append({"document_id": doc, "category": cat, "status": status,
                        "signal_marker_hits": counts["hits"], "signal_element_count": counts["elements"],
                        "signal_elements_sample": sorted(elements)[:12],
                        "extracted_item_count": len(extracted),
                        "extracted_element_count": len(hit_elements[cat]),
                        "scan_scope": "全部 IR 元素（段落/图注/表注/表格单元）", "note": note})
    return out


# ---------------------------------------------------------------- 对照控制


def origin_class_of(origin: str, prov_class: str, ground_status: str) -> tuple[str, str]:
    """作者陈述 / 外部引用 / 系统推断 / 无锚点未核验 四类分开：判定只走这一条函数。"""
    origin = str(origin or "UNKNOWN_ORIGIN")
    if origin == "SYSTEM_INFERRED":
        return "SYSTEM_INFERRED", "ORIGIN_FIELD_SYSTEM_INFERRED"
    if ground_status == "NO_ANCHOR":
        return "UNVERIFIED_NO_ANCHOR", "记录没有任何可回盘的原文锚点"
    if origin == "EXTERNAL_REFERENCE" or prov_class == "EXTERNAL_CITATION":
        return "EXTERNAL_REFERENCE", "ORIGIN_FIELD_EXTERNAL_REFERENCE" if origin == "EXTERNAL_REFERENCE" \
            else "CITATION_MARKER_IN_GROUNDED_QUOTE"
    return "AUTHOR_STATED", "AUTHOR_STATED_WITH_GROUNDED_QUOTE"


def quote_readback(rows: list[dict], texts: dict) -> list[dict]:
    """回盘尺子：每条引文必须是该 element_id 原文的子串，否则列出。"""
    bad = []
    for row in rows:
        for e in row.get("evidence") or []:
            q = e.get("quote") or ""
            raw = (texts.get(row["document_id"]) or {}).get(str(e.get("element_id"))) or ""
            if q and q not in raw:
                bad.append({"row_uid": row["member_row_uids"][0], "element_id": e.get("element_id"),
                            "quote_head": q[:60]})
    return bad


COUNT_EVIDENCE_KEYS = ("task_directives_injected", "evidence_snippets_injected",
                       "llm_calls", "signal_rows")
PER_DOC_COUNT_KEYS = ("planned_tasks_per_document", "matched_routes_per_document")


def zero_green_stages(channels: dict) -> list[str]:
    """假绿尺子：判定写 PASS 的段，自己的计数证据不许是 0。"""
    bad = []
    for name, st in channels.items():
        if not str(st.get("verdict")).startswith("PASS"):
            continue
        for key in COUNT_EVIDENCE_KEYS:
            if st.get(key) == 0:
                bad.append(f"{name}.{key}=0 却判 PASS")
        for key in PER_DOC_COUNT_KEYS:
            vals = st.get(key)
            if isinstance(vals, dict) and vals and not any(
                    isinstance(v, int) and v > 0 for v in vals.values()):
                bad.append(f"{name}.{key} 全为 0 却判 PASS")
    return bad


def controls(items: list[dict], support: list[dict], others: list[dict], signals: list[dict],
             record_count: int, texts: dict, registry_ids: set, unmapped_types: list[str],
             channels: dict, chunks: list[dict]) -> dict:
    """判据全部从落盘数据算出；关键尺子另做变异对照，证明它抓得住注入的缺陷。"""
    checks = []

    def add(cid, desc, got, want, kind):
        checks.append({"id": cid, "kind": kind, "desc": desc, "observed": got, "expected": want,
                       "pass": got == want})

    rows = items + support

    def accounted(table_rows, off_table_rows):
        # 三段全量对账：进知识表 + 进支持表 + 单列的非认知型记录，必须等于生效载荷记录数。
        # 少任何一段都不许等——"不进表"不能成为丢记录的后门。
        return (sum(len(r["member_row_uids"]) for r in table_rows)
                + sum(len(r["member_row_uids"]) for r in off_table_rows))

    # 1) 分类函数的注入对照：系统推断、无锚点、外部引用各归各位，合法样本不误伤。
    add("CTL-1", "origin=SYSTEM_INFERRED 的认知记录不得混入作者知识",
        origin_class_of("SYSTEM_INFERRED", "OWN_RESULT", "GROUNDED")[0], "SYSTEM_INFERRED", "positive")
    add("CTL-2", "无锚点的作者记录只能标未核验，不得当作已证实的作者陈述",
        origin_class_of("AUTHOR_STATED", "UNDETERMINED:NO_GROUNDED_QUOTE", "NO_ANCHOR")[0],
        "UNVERIFIED_NO_ANCHOR", "positive")
    add("CTL-3", "有逐字证据的作者陈述必须保留为 AUTHOR_STATED（合法样本不误伤）",
        origin_class_of("AUTHOR_STATED", "OWN_RESULT", "GROUNDED")[0], "AUTHOR_STATED", "negative")
    add("CTL-4", "外部引用记录必须单独归类",
        origin_class_of("EXTERNAL_REFERENCE", "AUTHOR_INTERPRETATION", "GROUNDED")[0],
        "EXTERNAL_REFERENCE", "negative")

    # 2) 引文回盘尺子 + 变异对照（非认知型单列一样要回盘，改读全通道后不留 unchecked 层）
    all_rows = rows + others
    readback_fail = quote_readback(all_rows, texts)
    add("CTL-5", "每条引文都必须是 IR 原文子串（回盘可核）", readback_fail, [], "positive")
    mutant = json.loads(json.dumps([all_rows[0]], ensure_ascii=False)) if all_rows else []
    if mutant and (mutant[0].get("evidence") or []):
        mutant[0]["evidence"][0]["quote"] = (mutant[0]["evidence"][0]["quote"][:20] or "X") + "\u0000伪造尾巴"
        add("CTL-6", "尺子必须抓到注入的伪引文（变异对照，证明尺子是活的）",
            len(quote_readback(mutant, texts)), 1, "positive")
    else:
        add("CTL-6", "尺子变异对照：无条目可注入", "NO_ROWS", 1, "positive")

    # 3) 合并不得丢记录也不得重复计数
    add("CTL-7", "知识表+支持表+非认知型单列的成员记录总数必须等于生效载荷里的记录总数（不丢信息）",
        accounted(rows, others), record_count, "positive")
    leaked = sorted({r["category"] for r in others} - {"NON_EPISTEMIC_RECORD"})
    leaked_in_table = sorted({t for r in rows for t in r["member_record_types"]
                              if t not in TYPE_TO_CATEGORY and t not in SUPPORT_TYPES})
    add("CTL-7b", "非认知型记录只能单列计数，不得带七类标签、也不得混进两张表",
        [leaked, leaked_in_table], [[], []], "positive")
    base = rows or others
    phantom = json.loads(json.dumps([base[0]], ensure_ascii=False))
    phantom[0]["member_row_uids"] = phantom[0]["member_row_uids"] + ["X|y|001|FAKE"]
    if rows:
        mut_tables, mut_off = rows[:-1] + phantom, others
    else:
        mut_tables, mut_off = rows, others[:-1] + phantom
    add("CTL-8", "对账尺子必须抓到凭空多出的成员记录（变异对照：注入后总数应与记录数不符）",
        accounted(mut_tables, mut_off) != record_count, True, "positive")
    dropped = json.loads(json.dumps(base, ensure_ascii=False))
    idx = next((i for i, r in enumerate(dropped) if len(r["member_row_uids"]) > 1), None)
    if idx is None:
        del dropped[0]          # 无重复成员可减：整行消失同样是少一条记录
    else:
        dropped[idx]["member_row_uids"] = dropped[idx]["member_row_uids"][:-1]
    if rows:
        drop_tables, drop_off = dropped, others
    else:
        drop_tables, drop_off = rows, dropped
    add("CTL-8b", "对账尺子必须抓到被悄悄丢掉的记录（变异对照：少一条即不等）",
        accounted(drop_tables, drop_off) != record_count, True, "positive")

    # 4) 严格终态分离
    bad_strict = [r["member_row_uids"][0] for r in all_rows
                  if r["strict_valid"] != all(s == "VALID" for s in r["chunk_statuses"])]
    add("CTL-9", "只有全部来源块都严格 VALID 的条目可标 strict_valid", bad_strict, [], "positive")
    mismatch = [r["member_row_uids"][0] for r in all_rows
                if r["mention_count"] != len(r["member_row_uids"])]
    add("CTL-9b", "重复提及次数必须等于被合并的记录条数（不得重复计数或漏计）", mismatch, [], "positive")

    # 5) 抽取缺口 ≠ 研究局限
    gap_rows = [r for r in signals if r["status"] == "NOT_EXTRACTED_BUT_SIGNAL_IN_SOURCE"]
    mislabeled = [r for r in gap_rows if "系统抽取缺口" not in (r.get("note") or "")]
    add("CTL-10", "『原文有信号但未抽到』必须标注为系统抽取缺口，不得写成文章局限",
        mislabeled, [], "positive")
    inflated = [r for r in gap_rows if r["extracted_item_count"] != 0]
    add("CTL-11", "缺口行的条目数必须为 0（否则状态自相矛盾）", inflated, [], "positive")
    lim_from_scan = [r["member_row_uids"][0] for r in items
                     if r["category"] == "Research Limitation"
                     and r["ground_status"] == "NO_ANCHOR"]
    add("CTL-12", "Research Limitation 条目不得包含无原文锚点的记录", lim_from_scan, [], "positive")

    # 6) 无 Record Type 的两类不得凭空立条目
    add("CTL-13", "Research Contribution / Future Direction 不得作为主类别出现条目",
        sorted({r["category"] for r in all_rows if r["category"] in NO_DEDICATED_TYPE}), [], "positive")
    add("CTL-14", "七类之外的条目必须落在支撑层，不得混入七类",
        sorted({r["category"] for r in items} - set(CATEGORIES)), [], "positive")

    # 7) 覆盖检查表必须七类 × 每篇都在
    add("CTL-15", "覆盖检查表必须覆盖 7 类 × 实际有 IR 文本的文献数（期望值由 IR 侧算出）",
        len(signals), 7 * len({d for d in DOCS if texts.get(d)}), "negative")

    # 8) 来源分类必须覆盖全部条目
    buckets = collections.Counter(r["origin_class"] for r in all_rows)
    add("CTL-16", "来源四分的条目数之和必须等于条目总数（无漏桶、无重复计入）",
        sum(buckets.values()), len(all_rows), "negative")

    # 9) 专家知识定义绑定必须能在注册表里查到
    unresolved = [d["term_id"] for r in all_rows for d in r["expert_definitions"]
                  if d.get("term_id") and d["term_id"] not in registry_ids]
    add("CTL-17", "绑定的专家知识 term_id 必须在注册表里存在", sorted(set(unresolved)), [], "positive")
    add("CTL-18", "至少一条认知型知识完成专家定义绑定（否则绑定通道是空转）",
        any(r["expert_definitions"] for r in rows), True, "negative")

    # 10) 未映射 Record Type 必须可见且不丢记录（按成员类型算，合并不得把类型吃掉）
    unmapped = sorted({t for r in all_rows for t in r["member_record_types"]
                       if t not in TYPE_TO_CATEGORY and t not in SUPPORT_TYPES})
    add("CTL-19", "未映射 Record Type 的成员类型集合必须等于原始载荷里实际出现的未映射类型",
        unmapped, [t for t in unmapped_types if t not in TYPE_TO_CATEGORY
                   and t not in SUPPORT_TYPES], "positive")
    skew = [r["member_row_uids"][0] for r in all_rows
            if len(r["member_record_types"]) != len(r["member_row_uids"])]
    add("CTL-19b", "合并行的成员类型必须与成员记录一一对应（类型清单不得被合并缩短）", skew, [], "positive")
    hidden = json.loads(json.dumps(base, ensure_ascii=False))
    if any(len(r["member_record_types"]) > 1 for r in hidden):
        for r in hidden:                      # 复现修复前的行为：合并行只留代表类型
            r["member_record_types"] = r["member_record_types"][:1]
        mut = sorted({t for r in hidden for t in r["member_record_types"]
                      if t not in TYPE_TO_CATEGORY and t not in SUPPORT_TYPES})
        got, want = (mut != unmapped), True
    else:
        got, want = "NO_MULTI_MEMBER_ROW", "NO_MULTI_MEMBER_ROW"
    add("CTL-19c", "尺子必须抓到被合并行藏起来的成员类型（变异对照：只留代表类型即报红）",
        got, want, "positive")

    # 11) 六阶段判定自身不许假绿
    add("CTL-20", "通道判定为 PASS 的段，其计数证据不得为 0（假绿防护）", zero_green_stages(channels),
        [], "positive")
    plan_stage = channels.get("3_任务规划") or {}
    planned_vals = [v for v in (plan_stage.get("planned_tasks_per_document") or {}).values()
                    if isinstance(v, int)]
    add("CTL-21", "各篇认知型任务规划数全为 0 时，第 3 段判定必须写成 FAIL 而非 PASS",
        bool(planned_vals) and max(planned_vals) == 0
        and str(plan_stage.get("verdict")).startswith("PASS"), False, "positive")
    fake = json.loads(json.dumps(channels, ensure_ascii=False))
    fake["_MUTANT_PASS"] = {"verdict": "PASS", "task_directives_injected": 0}
    add("CTL-22", "假绿尺子必须抓到注入的『PASS 但注入数为 0』段（变异对照）",
        len(zero_green_stages(fake)), 1, "positive")

    # 12) 章节归属依赖的编号排序必须是数值序
    add("CTL-23", "IR 元素编号必须按数值排序（p10 排在 p2 之后），否则章节归属错位",
        sorted(["DOC009_p2_e0001", "DOC009_p10_e0001", "DOC009_p1_e0001"], key=element_order),
        ["DOC009_p1_e0001", "DOC009_p2_e0001", "DOC009_p10_e0001"], "positive")

    # 13) 载荷层读取必须与工件自报计数一致
    add("CTL-24", "生效载荷的列表长度必须等于 run 工件顶层自报计数（证明读的是数据层而非计数层）",
        [{"document_id": r["document_id"], "chunk_id": r["chunk_id"], "mismatch": r["tally_mismatch"]}
         for r in chunks if r["tally_mismatch"]], [], "positive")
    add("CTL-24b", "每条生效记录都必须是带 record_id/record_type 的对象",
        sorted({f"{r['document_id']}/{r['chunk_id']}" for r in chunks for rec in r["records"]
                if not isinstance(rec, dict) or not rec.get("record_id") or not rec.get("record_type")}),
        [], "positive")
    return {"checks": checks, "all_pass": all(c["pass"] for c in checks),
            "positive_controls": sum(1 for c in checks if c["kind"] == "positive"),
            "negative_controls": sum(1 for c in checks if c["kind"] == "negative"),
            "unmapped_record_type_bases": unmapped,
            "failed": [c["id"] for c in checks if not c["pass"]]}


# ---------------------------------------------------------------- 主流程


def _created(path: pathlib.Path) -> str:
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("created_at") or "")
    except (OSError, json.JSONDecodeError):
        return ""


def resolve_extract_run(cli: str | None, pointer: pathlib.Path,
                        profiles: tuple[str, ...] | None = None) -> tuple[str | None, dict]:
    """首轮抽取 run：命令行 > 指针文件 > 抽取根下真正有分块产物的最新 run。"""
    basis = {"cli": cli, "pointer_file": str(pointer), "extract_root": str(EXTRACTS),
             "channel_scope": list(profiles) if profiles else "all", "candidates": []}
    if cli:
        basis["rule"] = "命令行 --extract-run"
        return cli, basis
    if pointer.exists():
        run = json.loads(pointer.read_text(encoding="utf-8")).get("run_id")
        if run and (EXTRACTS / run).exists():
            basis["rule"] = "latest_extract_run.json 指针"
            return run, basis
        basis["stale_pointer"] = {"pointer": str(pointer), "run_id": run, "exists": bool(run) and (EXTRACTS / run).exists()}
    cands = [d for d in sorted(EXTRACTS.glob("llm_run_*")) if chunk_keys(d, profiles)]
    basis["candidates"] = [{"run": d.name, "profile_chunks": len(chunk_keys(d, profiles)),
                            "created_at": _created(d / "run_manifest.json")} for d in cands]
    if not cands:
        return None, {**basis, "rule": "抽取根下没有任何带所选通道分块产物的 run"}
    newest = max(cands, key=lambda d: _created(d / "run_manifest.json") or d.name)
    return newest.name, {**basis, "rule": "自动发现：带所选通道分块产物的最新 run（多个候选时按 created_at）"}


def resolve_recovery_run(cli: str | None, extract_run: str | None, pointer: pathlib.Path,
                         profiles: tuple[str, ...] | None = None) -> tuple[str | None, dict]:
    """恢复轮 run：命令行 > recover_summary.json > RECOVERY 根下 recovers_run 指向本轮抽取 run 的 run。"""
    basis = {"cli": cli, "pointer_file": str(pointer), "recovery_root": str(RECOVERY),
             "channel_scope": list(profiles) if profiles else "all", "candidates": []}
    if cli:
        basis["rule"] = "命令行 --recovery-run"
        return cli, basis
    if pointer.exists():
        run = json.loads(pointer.read_text(encoding="utf-8")).get("recovery_run_id")
        if run and (RECOVERY / run).exists():
            basis["rule"] = "recover_summary.json 指针"
            return run, basis
    cands = []
    for d in sorted(RECOVERY.glob("recovery_run_*")):
        m = d / "run_manifest.json"
        if not m.exists():
            continue
        body = json.loads(m.read_text(encoding="utf-8"))
        raw = str(body.get("recovers_run") or "").replace("\\", "/").rstrip("/")
        cands.append({"run": d.name, "recovers_run": raw.split("/")[-1],
                      "profile_chunks": len(chunk_keys(d, profiles))})
    basis["candidates"] = cands
    hits = [c["run"] for c in cands if c["recovers_run"] == extract_run and c["profile_chunks"]]
    if not hits:
        return None, {**basis, "rule": "没有 recovers_run 指向本轮抽取 run 且带所选通道产物的恢复 run"}
    return sorted(hits)[-1], {**basis, "rule": "自动发现：按 recovers_run 匹配本轮抽取 run（取末段目录名比较）"}


def resolve_documents(extract_run: str, recovery_run: str | None, texts: dict,
                      profiles: tuple[str, ...] | None = None) -> tuple[str, ...]:
    """文献范围＝本轮抽取分块产物里真实出现的文献 ∩ 有 IR 原文的文献（不写死编号清单）。"""
    keys = list(chunk_keys(EXTRACTS / extract_run, profiles)) if extract_run else []
    if recovery_run:
        keys += list(chunk_keys(RECOVERY / recovery_run, profiles))
    docs = sorted({k[0] for k in keys} & set(texts))
    if not docs:
        raise SystemExit(f"FAIL_NO_DOCUMENTS: 抽取 run {extract_run} 在通道 "
                         f"{list(profiles) if profiles else 'all'} 下的分块产物文献 "
                         f"{sorted({k[0] for k in keys})} 与 IR 原文文献 {sorted(texts)} 无交集。")
    return tuple(docs)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--extract-run", help="抽取 run 目录名，默认读 latest_extract_run.json，再退到自动发现")
    ap.add_argument("--recovery-run", help="恢复 run 目录名，默认读 recover_summary.json，再退到自动发现")
    ap.add_argument("--no-recovery", action="store_true", help="只用首轮抽取产物")
    ap.add_argument("--channel", choices=("all", "cognition"), default="all",
                    help="读取哪些抽取通道：all＝本批真实产出过分块的全部通道（默认）；"
                         f"cognition＝只读 {PROFILE}，即交付批 S02.6 的口径，用于复现历史台账")
    args = ap.parse_args()
    profiles = (PROFILE,) if args.channel == "cognition" else None

    started = datetime.now(timezone.utc)
    inputs_before: dict[str, str] = {}

    cfg = plw.config()
    schema, runtime, terms, by_ref, crosswalk = plw.load_prompt_material(cfg)
    texts = rsc.ir_raw_texts()

    extract_run, run_basis = resolve_extract_run(args.extract_run, EP / "latest_extract_run.json", profiles)
    if not extract_run:
        raise SystemExit(f"FAIL_NO_EXTRACT_RUN: {json.dumps(run_basis, ensure_ascii=False)}")
    recovery_run = None
    if not args.no_recovery:
        recovery_run, rec_basis = resolve_recovery_run(args.recovery_run, extract_run,
                                                       EP / "recover_summary.json", profiles)
    else:
        rec_basis = {"rule": "--no-recovery"}
    global DOCS
    DOCS = resolve_documents(extract_run, recovery_run, texts, profiles)
    run_basis["documents"] = {"values": list(DOCS),
                              "rule": "抽取/恢复分块产物出现的文献 ∩ 有 IR 原文的文献",
                              "channel_scope": args.channel, "ir_root": str(IR_DIR)}

    by_norm = collections.defaultdict(list)
    by_id = {}
    for t in terms:
        row = {"term_id": t.get("term_id"), "registry_id": t.get("registry_id"),
               "label": " | ".join([str(x) for x in (t.get("label_candidates") or [])[:3]]),
               "source_file": t.get("source_file"), "source_line": t.get("source_line")}
        by_id[("__by_id__", str(t.get("term_id")))] = row
        for cand in (t.get("label_candidates") or []):
            k = fusion.surf_key(cand)
            if len(k) >= 4:
                by_norm[k].append(row)
    by_norm = dict(by_norm)
    by_norm.update(by_id)

    ents_by_doc = collections.defaultdict(list)
    for row in read_jsonl(fusion.OUT / "unified_entities.jsonl"):
        ents_by_doc[row["document_id"]].append(row)
    facts_by_doc = collections.defaultdict(list)
    for row in read_jsonl(fusion.OUT / "science_facts.jsonl"):
        facts_by_doc[row["document_id"]].append(row)
    section_maps, section_heads = {}, {}
    for doc in DOCS:
        mapping, heads = section_index(doc)
        section_maps[doc] = mapping
        section_heads[doc] = heads

    for p in [fusion.OUT / "unified_entities.jsonl", fusion.OUT / "science_facts.jsonl",
              EXIT_RECORDS,
              EXTRACTS / extract_run / "run_manifest.json",
              EP / "recover_summary.json",
              *[ROUTE_PLANS / f"{d}_route_plan.json" for d in DOCS]] + (
            [RECOVERY / recovery_run / "run_manifest.json"]
            if recovery_run else []):
        if pathlib.Path(p).exists():
            inputs_before[str(p)] = sha(pathlib.Path(p))

    chunks, ledger = load_chunks(extract_run, recovery_run, profiles)
    if not chunks:
        raise SystemExit("FAIL_NO_CHUNKS: 抽取产物为空，不产出空知识表")
    items, support, others, counters = build_items(chunks, texts, section_maps, ents_by_doc,
                                                   facts_by_doc, by_norm)
    items = annotate_and_merge(items)
    support = annotate_and_merge(support)
    others = annotate_and_merge(others)
    evidence_links = connect_evidence(items, support)
    raw_rts = schema.get("record_types") or {}
    declared_fields = {}
    for rt in sorted({str(r["_rec"].get("record_type")) for r in items + support}):
        node = raw_rts.get(rt)
        if node is None:
            declared_fields[rt] = "NOT_DECLARED_IN_SCHEMA"
            continue
        f = (node or {}).get("fields") or []
        names = list(f.keys()) if isinstance(f, dict) else [str(x) for x in f]
        declared_fields[rt] = sorted(set(names) & set(REFERENCE_FIELDS))
    connection = connection_diagnosis(items, support, evidence_links, declared_fields)
    signals = source_signals({d: texts[d] for d in DOCS if d in texts}, items)

    record_count = sum(len(c["records"]) for c in chunks)
    unmapped_types = sorted({str(rec.get("record_type")) for c in chunks for rec in c["records"]
                             if str(rec.get("record_type")) not in TYPE_TO_CATEGORY
                             and str(rec.get("record_type")) not in SUPPORT_TYPES})
    registry_ids = {str(t.get("term_id")) for t in terms}

    seq = collections.Counter()
    for row in sorted(items + support, key=lambda r: (r["document_id"], r["category"],
                                                      r["member_row_uids"][0])):
        seq[row["document_id"]] += 1
        row["knowledge_id"] = f"EP-{row['document_id']}-{seq[row['document_id']]:0>3}"
    for row in items + support + others:
        for k in ("_st_key", "_rec", "_chunk", "_layer"):
            row.pop(k, None)

    channels = channel_audit(extract_run, recovery_run, ledger, signals)
    cost = cost_ledger(extract_run, recovery_run)
    ctl = controls(items, support, others, signals, record_count, texts, registry_ids, unmapped_types,
                   channels, chunks)
    finds = findings(channels, ledger, unmapped_types,
                     sum(1 for c in chunks if c["profile_id"] == PROFILE), connection)

    OUT.mkdir(parents=True, exist_ok=True)
    files = {
        "epistemic_knowledge": write_jsonl(OUT / "epistemic_knowledge.jsonl", items),
        "epistemic_support_records": write_jsonl(OUT / "epistemic_support_records.jsonl", support),
        "epistemic_evidence": write_jsonl(OUT / "epistemic_evidence.jsonl", evidence_links),
        "epistemic_source_signal": write_jsonl(OUT / "epistemic_source_signal.jsonl", signals),
    }

    # 报告数字一律从落盘文件重算，不吃内存里的变量。
    disk_items = read_jsonl(OUT / "epistemic_knowledge.jsonl")
    disk_support = read_jsonl(OUT / "epistemic_support_records.jsonl")
    disk_signals = read_jsonl(OUT / "epistemic_source_signal.jsonl")
    per_cat = collections.Counter()
    per_origin = collections.Counter()
    per_ground = collections.Counter()
    for row in disk_items:
        if row["strict_valid"]:
            per_cat[row["category"]] += 1
        per_origin[row["origin_class"]] += 1
        per_ground[row["ground_status"]] += 1
    ann_cat = collections.Counter()
    for row in disk_items:
        for a in row["category_annotations"]:
            ann_cat[a["category"]] += 1

    off_records = sum(len(r["member_row_uids"]) for r in others)
    on_table_records = sum(len(r["member_row_uids"]) for r in disk_items + disk_support)
    profiles_read = collections.Counter(c["profile_id"] for c in chunks)
    manifest = {
        "unit": "P5-S02.6 T05 认知型知识整理",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "wall_seconds": round((datetime.now(timezone.utc) - started).total_seconds(), 2),
        "llm_calls": 0,
        "inputs": {"extract_run": extract_run, "recovery_run": recovery_run,
                   "run_selection": {"extract": run_basis, "recovery": rec_basis},
                   "channel_scope": {
                       "requested": args.channel,
                       "profiles": list(profiles) if profiles else "all_present_on_disk",
                       "chunks_read_per_profile": dict(profiles_read),
                       "cognition_profile_chunks": profiles_read.get(PROFILE, 0),
                       "rule": "all＝读本批真实产出过分块的所有通道；cognition＝只读 mechanism 档案（交付批口径）",
                       "why": "本批 mechanism 档案在契约门前整档跳过、盘上零产物，而其它通道已产出 "
                              "Claim/Observation——写死单通道会让已有定义的认知型记录整条丢失。"},
                   "documents": list(DOCS),
                   "chunks": [{"key": list(c["key"]), "status": c["status"],
                               "first_pass_status": c["first_pass_status"],
                               "recovery_status": c["recovery_status"],
                               "shape": c["shape"], "declared_tally": c["declared_tally"],
                               "records": len(c["records"]), "relations": len(c["relations"]),
                               "validation_errors": c["validation_errors"][:6]} for c in chunks],
                   "chunk_ledger": ledger},
        "counts": {
            "records_in_effective_payloads": sum(len(c["records"]) for c in chunks),
            "pre_merge_tallies": dict(counters),
            "knowledge_items_after_merge": len(disk_items),
            "support_records_after_merge": len(disk_support),
            "merged_away": sum(len(r["member_row_uids"]) - 1 for r in disk_items + disk_support),
            "strict_valid_items": sum(1 for r in disk_items if r["strict_valid"]),
            "non_strict_items": sum(1 for r in disk_items if not r["strict_valid"]),
            "by_category_strict": dict(per_cat),
            "by_category_all": dict(collections.Counter(r["category"] for r in disk_items)),
            "by_origin_class": dict(per_origin),
            "by_ground_status": dict(per_ground),
            "category_annotations_no_record_type": dict(ann_cat),
            "non_epistemic_records": {
                "rows_after_merge": len(others),
                "member_records": off_records,
                "by_document": dict(collections.Counter(r["document_id"] for r in others)),
                "by_record_type": dict(collections.Counter(
                    t for r in others for t in r["member_record_types"])),
                "why_off_table": "Record Type 既不在七类映射也不在 SUPPORT_KIND：不丢信息、按类型单列计数，"
                                 "但不进认知型两张表（交付批支持层只有 Evidence/Observation/NegativeResult）。",
            },
            "accounting": {"records_in_effective_payloads": sum(len(c["records"]) for c in chunks),
                           "on_table_member_records": on_table_records,
                           "off_table_member_records": off_records,
                           "identity_holds": on_table_records + off_records
                                             == sum(len(c["records"]) for c in chunks)},
            "evidence_links": len(read_jsonl(OUT / "epistemic_evidence.jsonl")),
            "connection_diagnosis": connection,
            "signal_rows": len(disk_signals),
        },
        "category_coverage": disk_signals,
        "channel_audit": channels,
        "cost": cost,
        "findings": finds,
        "record_type_semantics": {
            "type_to_category": TYPE_TO_CATEGORY,
            "support_types": SUPPORT_KIND,
            "no_dedicated_record_type": list(NO_DEDICATED_TYPE),
        },
        "self_checks": ctl,
        "outputs": files,
        "inputs_sha256_before": inputs_before,
        "inputs_sha256_after": {p: sha(pathlib.Path(p)) for p in inputs_before},
    }
    manifest["inputs_unmodified"] = (manifest["inputs_sha256_before"]
                                     == manifest["inputs_sha256_after"])
    manifest["result"] = ("PASS" if ctl["all_pass"] and manifest["inputs_unmodified"]
                          and manifest["counts"]["knowledge_items_after_merge"] > 0 else "FAIL")
    (OUT / "epistemic_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                                 encoding="utf-8")
    print(json.dumps({"result": manifest["result"], "chunk_ledger": ledger,
                      "counts": manifest["counts"],
                      "channel_verdicts": {k: v.get("verdict") for k, v in channels.items()},
                      "cost_totals": cost["totals"], "findings": [f["id"] for f in finds],
                      "controls_failed": ctl["failed"],
                      "inputs_unmodified": manifest["inputs_unmodified"],
                      "outputs": {k: v["path"] for k, v in files.items()}},
                     ensure_ascii=False, indent=1))
    return 0 if manifest["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
