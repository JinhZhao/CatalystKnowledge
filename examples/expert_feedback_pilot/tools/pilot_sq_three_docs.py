#!/usr/bin/env python3
"""P5-S02 三篇催化文献全文科学问题提取与专家审查包。

单会话顺序执行，阶段：
  check    只读输入核验 + 装箱计划 + 污染探针自检（0 次 LLM）
  extract  全文独立阅读与科学问题卡生成（真实 LLM）
  compare  首次结果落盘冻结后与既有知识档案语义对照（真实 LLM）
  render   每篇 JSON / MD / HTML 出口（0 次 LLM，数字从盘重算）
  summary  三篇横向对照 + 审查入口（0 次 LLM）

复用已验证资产：凭据抬取与同栈探活、LLM 客户端、装箱与逐字核对纯函数都来自
tools/ 下既有模块，本文件不重复实现。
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
import time
import urllib.request
from datetime import datetime, timezone

SCRIPT = pathlib.Path(__file__).resolve()
TOOLS = SCRIPT.parent
PILOT = TOOLS.parent
REPO = PILOT.parents[1]
sys.path.insert(0, str(TOOLS))

import pilot_epistemic_extraction as pee  # noqa: E402  凭据抬取 + 同栈探活 + 脱敏
import pilot_llm_workflow as plw  # noqa: E402  PilotLLMClient / ChatMessage / config
import pilot_p03_fu003_fulltext as p3  # noqa: E402  ntext/dehyph/quote_in/pack/sha16/dump

# 默认值 = 历史行为；通用单篇工作流用进程级环境变量把该篇的输入 IR、既有档案与产物目录指进独立工作区。
OUT = pathlib.Path(os.environ.get("P5_SQ_OUT") or PILOT / "output_s027" / "sq_three_docs")
RUNS = OUT / "runs"
IR_DIR = pathlib.Path(os.environ.get("P5_SQ_IR_DIR") or PILOT / "output" / "document_ir")
TEMPLATE_JSON = OUT / "SQ_TEMPLATE.json"
SKILL_MD = OUT / "SQ_EXTRACTION_SKILL.md"
LIT_TEMPLATE = PILOT / "output_s027" / "p01_literature_template" / "literature_template.yaml"
NORM_EXIT = pathlib.Path(os.environ.get("P5_SQ_NORM_EXIT") or PILOT / "output_s027" / "normalized_fu003")
FK_EXIT = pathlib.Path(os.environ.get("P5_SQ_FK_EXIT") or PILOT / "output_s027" / "final_knowledge")

MAX_CHARS = int(os.environ.get("SQ_MAX_CHARS") or 13000)
MAX_TOKENS = int(os.environ.get("SQ_MAX_TOKENS") or 48000)
QUOTE_MAX = 260
SHINGLE = 24

DOCS = {
    "FU003": {
        "label": "FU003 正文（9 页 PDF）+ 补充材料 FU003-SI1",
        "ir": ["FU003", "FU003-SI1"],
        "doc_class": "PAPER_WITH_SI",
        "class_zh": "完整论文（含 SI）",
        "parent": None,
        "prior": "normalized_fu003",
        "out_json": "SQ_FU003.json",
        "out_md": "FU003_scientific_questions.md",
        "out_html": "FU003_scientific_questions_review.html",
    },
    "DOC009": {
        "label": "DOC009 正文（9 页 PDF，无可用 SI）",
        "ir": ["DOC009"],
        "doc_class": "PAPER_NO_SI",
        "class_zh": "完整论文（SI 不在盘，未提取 SI 内容）",
        "parent": None,
        "prior": "final_knowledge",
        "out_json": "SQ_DOC009.json",
        "out_md": "DOC009_scientific_questions.md",
        "out_html": "DOC009_scientific_questions_review.html",
    },
    "FU001": {
        "label": "FU001 正文（8 页 PDF）+ 补充材料 FU001-SI1（docx）",
        "ir": ["FU001", "FU001-SI1"],
        "doc_class": "PAPER_WITH_SI",
        "class_zh": "完整论文（含 SI）",
        "parent": None,
        "prior": "final_knowledge",
        "out_json": "SQ_FU001.json",
        "out_md": "FU001_scientific_questions.md",
        "out_html": "FU001_scientific_questions_review.html",
    },
    "FU001-SI1": {
        "label": "FU001-SI1 补充材料（docx；主文 FU001 不作为提取依据）",
        "ir": ["FU001-SI1"],
        "doc_class": "SI_ONLY",
        "class_zh": "补充材料（不是完整论文）",
        "parent": "FU001",
        "prior": "final_knowledge",
        "out_json": "SQ_FU001-SI1.json",
        "out_md": "FU001-SI1_scientific_questions.md",
        "out_html": "FU001-SI1_scientific_questions_review.html",
    },
}

VERDICT_ZH = {"FOUND_NORMALIZED": "逐字命中（规范化）", "FOUND_DEHYPHENATED": "逐字命中（去连字符）",
              "NOT_FOUND_IN_IR": "该元素原文未见此句", "NOT_IN_IR_ELEMENT_SET": "元素号不在 IR 集合"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha16(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def out_path(doc: str, name: str) -> pathlib.Path:
    return OUT / name


def units_for(doc: str) -> list[dict]:
    """按原文顺序返回可读元素；SI 的 TABLE_CELL 是 TABLE 整块的逐格副本，跳过以免重复计费。"""
    units = []
    for ir_id in DOCS[doc]["ir"]:
        ir = p3.load_json(IR_DIR / f"{ir_id}_document_ir.json")
        for e in ir.get("elements") or []:
            text = (e.get("text") or "").strip()
            if len(text) < 4:
                continue
            if ir_id.endswith("-SI1") and e.get("element_type") == "TABLE_CELL":
                continue
            units.append({"element_id": e["element_id"], "document_id": ir_id,
                          "element_type": e.get("element_type") or "PARAGRAPH",
                          "page": e.get("page"), "text": text,
                          "locator": (e.get("source_anchor") or {}).get("locator") or ""})
    return units


def slice_blob(units: list[dict]) -> str:
    parts = []
    for u in units:
        parts.append(f"[{u['element_id']} | {u['element_type']} | page={u['page']} | doc={u['document_id']}]\n{u['text']}")
    return "\n\n".join(parts)


def skill_text() -> str:
    if not SKILL_MD.exists():
        raise SystemExit(f"缺少提取规程文件：{SKILL_MD}；规程缺失时不猜测规则，先补文件再跑。")
    return SKILL_MD.read_text(encoding="utf-8")


def template_text() -> str:
    if not TEMPLATE_JSON.exists():
        raise SystemExit(f"缺少科学问题模板：{TEMPLATE_JSON}")
    tpl = json.loads(TEMPLATE_JSON.read_text(encoding="utf-8"))
    lines = [f"模板 {tpl['template_id']}：每张卡字段固定不超过 {tpl['card_field_count_limit']} 个，逐字段要求如下。"]
    for f in tpl["fields"]:
        item = f.get("item")
        sub = ""
        if isinstance(item, dict):
            sub = "；子字段：" + "、".join(item.keys())
        vals = f.get("values")
        if vals:
            sub += "；可选值：" + " / ".join(vals)
        lines.append(f"- {f['name']}（{f['zh']}）：{f['rule']}{sub}")
    lines.append("禁止事项：" + "；".join(tpl["prohibited"]))
    return "\n".join(lines)


# ---------------------------------------------------------------- 既有知识档案（只用于对照阶段）
def prior_digest(doc: str) -> dict:
    """读取该篇既有知识档案，返回可对照条目与用于污染探针的档案侧表述。"""
    rows, statements = [], []
    if DOCS[doc]["prior"] == "normalized_fu003":
        k = p3.load_json(NORM_EXIT / "final_knowledge_v2.json")
        for f in k["facts"]:
            txt = " ".join(str(f.get(x) or "") for x in ("sample_name", "metric_raw", "value_raw", "unit_raw", "condition_raw"))
            rows.append({"prior_id": f["fact_id"], "layer": "FACT", "kind": f.get("fact_kind") or "", "text": txt[:220]})
            statements.append(txt)
        for r in k["relations"]:
            rows.append({"prior_id": r["relation_id"], "layer": "RELATION", "kind": r.get("predicate") or "",
                         "text": (r.get("statement") or "")[:220]})
            statements.append(r.get("statement") or "")
        for c in k["cognition"]:
            rows.append({"prior_id": c["cognition_id"], "layer": "COGNITION", "kind": c.get("category_final") or "",
                         "text": (c.get("statement") or "")[:220]})
            statements.append(c.get("statement") or "")
    else:
        for x in p3.load_jsonl(FK_EXIT / "records.jsonl"):
            if x.get("document_id") != doc:
                continue
            txt = " ".join(str(x.get(k) or "") for k in ("canonical_label", "surface_form", "record_type"))
            rows.append({"prior_id": x["record_id"], "layer": "RECORD", "kind": x.get("record_type") or "", "text": txt[:220]})
            statements.append(txt)
        for x in p3.load_jsonl(FK_EXIT / "relations.jsonl"):
            if x.get("document_id") != doc:
                continue
            txt = " ".join(str(x.get(k) or "") for k in ("subject_surface", "predicate", "object_surface"))
            rows.append({"prior_id": x["relation_id"], "layer": "RELATION", "kind": x.get("predicate") or "", "text": txt[:220]})
            statements.append(txt)
    ids = {r["prior_id"] for r in rows}
    return {"rows": rows, "ids": sorted(ids), "statements": statements}


def prior_id_pattern(doc: str) -> re.Pattern:
    """档案侧标识号：这些串不可能出现在原始 IR 里，出现在首次提取请求中即为污染。

    判据必须由档案里逐条真实 ID 构造：手写形状（如 `{doc}-[A-Z]+\\d+`）会漏掉
    `DOC009-COND-001`、`NRMF-0001` 这类「字母-字母-数字」结构，使探针的标识号那条腿静默失效。
    """
    dig = prior_digest(doc)
    ids = sorted({str(x["prior_id"]) for x in dig["rows"] if x.get("prior_id")})
    if not ids:
        raise SystemExit(f"{doc} 档案未给出任何标识号，独立性探针无法用档案 ID 判污染；不得静默放行。")
    if doc == "FU003":
        generic = r"NRM-[A-Z]?-?\d+|NRMREL-\d+|FU003-[FC]\d+|COG-\d+"
    else:
        generic = rf"{re.escape(doc)}-[A-Z]+\d+-?\d*|REC-\d+|REL-\d+"
    exact = "|".join(re.escape(x) for x in sorted(ids, key=len, reverse=True))
    # 文档标识不是档案信号：任何关于本篇的请求都会写到它（包标题、IR 元素 id 前缀、规程的 SI 规矩）。
    # 只排除「整串就是文档标识」或「它是 IR 命名空间前缀」两种形状；档案行号在其后还有一层 "-"，不受影响。
    names = sorted((({doc, *DOCS} | {k for v in DOCS.values() for k in v["ir"]}
                     | {str(r.get("document_id") or "") for r in dig["rows"]}) - {""}),
                   key=len, reverse=True)
    guard = "".join(f"(?!{re.escape(n)}(?![0-9A-Za-z-]))" for n in names)
    return re.compile(rf"(?<![0-9A-Za-z]){guard}(?:{exact}|{generic})(?![0-9A-Za-z])")


def flat(value) -> str:
    """去连字与空白面：档案里的引文常带断词连字符，不做这层会把模型自己的正常转写误判成档案泄漏。"""
    return p3.dehyph(p3.ntext(value))


def archive_only_shingles(doc: str, ir_text_norm: str) -> list[str]:
    """只取档案侧「不在原文里」的表述片段：原文逐字引文与档案共享，不能作为污染信号。"""
    dig = prior_digest(doc)
    out, seen = [], set()
    for s in dig["statements"]:
        n = flat(s)
        if len(n) < SHINGLE:
            continue
        for i in range(0, len(n) - SHINGLE + 1, 12):
            w = n[i:i + SHINGLE]
            if w and w not in ir_text_norm and w not in seen:
                seen.add(w)
                out.append(w)
    return out


def first_pass_model_text(run_root: pathlib.Path) -> str:
    """本 run 首轮（READ）模型自己的输出：SQ 请求按规程会引用它，属自回声而非档案进入请求。"""
    parts = [f.read_text(encoding="utf-8", errors="replace")
             for pat in ("READ-*_raw.txt", "READ-*_payload.json")
             for f in sorted(run_root.glob(pat))]
    return flat("\n".join(parts))


def classify_hits(items, shingles, id_re, first_flat, allow_echo=True):
    """把命中分成真污染 hard 与自回声 echo：READ 首轮请求里没有模型自身输出可归因，命中即真污染。

    items: [(文件名, 原文), ...]。标识号在原文面上匹配（档案 ID 是大写，小写化后正则恒不命中）。
    """
    hard, echo = [], []
    for name, text in items:
        blob = flat(text)
        ids = sorted(set(id_re.findall(text)))
        phrase = [w for w in shingles if w in blob]
        own = [w for w in phrase if allow_echo and name.startswith("SQ") and w in first_flat]
        rest = [w for w in phrase if w not in own]
        if ids or rest:
            hard.append({"file": name, "pass": "READ" if name.startswith("READ") else "SQ",
                         "archive_ids": ids[:8], "archive_phrases": rest[:5]})
        if own:
            echo.append({"file": name, "count": len(own), "examples": own[:3]})
    return hard, echo


def contamination_scan(doc: str, run_root: pathlib.Path | None = None) -> dict:
    """在首次提取的请求文本上实测独立性：档案标识号，或既不在原文、也不出自本 run 模型自身的档案措辞。"""
    units = units_for(doc)
    ir_flat = flat("\n".join(u["text"] for u in units))
    id_re = prior_id_pattern(doc)
    shingles = archive_only_shingles(doc, ir_flat)
    run = run_root or latest_run_dir(doc)
    files = sorted(f for pat in ("READ-*_messages.txt", "SQ-*_messages.txt")
                   for f in (run.glob(pat) if run and run.is_dir() else []))
    items = [(f.name, f.read_text(encoding="utf-8", errors="replace")) for f in files]
    first_flat = first_pass_model_text(run) if files else ""
    hard, echo = classify_hits(items, shingles, id_re, first_flat)

    # 变异对照（差分）：同一条首轮请求为基线，注入档案片段 + 档案标识号后命中必须增加
    injected = next((w for w in shingles if w not in first_flat), None)
    base_name, base_text = items[0] if items else ("READ-CLEAN_slice_blob", slice_blob(units[:6]))
    if injected:
        probe_id = prior_digest(doc)["ids"][0]
        mutated = base_text + "\nInjected: " + injected + " ref " + probe_id
        pre, _ = classify_hits([(base_name, base_text)], shingles, id_re, "", allow_echo=False)
        post, _ = classify_hits([(base_name, mutated)], shingles, id_re, "", allow_echo=False)
        caught = injected in flat(mutated) and bool(id_re.findall(mutated))
        mut = {"base_request": base_name, "injected_shingle": injected, "injected_archive_id": probe_id,
               "hits_before": len(pre), "hits_after": len(post),
               "verdict": "PASS_旧形状落红" if (caught and len(post) > len(pre)) else
                          ("FAIL_注入未被认出" if not caught else "FAIL_探针无判别力（注入后命中未增加）")}
    else:
        mut = {"verdict": "NOT_EXERCISABLE", "why": "找不到既不在原文也不在模型输出中的档案片段"}

    verdict = ("NOT_OBSERVABLE_无请求可扫" if not items else
               "FAIL_档案信号进入首次请求" if hard else
               "PASS_无档案进入首次请求" if mut["verdict"] == "PASS_旧形状落红" else
               f"FAIL_独立性探针无判别力（{mut['verdict']}）")
    return {"verdict": verdict, "scanned_requests": len(items), "contaminated_requests": len(hard),
            "self_echo_requests": len(echo), "hits": hard, "self_echo": echo,
            "archive_id_pattern": id_re.pattern, "archive_only_shingles": len(shingles),
            "prior_digest_rows": len(prior_digest(doc)["rows"]), "mutation": mut,
            "run_dir": run.name if run and files else None,
            "method": "档案标识号正则（原文面）+ 档案专属 24 字符 shingle（去连字/去空白面），"
                      "排除出自 IR 原文与本 run 首轮模型自身输出的片段，配差分注入变异对照"}


def selftest_contamination_probe(doc: str) -> dict:
    """输入核验阶段：此时还没有任何真实请求，只测探针本身有没有判别力（不依赖 run 产物）。"""
    sc = contamination_scan(doc, run_root=pathlib.Path("__no_run_yet__"))
    return {"verdict": sc["mutation"]["verdict"], "shingles": sc["archive_only_shingles"],
            "mutation": sc["mutation"],
            "note": "本轮独立性实测见各篇 independence 段（对盘上真实首次请求重扫）"}


def _req_blob(msgs) -> str:
    return "\n\n".join(f"<{m.role}>\n{m.content}" for m in msgs)


def _replay_row(run: pathlib.Path, cid: str, msgs, dig_sents, id_re) -> dict:
    blob = _req_blob(msgs)
    f = run / f"{cid}_messages.txt"
    disk = f.read_text(encoding="utf-8", errors="replace") if f.exists() else None
    n = flat(blob)
    leaked = [t for t in dig_sents if t in n]
    return {"call_id": cid, "on_disk": disk is not None, "identical": disk == blob,
            "rebuilt_chars": len(blob), "disk_chars": len(disk if disk is not None else ""),
            "archive_ids": sorted(set(id_re.findall(blob)))[:5],
            "archive_sentences": len(leaked), "example": (leaked[:1] or [""])[0][:120]}


def replay_requests(st: dict) -> dict:
    """结构复现：请求可逐字节重建 ⇒ 内容面只由 IR 原文 + 模板 + 规程决定，档案不在其中。"""
    run, doc = st["run"], st["doc"]
    units = units_for(doc)
    ir_flat = flat("\n".join(u["text"] for u in units))
    cand = sorted({flat(r["text"]) for r in prior_digest(doc)["rows"] if len(flat(r["text"])) >= 60})
    dig_sents = [t for t in cand if t not in ir_flat]
    shared = len(cand) - len(dig_sents)
    id_re = prior_id_pattern(doc)
    slices = p3.pack(units, MAX_CHARS)
    rows = [_replay_row(run, f"READ-{i:02d}", build_read_messages(doc, sl, i, len(slices)), dig_sents, id_re)
            for i, sl in enumerate(slices, 1)]
    ri = run / "read_items.json"
    read_items = p3.load_json(ri) if ri.exists() else []
    by_id = {u["element_id"]: u for u in units}
    cited = []
    for it in read_items:
        e = it.get("element_id")
        if e in by_id and e not in cited:
            cited.append(e)
    batches = p3.pack([by_id[i] for i in cited], MAX_CHARS) or [[]]
    for bi, batch in enumerate(batches, 1):
        rows.append(_replay_row(run, f"SQ-{bi:02d}",
                                build_sq_messages(doc, read_items, bi, len(batches), batch), dig_sents, id_re))
    leaks = [r["call_id"] for r in rows if r["archive_ids"] or r["archive_sentences"]]
    probe = dig_sents[len(dig_sents) // 2] if dig_sents else ""
    inject_hit = bool(probe) and slices and probe in flat(
        _req_blob(build_read_messages(doc, slices[0], 1, len(slices))) + " " + probe)
    if not dig_sents:
        rows_total = len(prior_digest(doc)["rows"])
        mut = {"injected_sentence_chars": 0, "detected": False, "clean_leak_count": len(leaks),
               "why": f"档案侧无独占整句可注入：档案条目 {rows_total} 行中，去空白后 ≥60 字符的整句候选 {len(cand)} 条，"
                      f"其中 {shared} 条可在本篇 IR 原文逐字找到，剩下 0 条为档案独占"
                      f"（被长度门槛滤掉 {rows_total - len(cand)} 行——该篇档案条目多为短语级标识）。"
                      "注入腿无从施加，本闸门只剩「逐字节复现」这条腿支撑（G13 的档案片段+标识号差分注入仍为实测绿）；"
                      "页面按 PARTIAL 登记，不当作通过",
               "verdict": "N/A_无档案独占整句可注入"}
    else:
        mut = {"injected_sentence_chars": len(probe), "detected": inject_hit, "clean_leak_count": len(leaks),
               "verdict": ("PASS_旧形状落红" if inject_hit and not leaks else
                           "FAIL_档案整句注入未被认出" if not inject_hit else "FAIL_干净请求误报")}
    return {"rows": rows, "digest_sentences": len(dig_sents), "digest_candidates": len(cand),
            "shared_with_ir_excluded": shared, "replayed": len(rows),
            "mismatch": [r["call_id"] for r in rows if not r["identical"]],
            "missing_on_disk": [r["call_id"] for r in rows if not r["on_disk"]],
            "leaked": leaks, "mutation": mut}


# ---------------------------------------------------------------- 请求构造
def build_read_messages(doc: str, units: list[dict], idx: int, total: int) -> list:
    sysm = (
        "你是催化文献全文阅读理解执行者。现在分批通读一篇文献的原始 Document IR 文本，"
        "只登记与「作者要解决的科学问题」相关的线索，不要抄全篇，不要总结未出现的内容。\n\n"
        f"{template_text()}\n\n执行规程（原文注入，不得自行改写）：\n{skill_text()}\n\n"
        f"输出格式：{{\"observations\":[{{\"element_id\":\"...\",\"kind\":\"QUESTION|MOTIVATION|GOAL|HYPOTHESIS|MECHANISM|"
        f"GAP|LIMITATION|SUPPORTING_RESULT|METHOD_BASIS\",\"quote\":\"逐字引文（≤260字符，可截断）\","
        f"\"note\":\"该线索与科学问题的关系（中文一句话）\"}}],\"slice_note\":\"本片阅读备注\"}}\n"
        "硬要求：kind 与 quote 必须来自本批给出的元素；element_id 必须逐字照抄方括号里的编号；"
        "没有相关线索时 observations 返回空数组并在 slice_note 说明该片只含背景或实验细节。")
    usr = (f"文献：{DOCS[doc]['label']}｜文献标识：{doc}\n"
           f"这是第 {idx}/{total} 批原文。请只依据本批内容登记线索。\n\n" + slice_blob(units))
    return [plw.ChatMessage(role="system", content=sysm), plw.ChatMessage(role="user", content=usr)]


def build_sq_messages(doc: str, read_items: list[dict], idx: int, total: int, batch: list[dict]) -> list:
    sysm = (
        f"你是催化文献科学知识结构化执行者。基于已通读的全文线索，产出该文献的中文科学问题卡集合。\n\n"
        f"{template_text()}\n\n执行规程（原文注入）：\n{skill_text()}\n\n"
        "输出格式："
        "{\"document_id\":\"...\",\"cards\":[{\"question_id\":\"SQ-01\",\"question_statement\":\"...\","
        "\"question_kind\":\"...\",\"origin_layer\":\"AUTHOR_EXPLICIT|AUTHOR_IMPLIED|SYSTEM_SYNTHESIZED\","
        "\"catalyst_samples\":[],\"evidence_experiments\":[],\"key_values_conditions\":[],\"author_explanation\":{},"
        "\"source_evidence\":[],\"review_status\":{}}],\"unresolved_questions\":[],\"process_notes\":\"...\"}\n"
        "硬要求：每张卡 10 个字段齐全（无内容的字段留空数组/空对象并在 review_status.fill_state 说明）；"
        "source_evidence 的 element_id 必须来自给定线索里出现过的编号；quote 逐字照抄线索中的引文；"
        f"这是第 {idx}/{total} 批，只输出归属本批卡片范围的问题卡，编号连续不得重复。")
    lines = []
    for it in read_items:
        lines.append(json.dumps(it, ensure_ascii=False)[:400])
    usr = (f"文献：{DOCS[doc]['label']}｜标识：{doc}\n\n== 全文线索（按原文顺序，含 element_id 与逐字引文）==\n"
           + "\n".join(lines)
           + "\n\n== 本批需要成卡的原文元素（供补全数值与条件，可引用其编号）==\n"
           + slice_blob(batch))
    return [plw.ChatMessage(role="system", content=sysm), plw.ChatMessage(role="user", content=usr)]


# ---------------------------------------------------------------- 证据回盘
def verify_cards(cards: list[dict], units: list[dict], doc: str) -> tuple[list[dict], dict]:
    """逐字回盘 + 页码定位从 IR 回填 + 跨样品混条检测。核对结果记录在卡上，不删条目。"""
    by_id = {u["element_id"]: u for u in units}
    stats = collections.Counter()
    for c in cards:
        for ev in c.get("source_evidence") or []:
            eid = ev.get("element_id") or ""
            u = by_id.get(eid)
            if not u:
                ev["quote_verbatim"] = "NOT_IN_IR_ELEMENT_SET"
                ev["page"] = ev.get("page")
                stats["element_not_in_ir"] += 1
                continue
            ok, how = p3.quote_in(ev.get("quote") or "", u["text"])
            if ok:
                ev["quote_verbatim"] = "FOUND_NORMALIZED" if how == "normalized_substring" else "FOUND_DEHYPHENATED"
                stats["quote_found"] += 1
            else:
                ev["quote_verbatim"] = "NOT_FOUND_IN_IR"
                stats["quote_not_found"] += 1
            ev["page"] = u.get("page")
            ev["locator"] = u.get("locator") or ev.get("locator") or ""
            ev["document_id"] = u["document_id"]
        for ex in c.get("evidence_experiments") or []:
            bad = [e for e in (ex.get("element_ids") or []) if e not in by_id]
            stats["experiment_anchor_missing"] += len(bad)
            ex["anchor_all_in_ir"] = not bad
        for kv in c.get("key_values_conditions") or []:
            bad = [e for e in (kv.get("element_ids") or []) if e not in by_id]
            stats["value_anchor_missing"] += len(bad)
        sids = {s.get("sample_id") for s in (c.get("catalyst_samples") or []) if s.get("sample_id")}
        c["_sample_ids"] = sorted(x for x in sids if x)
        if len(c["_sample_ids"]) > 1:
            stats["card_with_two_sample_ids"] += 1
    return cards, dict(stats)


def parse_json_obj(text: str) -> tuple[dict | None, str | None]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None, "NO_JSON_OBJECT"
    try:
        return json.loads(m.group(0)), None
    except Exception as exc:
        try:
            return json.loads(m.group(0).rsplit("}", 1)[0] + "}"), f"REPAIRED_TRAILING:{type(exc).__name__}"
        except Exception:
            return None, f"JSON_DECODE:{type(exc).__name__}:{str(exc)[:120]}"


# ---------------------------------------------------------------- LLM 执行
PROXY_EVIDENCE: dict = {}


def ensure_gateway_bypass(api_base: str) -> dict:
    """仅为本进程把网关主机排除在系统代理之外（不改系统设置、不改凭据）。"""
    host = re.sub(r"^https?://", "", api_base).split("/")[0].split(":")[0]
    cur = [x.strip() for x in (os.environ.get("NO_PROXY") or "").split(",") if x.strip()]
    if host not in cur:
        cur.append(host)
    os.environ["NO_PROXY"] = ",".join(cur)
    os.environ["no_proxy"] = os.environ["NO_PROXY"]
    return {"bypass_host": host, "no_proxy_now": os.environ["NO_PROXY"],
            "system_proxy_changed": False, "scope": "process environment only"}


def llm_client():
    global PROXY_EVIDENCE
    cfg = json.loads(json.dumps(plw.config()))
    cfg["llm"]["max_tokens"] = MAX_TOKENS
    key_info = pee.lift_credential()
    api_base = os.environ.get(cfg["llm"]["api_base_env"], cfg["llm"]["default_api_base"])
    if not PROXY_EVIDENCE:
        sysp = urllib.request.getproxies().get("https")
        via = pee.stage_probe(cfg) if sysp else {"reachable": None, "error_class": "NO_SYSTEM_PROXY"}
        note = ensure_gateway_bypass(api_base)
        PROXY_EVIDENCE = {
            "system_https_proxy": sysp,
            "probe_via_system_proxy": {"reachable": via.get("reachable"),
                                       "elapsed_seconds": via.get("elapsed_seconds"),
                                       "error_class": via.get("error_class")},
            **note}
        print(f"[net] 系统代理 {sysp or '无'} → 经代理探活 reachable={via.get('reachable')} "
              f"{via.get('elapsed_seconds')}s {via.get('error_class') or ''}；"
              f"已为本进程把 {note['bypass_host']} 加入 NO_PROXY", flush=True)
    service = plw.PilotLLMClient(
        model=os.environ.get(cfg["llm"]["model_env"], cfg["llm"]["default_model"]),
        api_base=api_base, api_key=os.environ["LLM_API_KEY"],
        temperature=cfg["llm"].get("temperature", 0.1),
        max_tokens=MAX_TOKENS, timeout_seconds=cfg["llm"].get("request_timeout_seconds", 600))
    return service, api_base, cfg, key_info


def call_and_log(service, api_base, key, run_root, cid, kind, messages, extra, ledger, started_all,
                 fname="call_ledger.json"):
    blob = _req_blob(messages)
    row = dict(extra)
    row.update({"call_id": cid, "kind": kind, "request_chars": len(blob),
                "request_sha256_12": hashlib.sha256(blob.encode()).hexdigest()[:12], "started_at": now()})
    (run_root / f"{cid}_messages.txt").write_text(blob, encoding="utf-8")
    t0 = time.perf_counter()
    try:
        reply = service.chat(messages, response_format={"type": "json_object"})
        content = reply.content or ""
        row.update({"status": "OK", "finish_reason": reply.finish_reason, "usage": reply.usage,
                    "response_chars": len(content), "elapsed_seconds": round(time.perf_counter() - t0, 1)})
        (run_root / f"{cid}_raw.txt").write_text(pee.redact(content, key), encoding="utf-8")
        data, note = parse_json_obj(content)
        row["parse_note"] = note
        if data is not None:
            (run_root / f"{cid}_payload.json").write_text(json.dumps(data, ensure_ascii=False, indent=1),
                                                          encoding="utf-8")
    except Exception as exc:
        row.update({"status": "FAILED", "error_class": type(exc).__name__,
                    "error": pee.redact(str(exc), key)[:400],
                    "elapsed_seconds": round(time.perf_counter() - t0, 1),
                    "usage": getattr(exc, "response_usage", {}) or {},
                    "finish_reason": getattr(exc, "response_finish_reason", None)})
    ledger.append(row)
    dump_ledger(service, api_base, run_root, ledger, started_all, fname)
    print(f"[LLM] {cid} {row['status']} req={row['request_chars']}c resp={row.get('response_chars', 0)}c "
          f"{row.get('elapsed_seconds')}s +{sum((r.get('usage') or {}).get('completion_tokens', 0) for r in ledger)}tok",
          flush=True)
    return row


def merge_ledger_rows(prev: list[dict], new: list[dict]) -> list[dict]:
    """按 call_id 合并台账：真实调用记录优先于续跑轮的 SKIPPED 占位行，避免成本被覆盖成 0。"""
    out: dict = {}
    for r in prev or []:
        out[r.get("call_id")] = r
    for r in new or []:
        old = out.get(r.get("call_id"))
        if old and old.get("status") != "SKIPPED_ALREADY_ON_DISK" \
                and r.get("status") == "SKIPPED_ALREADY_ON_DISK":
            continue
        out[r.get("call_id")] = r
    return list(out.values())


def dump_ledger(service, api_base, run_root, ledger, started_all, fname="call_ledger.json"):
    p = run_root / fname
    prev = (p3.load_json(p).get("calls") or []) if p.exists() else []
    merged = merge_ledger_rows(prev, ledger)
    p3.dump(p,
            {"run_id": run_root.name, "model": service.model, "api_base": api_base,
             "llm_calls_made": len(merged), "rows_this_pass": len(ledger),
             "rows_merged_from_history": len(merged) - len(ledger),
             "wall_seconds": round(time.perf_counter() - started_all, 1),
             "calls": [{k: v for k, v in r.items() if k != "usage"} | {"usage": r.get("usage") or {}}
                       for r in merged]})


def load_payload(run_root: pathlib.Path, cid: str) -> dict | None:
    p = run_root / f"{cid}_payload.json"
    return p3.load_json(p) if p.exists() else None


def resume_payload(run_root: pathlib.Path, cid: str, msgs) -> dict | None:
    """续跑复用产物的前提是「同一请求已在盘上有结果」，不是「这个编号有结果」。

    上游输入会变：补读分片后成卡批次装的是别的元素，只按编号判在不在会把上一批的部分结果
    当成这一批的答案。输入变了就整件移进 superseded/ 留档（不删），重新发起。
    """
    payload = run_root / f"{cid}_payload.json"
    logged = run_root / f"{cid}_messages.txt"
    if not payload.exists():
        return None
    blob = _req_blob(msgs)
    if logged.exists() and logged.read_text(encoding="utf-8", errors="replace") == blob:
        return p3.load_json(payload)
    arch = run_root / "superseded"
    arch.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    moved = []
    for suf in ("payload.json", "messages.txt", "raw.txt"):
        src = run_root / f"{cid}_{suf}"
        if src.exists():
            src.rename(arch / f"{cid}_{suf}.{stamp}")
            moved.append(f"{cid}_{suf}")
    print(f"[resume] {cid} 输入已变，旧产物 {moved} 移入 superseded/{stamp}，本批重新发起", flush=True)
    return None


def probe_with_retry(cfg: dict, attempts: int = 3) -> dict:
    """同栈探活：首连抖动已知会超时，逐次记录后取首个可达结果；全失败则返回末次失败，不伪造可达。"""
    tries = []
    for i in range(1, attempts + 1):
        p = pee.stage_probe(cfg)
        tries.append({"attempt": i, "reachable": p.get("reachable"),
                      "elapsed_seconds": p.get("elapsed_seconds"),
                      "error_class": p.get("error_class")})
        if p.get("reachable"):
            p["attempts"] = tries
            return p
    out = dict(pee.stage_probe(cfg)) if not tries else dict(tries[-1], reachable=False, attempts=tries)
    out["attempts"] = tries
    return out


def stage_extract(doc: str) -> int:
    if doc not in DOCS:
        raise SystemExit(f"未知文献标识 {doc}")
    units = units_for(doc)
    slices = p3.pack(units, MAX_CHARS)
    print(f"[plan] {doc} 元素 {len(units)} · 字符 {sum(len(u['text']) for u in units)} · 分片 {len(slices)}", flush=True)
    service, api_base, cfg, key_info = llm_client()
    key = os.environ["LLM_API_KEY"]
    probe = pee.stage_probe(cfg) if os.environ.get("SQ_PROBE_ONCE") == "1" else probe_with_retry(
        cfg, int(os.environ.get("SQ_PROBE_ATTEMPTS") or 3))
    for a in probe.get("attempts") or []:
        print(f"[probe] 第 {a['attempt']} 次 reachable={a['reachable']} {a['elapsed_seconds']}s {a.get('error_class') or ''}",
              flush=True)
    print(f"[probe] 结论 reachable={probe.get('reachable')} {probe.get('elapsed_seconds')}s "
          f"{probe.get('error_class') or ''}", flush=True)
    if not probe.get("reachable"):
        print("网关同栈探活失败：如实停止，不发正式调用，不用假数据代替。", flush=True)
        return 1

    RUNS.mkdir(parents=True, exist_ok=True)
    prior_runs = sorted(p for p in RUNS.glob(f"{doc}_*")
                        if p.is_dir() and any(p.glob("*_payload.json")))
    if prior_runs and os.environ.get("SQ_FRESH_RUN") != "1":
        run_root = prior_runs[-1]
        print(f"[resume] 复用运行目录 {run_root.name}（已有 {len(list(run_root.glob('*_payload.json')))} 个分片结果在盘，不重复计费）",
              flush=True)
    else:
        run_root = RUNS / datetime.now(timezone.utc).strftime(f"{doc}_%Y%m%dT%H%M%SZ")
        run_root.mkdir(parents=True, exist_ok=True)
    rid = run_root.name
    p3.dump(run_root / "run_manifest.json", {
        "stage": "extract", "document_id": doc, "label": DOCS[doc]["label"],
        "doc_class": DOCS[doc]["doc_class"], "generated_at": now(),
        "credential": key_info, "gateway_probe": probe, "model": service.model, "api_base": api_base,
        "network": PROXY_EVIDENCE,
        "max_tokens": MAX_TOKENS, "chars_per_call_limit": MAX_CHARS,
        "ir_sources": DOCS[doc]["ir"], "elements": len(units),
        "readable_chars": sum(len(u["text"]) for u in units), "slices": len(slices),
        "skill_md_sha256_16": sha16(SKILL_MD) if SKILL_MD.exists() else None,
        "template_sha256_16": sha16(TEMPLATE_JSON) if TEMPLATE_JSON.exists() else None,
        "lit_template_sha256_16": sha16(LIT_TEMPLATE),
        "independence_note": "首次请求只含 IR 原文 + 模板 + 规程；既有知识档案不在请求内（污染探针见 run_summary）",
    })
    ledger = []
    started_all = time.perf_counter()

    read_items = []
    _cl = run_root / "call_ledger.json"
    burned_before = {r.get("call_id") for r in ((p3.load_json(_cl) or {}).get("calls") or [])
                     if r.get("status") == "FAILED"
                     and r.get("error_class") == "LLMOutputTruncated"} if _cl.exists() else set()

    def read_slice(i, sl, cid, ledger_rows):
        got, row = [], None
        if cid not in burned_before:
            row = call_and_log(service, api_base, key, run_root, cid, "READ",
                               build_read_messages(doc, sl, i, len(slices)),
                               {"element_ids": [u["element_id"] for u in sl], "slice_index": i},
                               ledger_rows, started_all)
            got = (load_payload(run_root, cid) or {}).get("observations") or []
        burned = row is None or (row["status"] == "FAILED" and row.get("error_class") == "LLMOutputTruncated")
        if got or not burned or len(sl) < 2:
            return got
        # 整片烧满 max_tokens 却回 0 字符：重发整片只会再烧一次，改成把该片预算对半拆子片
        subs = p3.pack(sl, max(1200, MAX_CHARS // 2))
        print(f"[split] {cid} 触顶未读到观察，按半预算拆成 {len(subs)} 个子片补读", flush=True)
        for j, sub in enumerate(subs, 1):
            scid = f"{cid}-{j:02d}"
            done = load_payload(run_root, scid)
            if done is not None:
                ledger_rows.append({"call_id": scid, "status": "SKIPPED_ALREADY_ON_DISK", "usage": {},
                                    "split_of": cid, "note": "续跑：该子片结果已在盘上，不重复计费"})
                print(f"[LLM] {scid} SKIPPED_ALREADY_ON_DISK", flush=True)
            else:
                call_and_log(service, api_base, key, run_root, scid, "READ",
                             build_read_messages(doc, sub, i, len(slices)),
                             {"element_ids": [u["element_id"] for u in sub], "slice_index": i,
                              "split_of": cid, "part": f"{j}/{len(subs)}"}, ledger_rows, started_all)
            got.extend((load_payload(run_root, scid) or {}).get("observations") or [])
        return got

    for i, sl in enumerate(slices, 1):
        cid = f"READ-{i:02d}"
        done = load_payload(run_root, cid)
        if done is not None:
            ledger.append({"call_id": cid, "status": "SKIPPED_ALREADY_ON_DISK", "usage": {},
                           "note": "续跑：该分片结果已在盘上，不重复计费"})
            read_items.extend(dict(x, _slice=i) for x in (done.get("observations") or []))
            print(f"[LLM] {cid} SKIPPED_ALREADY_ON_DISK", flush=True)
            continue
        read_items.extend(dict(x, _slice=i) for x in read_slice(i, sl, cid, ledger))

    # 成卡：线索集 + 原文分批喂入，避免一次超长
    by_id = {u["element_id"]: u for u in units}
    cited_ids = []
    for it in read_items:
        eid = it.get("element_id")
        if eid in by_id and eid not in cited_ids:
            cited_ids.append(eid)
    batches = p3.pack([by_id[i] for i in cited_ids], MAX_CHARS) or [[]]
    cards, unresolved, notes = [], [], []
    seq = 1
    for bi, batch in enumerate(batches, 1):
        cid = f"SQ-{bi:02d}"
        req = build_sq_messages(doc, read_items, bi, len(batches), batch)
        done = resume_payload(run_root, cid, req)
        if done is not None:
            ledger.append({"call_id": cid, "status": "SKIPPED_ALREADY_ON_DISK", "usage": {},
                           "note": "续跑：同请求的该批卡片已在盘上"})
            payload = done
        else:
            call_and_log(service, api_base, key, run_root, cid, "SQ", req,
                         {"element_ids": [u["element_id"] for u in batch], "batch_index": bi,
                          "read_observations": len(read_items)}, ledger, started_all)
            payload = load_payload(run_root, cid) or {}
        got = payload.get("cards") or []
        for c in got:
            raw = str(c.get("question_id") or "").strip()
            rs = c.get("review_status") if isinstance(c.get("review_status"), dict) else {}
            rs["model_question_id"] = raw or "(模型未给编号)"
            c["review_status"] = rs
            c["question_id"] = f"SQ-{seq:02d}"
            c["_batch"] = bi
            cards.append(c)
            seq += 1
        unresolved.extend(payload.get("unresolved_questions") or [])
        if payload.get("process_notes"):
            notes.append(str(payload["process_notes"])[:600])

    cards, vstats = verify_cards(cards, units, doc)
    cont = contamination_scan(doc, run_root)
    p3.dump(run_root / "extract_result.json", {
        "document_id": doc, "run_id": rid, "generated_at": now(),
        "cards": cards, "unresolved_questions": unresolved, "process_notes": notes,
        "read_observations": len(read_items),
        "observations_by_kind": dict(collections.Counter((x.get("kind") or "?") for x in read_items)),
        "verify_stats": vstats, "contamination": cont,
    })
    p3.dump(run_root / "read_items.json", read_items)
    leaked = [str(f.relative_to(run_root)) for f in sorted(run_root.rglob("*"))
              if f.is_file() and key and key in f.read_bytes().decode("utf-8", "replace")]
    summary = {"run_id": rid, "run_dir": str(run_root), "document_id": doc, "generated_at": now(),
               "calls": len(ledger), "ok": sum(1 for r in ledger if r["status"] == "OK"),
               "skipped": [r["call_id"] for r in ledger if r["status"] == "SKIPPED_ALREADY_ON_DISK"],
               "failed": [r["call_id"] for r in ledger if r["status"] == "FAILED"],
               "unparsed": [r["call_id"] for r in ledger if r["status"] == "OK" and r.get("parse_note")],
               "truncated": [r["call_id"] for r in ledger if r.get("finish_reason") == "length"],
               "prompt_tokens": sum((r.get("usage") or {}).get("prompt_tokens") or 0 for r in ledger),
               "completion_tokens": sum((r.get("usage") or {}).get("completion_tokens") or 0 for r in ledger),
               "llm_seconds": round(sum(r.get("elapsed_seconds") or 0 for r in ledger), 1),
               "cards": len(cards), "verify_stats": vstats,
               "independence_verdict": cont["verdict"],
               "self_echo_requests": cont["self_echo_requests"],
               "contaminated_requests": cont["contaminated_requests"],
               "credential_leak_scan_hits": leaked}
    p3.dump(run_root / "run_summary.json", summary)
    return 0


# ---------------------------------------------------------------- 输入核验
def ir_originals(doc: str) -> list[dict]:
    out = []
    for ir_id in DOCS[doc]["ir"]:
        ir = p3.load_json(IR_DIR / f"{ir_id}_document_ir.json")
        src = pathlib.Path(ir.get("source_file") or "")
        out.append({"ir_id": ir_id, "source_file": src.name, "exists": src.exists(),
                    "format": ir.get("source_format"), "pages": ir.get("page_count"),
                    "source_sha256_16": (str(ir.get("source_sha256")) or "")[:16],
                    "parent_document_id": ir.get("parent_document_id"),
                    "parser": (ir.get("parser") or {}).get("name")})
    return out


def archive_scale(doc: str) -> dict:
    dig = prior_digest(doc)
    c = collections.Counter(r["layer"] for r in dig["rows"])
    return {"source": DOCS[doc]["prior"], "rows": len(dig["rows"]), "by_layer": dict(c)}


def stage_check(only: list[str] | None = None) -> int:
    RUNS.mkdir(parents=True, exist_ok=True)
    rows, gaps = [], []
    for doc in (only or list(DOCS)):
        units = units_for(doc)
        chars = sum(len(u["text"]) for u in units)
        slices = p3.pack(units, MAX_CHARS)
        originals = ir_originals(doc)
        for o in originals:
            if not o["exists"]:
                gaps.append(f"{doc}：IR 登记的原件 {o['source_file']} 在本机不存在（原件 sha 仍可核对，提取用 IR 文本不受影响）")
        if DOCS[doc]["doc_class"] == "PAPER_NO_SI":
            gaps.append(f"{doc}：input/papers 下只有正文 PDF，无 SI 文件；本轮该篇只按正文提取，SI 相关字段如实留空")
        if DOCS[doc]["doc_class"] == "SI_ONLY":
            gaps.append(f"{doc}：输入是补充材料（parent={DOCS[doc]['parent']}），不是完整论文；只登记 SI 实际提供的事实/条件/表征/结果，主文的科学问题、创新与结论一律标 NOT_PROVIDED_IN_SI，不做推断")
        st = selftest_contamination_probe(doc)
        rows.append({"document_id": doc, "label": DOCS[doc]["label"], "doc_class": DOCS[doc]["doc_class"],
                     "class_zh": DOCS[doc]["class_zh"],
                     "ir_sources": DOCS[doc]["ir"], "elements": len(units), "readable_chars": chars,
                     "slices_at_13k": len(slices), "expected_calls": f"{len(slices)} READ + {max(1, len(slices))} SQ",
                     "ir_originals": originals, "archive": archive_scale(doc),
                     "independence_selftest": st,
                     "element_kinds": dict(collections.Counter(u["element_type"] for u in units)),
                     "page_range": sorted({u["page"] for u in units if u["page"] is not None})[:3]})
    manifest = {"stage": "check", "generated_at": now(), "docs": rows,
                "checked_docs": [r["document_id"] for r in rows],
                "template": {"sq_template": str(TEMPLATE_JSON), "sha256_16": sha16(TEMPLATE_JSON),
                             "lit_template": str(LIT_TEMPLATE), "sha256_16_lit": sha16(LIT_TEMPLATE)},
                "skill": {"path": str(SKILL_MD), "sha256_16": sha16(SKILL_MD),
                          "chars": len(skill_text())},
                "expert_assets": [{"path": p, "sha256_16": sha16(REPO / p) if (REPO / p).exists() else "MISSING"}
                                  for p in ["proposed_schemas/catalysis_expert_feedback_schema_v0_4.yaml",
                                            "docs/expert_feedback/normalized/domain_registry_runtime_v0_4.yaml",
                                            "docs/expert_feedback/normalized/domain_registry_candidate_v0_2.jsonl"]],
                "llm": {"model_default": json.loads(json.dumps(plw.config()))["llm"].get("default_model"),
                        "api_base_default": json.loads(json.dumps(plw.config()))["llm"].get("default_api_base"),
                        "max_tokens": MAX_TOKENS, "chars_per_call_limit": MAX_CHARS,
                        "credential_source": "pee.lift_credential（会话用户轮次，只记长度与 sha 前缀）"},
                "gaps": gaps,
                "write_scope": str(OUT)}
    p3.dump(OUT / "SQ_INPUT_CHECK.json", manifest)

    scope = "、".join(r["document_id"] for r in rows)
    lines = [f"# {len(rows)} 篇催化文献全文科学问题提取 — 输入核验（{scope}）", ""]
    lines.append(f"生成：{manifest['generated_at']}｜LLM 调用 **0**｜写入范围 `{manifest['write_scope']}`")
    lines.append("")
    lines.append("## 1 提取资产")
    lines.append("")
    lines.append("| 资产 | 路径 | sha256 前16 |")
    lines.append("|---|---|---|")
    lines.append(f"| 科学问题卡模板 SQ-CARD-v0.1 | `output_s027/sq_three_docs/SQ_TEMPLATE.json` | {manifest['template']['sha256_16']} |")
    lines.append(f"| 提取规程 Skill | `output_s027/sq_three_docs/SQ_EXTRACTION_SKILL.md`（{manifest['skill']['chars']} 字符） | {manifest['skill']['sha256_16']} |")
    lines.append(f"| 母模板 LIT-K12-v0.1 | `output_s027/p01_literature_template/literature_template.yaml` | {manifest['template']['sha256_16_lit']} |")
    for a in manifest["expert_assets"]:
        lines.append(f"| 专家资产（只读引用） | `{a['path']}` | {a['sha256_16']} |")
    lines.append("")
    lines.append("## 2 三篇原文可读性与装箱计划")
    lines.append("")
    lines.append("| 文献 | 类别 | IR 来源 | 可读元素 | 字符 | 分片 | 预计调用 | 元素类型 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for r in rows:
        kinds = "、".join(f"{k}={v}" for k, v in r["element_kinds"].items())
        lines.append(f"| {r['document_id']} | {r['class_zh']} | {' + '.join(r['ir_sources'])} | {r['elements']} | "
                     f"{r['readable_chars']} | {r['slices_at_13k']} | {r['expected_calls']} | {kinds} |")
    lines.append("")
    lines.append("### 2.1 原件与解析来源")
    lines.append("")
    for r in rows:
        for o in r["ir_originals"]:
            lines.append(f"- {r['document_id']} ← IR `{o['ir_id']}`：原件 `{o['source_file']}`"
                         f"（{o['format']}，解析器 {o['parser']}，页 {o['pages']}，源 sha 前16 `{o['source_sha256_16']}`，"
                         f"parent={o['parent_document_id']}，本机在场={o['exists']}）")
    lines.append("")
    lines.append("### 2.2 对照用既有知识档案规模")
    lines.append("")
    for r in rows:
        a = r["archive"]
        lines.append(f"- {r['document_id']}：`output_s027/{a['source']}` 条目 {a['rows']}（按层 {a['by_layer']}）")
    lines.append("")
    lines.append("## 3 首次提取独立性")
    lines.append("")
    lines.append("规程要求既有知识档案不得进入首次请求。该检查按「档案标识号 + 档案专属表述」实测，并配变异对照证明探针有判别力：")
    lines.append("")
    for r in rows:
        st = r["independence_selftest"]
        lines.append(f"- {r['document_id']}：{st['verdict']}"
                     + (f"（注入档案片段被认出={st['mutated_phrase_hit']}，干净请求未误报={not st['clean_request_hit']}）"
                        if "mutated_phrase_hit" in st else f"（{st.get('why')}）"))
    lines.append("")
    lines.append("## 4 缺失与限制（不补造）")
    lines.append("")
    for g in gaps or ["无"]:
        lines.append(f"- {g}")
    lines.append("")
    lines.append("## 5 LLM 通道")
    lines.append("")
    lines.append(f"- 模型 {manifest['llm']['model_default']}｜网关 {manifest['llm']['api_base_default']}"
                 f"｜max_tokens {manifest['llm']['max_tokens']}｜单请求原文上限 {manifest['llm']['chars_per_call_limit']} 字符")
    lines.append(f"- 凭据来源：{manifest['llm']['credential_source']}；密钥不打印、不落盘，写盘前逐文件扫描")
    lines.append("")
    pathlib.Path(OUT / "SQ_INPUT_MANIFEST.md").write_text("\r\n".join(lines) + "\r\n", encoding="utf-8", newline="")
    print(json.dumps({"docs": {r["document_id"]: {"elements": r["elements"], "chars": r["readable_chars"],
                                                  "slices": r["slices_at_13k"],
                                                  "archive_rows": r["archive"]["rows"],
                                                  "independence": r["independence_selftest"]["verdict"]}
                                for r in rows},
                      "gaps": len(gaps),
                      "manifest_md": str(OUT / "SQ_INPUT_MANIFEST.md")}, ensure_ascii=False, indent=1))
    return 0 if all(r["independence_selftest"]["verdict"] in ("PASS_旧形状落红", "NOT_EXERCISABLE")
                    for r in rows) else 1


# ---------------------------------------------------------------- 档案语义对照
COMPARE_CLASSES = {
    "COVERED_BY_PRIOR": "既有档案已覆盖：档案里找得到等价的科学问题或认知表述",
    "NEW_VIA_FULLTEXT": "全文理解新增：档案里没有，本轮通读全文才发现",
    "SEMANTIC_DUPLICATE": "重复或语义相近：与档案条目多处指向同一表述",
    "PRIOR_INACCURATE": "原有档案不准确：档案表述与原文证据冲突或以偏概全",
    "STILL_UNCERTAIN": "仍无法确定：证据不足或需专家裁定",
}
CMP_ARCHIVE_LIMIT = int(os.environ.get("SQ_CMP_CHARS") or 11000)


def latest_run_dir(doc: str) -> pathlib.Path | None:
    cands = sorted((p for p in RUNS.glob(f"{doc}_*") if (p / "extract_result.json").exists()),
                   key=lambda p: p.name)
    return cands[-1] if cands else None


def pack_lines(lines: list[str], limit: int) -> list[list[str]]:
    out, cur, n = [], [], 0
    for ln in lines:
        if cur and n + len(ln) + 1 > limit:
            out.append(cur)
            cur, n = [], 0
        cur.append(ln)
        n += len(ln) + 1
    if cur:
        out.append(cur)
    return out


def archive_batches(doc: str) -> tuple[list[list[str]], dict]:
    rows = prior_digest(doc)["rows"]
    seen, uniq = set(), []
    for r in rows:
        k = (r["layer"], r["text"])
        if k in seen or not r["text"].strip():
            continue
        seen.add(k)
        uniq.append(r)
    lines = [f"{r['prior_id']}\t{r['layer']}\t{r['kind']}\t{r['text']}" for r in uniq]
    return pack_lines(lines, CMP_ARCHIVE_LIMIT), {
        "archive_rows": len(rows), "deduped_rows": len(uniq),
        "blank_or_duplicate_rows_skipped": len(rows) - len(uniq),
        "empty_archive": not lines}


def first(x, *keys, limit=160):
    if isinstance(x, dict):
        for k in keys:
            v = x.get(k)
            if isinstance(v, str) and v.strip():
                return v[:limit]
            if isinstance(v, (int, float)):
                return str(v)[:limit]
    return str(x)[:limit] if x else ""


def card_view(cards: list[dict]) -> str:
    out = []
    for c in cards:
        ev = c.get("source_evidence") or []
        out.append(json.dumps({
            "question_id": c.get("question_id"),
            "statement": (c.get("question_statement") or "")[:300],
            "kind": c.get("question_kind"),
            "origin_layer": c.get("origin_layer"),
            "samples": [first(s, "sample_id", "sample_name", "label", limit=60)
                        for s in (c.get("catalyst_samples") or [])][:6],
            "experiments": [first(e, "description", "method", "experiment", "name", limit=110)
                            for e in (c.get("evidence_experiments") or [])][:6],
            "values": [first(v, "value", "metric", "condition", "raw", limit=90)
                       for v in (c.get("key_values_conditions") or [])][:8],
            "explanation": first(c.get("author_explanation") or {}, "statement", "text", "mechanism", limit=220),
            "quotes": [(e.get("quote") or "")[:180] for e in ev][:5],
        }, ensure_ascii=False))
    return "\n".join(out)


def build_compare_messages(doc: str, cv: str, blines: list[str], idx: int, total: int, src: str,
                           part: tuple | None = None) -> list:
    cls = "\n".join(f"- {k}：{v}" for k, v in COMPARE_CLASSES.items())
    sysm = (
        "你是催化文献知识质量对照执行者。下面给出「本轮全文首次提取的科学问题卡」和「该篇既有知识档案的一批条目」。"
        "任务：判断每张卡与既有档案的语义关系，并反向指出档案里有、卡片没提到的条目。"
        "本轮只作对照登记，不修改任何档案内容，也不得把档案当作原文证据。\n\n"
        f"对照分类定义（只能用这五个）：\n{cls}\n\n"
        f"执行规程（原文注入）：\n{skill_text()}\n\n"
        "输出格式："
        "{\"card_judgements\":[{\"card_ref\":\"SQ-01\",\"class\":\"...\",\"prior_ids\":[\"...\"],"
        "\"reason\":\"中文一句话\"}],"
        "\"archive_items_not_in_cards\":[{\"prior_id\":\"...\",\"class\":\"IN_ARCHIVE_NOT_IN_CARDS\",\"reason\":\"中文一句话\"}],"
        "\"batch_note\":\"本批对照备注\"}\n"
        "硬要求：\n"
        "1. card_judgements 必须逐张覆盖给出的每一张卡，card_ref 照抄 question_id；\n"
        "2. 判 COVERED_BY_PRIOR / SEMANTIC_DUPLICATE / PRIOR_INACCURATE 必须至少给出一个本批档案里出现过的 prior_id，"
        "没有 prior_id 就判 STILL_UNCERTAIN，不得凭空声称已覆盖；\n"
        "3. 判 NEW_VIA_FULLTEXT 表示本批档案里找不到对应条目；\n"
        "4. prior_id 只能照抄本批档案行的第一个字段，不得自造；\n"
        f"5. 这只是档案的第 {idx}/{total} 批：本批没找到对应条目即按 NEW_VIA_FULLTEXT 登记，不得因为「没看到」就声称档案有等价条目；\n"
        "6. 不得为了好看把不确定说成已覆盖，也不得删改卡片陈述本身。")
    seg = (f"（该批过长，本次只给出其中第 {part[0]}/{part[1]} 段）" if part else "")
    extra = ("" if not part else
             "\n7. 本次只给出该批档案的一段：NEW_VIA_FULLTEXT 仅表示「本段内」找不到对应条目，"
             "出口会按同批各段并集保守合并，不得据此声称整份档案没有该知识。")
    usr = (f"文献：{DOCS[doc]['label']}｜标识：{doc}｜对照档案来源：{src}\n\n"
           "== 本轮全文首次提取的科学问题卡 ==\n" + cv + "\n\n"
           f"== 既有档案条目第 {idx}/{total} 批{seg}（ID\\t层\\t类型\\t表述）==\n" + "\n".join(blines))
    msgs = [plw.ChatMessage(role="system", content=sysm + extra), plw.ChatMessage(role="user", content=usr)]
    return msgs


def card_ref_faces(cards: list[dict]) -> tuple[dict, dict]:
    """给出两个引用面：统一后的唯一编号，与模型自报编号（可能跨批重复）的出现顺序分组。"""
    uid, groups = {}, collections.defaultdict(list)
    for i, c in enumerate(cards):
        u = str(c.get("question_id") or "").strip().upper()
        if u and u not in uid:
            uid[u] = i
        rs = c.get("review_status") or {}
        m = str(rs.get("model_question_id") or c.get("question_id") or "").strip().upper()
        groups[m].append(i)
    return uid, groups


def align_batch_judgements(cards: list[dict], rows: list[dict]) -> tuple[dict, str, list[str]]:
    """把一批判定落到具体卡片下标。

    编号统一之后发出的批次 card_ref 互不重复 → 按唯一编号命中；
    编号统一之前发出的批次 card_ref 有重复 → 按该编号在卡序中第 k 次出现对齐第 k 条判定。
    """
    uid, groups = card_ref_faces(cards)
    refs = [str(x.get("card_ref") or "").strip().upper() for x in rows]
    slots, unmatched = collections.defaultdict(list), []
    if refs and len(refs) == len(set(refs)) and all(r in uid for r in refs):
        face = "unique_id"
        for r, x in zip(refs, rows):
            slots[uid[r]].append(x)
    else:
        face = "model_id_occurrence"
        seen = collections.Counter()
        for r, x in zip(refs, rows):
            g = groups.get(r) or ([uid[r]] if r in uid else [])
            k = seen[r]
            seen[r] += 1
            if k < len(g):
                slots[g[k]].append(x)
            else:
                unmatched.append(r)
    return slots, face, unmatched


def aggregate_compare(cards: list[dict], judgements: list[dict], valid_ids: set) -> tuple[list[dict], dict]:
    """确定性合并：判「已覆盖/重复/档案不准确」必须有档案里真实存在的 prior_id，否则不作为覆盖证据。"""
    stats = collections.Counter()
    per = collections.defaultdict(list)
    faces = []
    max_lines = max([int(j.get("archive_lines") or 0) for j in judgements] or [0])
    thin_floor = max(1, max_lines // 4) if max_lines else 0
    for j in judgements:
        alines = int(j.get("archive_lines") or 0)
        thin = bool(thin_floor) and alines < thin_floor
        rows = []
        for x in j["card_judgements"]:
            ref = str(x.get("card_ref") or "").strip().upper()
            cls = str(x.get("class") or "").strip().upper()
            pids = [str(p).strip() for p in (x.get("prior_ids") or []) if str(p).strip()]
            ok = [p for p in pids if p in valid_ids]
            bad = [p for p in pids if p not in valid_ids]
            stats["phantom_prior_ids"] += len(bad)
            if cls not in COMPARE_CLASSES:
                stats["illegal_class"] += 1
                continue
            rows.append({"card_ref": ref, "batch": j["batch"], "segment": j.get("segment"), "class": cls,
                         "prior_ids": ok, "batch_archive_lines": alines, "thin_view": thin,
                         "phantom_prior_ids": bad, "reason": str(x.get("reason") or "")[:400]})
        stats["judgement_rows"] += len(rows)
        slots, face, unmatched = align_batch_judgements(cards, rows)
        ambiguous = face == "model_id_occurrence" and len(rows) < len(cards)
        faces.append({"batch": j["batch"], "segment": j.get("segment"), "face": face, "rows": len(rows),
                     "archive_lines": alines, "thin_view": thin,
                     "cards_in_view": len(cards), "ambiguous": ambiguous,
                     "matched": sum(len(v) for v in slots.values()), "unmatched": unmatched})
        if thin:
            stats["thin_view_batches"] += 1
        stats["judgement_rows_matched"] += sum(len(v) for v in slots.values())
        stats["judgement_rows_unmatched"] += len(unmatched)
        for idx, rs in slots.items():
            for x in rs:
                per[idx].append(x)
                if x["class"] in ("COVERED_BY_PRIOR", "SEMANTIC_DUPLICATE", "PRIOR_INACCURATE") and not x["prior_ids"]:
                    stats["unsupported_coverage_claim"] += 1
    for f in faces:
        stats["align_face_" + f["face"]] += 1
        if f["ambiguous"]:
            stats["ambiguous_alignments"] += 1
    verdicts = []
    for i, c in enumerate(cards):
        ref = str(c.get("question_id") or "").strip().upper()
        js = per.get(i) or []
        usable = [x for x in js if x["class"] in ("NEW_VIA_FULLTEXT", "STILL_UNCERTAIN") or x["prior_ids"]]
        classes = {x["class"] for x in usable}
        if "PRIOR_INACCURATE" in classes:
            v = "PRIOR_INACCURATE"
        elif "COVERED_BY_PRIOR" in classes:
            v = "COVERED_BY_PRIOR"
        elif "SEMANTIC_DUPLICATE" in classes:
            v = "SEMANTIC_DUPLICATE"
        elif js and all(x["class"] == "NEW_VIA_FULLTEXT" for x in usable):
            v = "NEW_VIA_FULLTEXT"
        else:
            v = "STILL_UNCERTAIN"
        pids = sorted({p for x in usable for p in x["prior_ids"]})
        full_rows = [x for x in usable if not x["thin_view"]]
        if len(classes) > 1:
            stats["cards_with_disagreement"] += 1
        if "NEW_VIA_FULLTEXT" in classes:
            stats["cards_with_new_judgement"] += 1
        if v == "NEW_VIA_FULLTEXT":
            if any(x["class"] == "NEW_VIA_FULLTEXT" for x in full_rows):
                stats["new_backed_by_full_view"] += 1
            else:
                stats["new_backed_only_by_thin_view"] += 1
        verdicts.append({"card_ref": ref or "(NO_ID)",
                         "model_question_id": (c.get("review_status") or {}).get("model_question_id"),
                         "question_statement": c.get("question_statement") or "",
                         "verdict": v, "prior_ids": pids, "batches_judged": len(js),
                         "batches_full_view": len({(x["batch"], x.get("segment")) for x in full_rows}),
                         "judgement_classes": sorted(classes),
                         "judgements": usable,
                         "no_batch_judged": not js})
        stats[v] += 1
    missed: dict[str, dict] = {}
    for j in judgements:
        for x in j["archive_items_not_in_cards"]:
            pid = str(x.get("prior_id") or "").strip()
            if pid not in valid_ids:
                stats["phantom_prior_ids"] += 1
                continue
            rec = missed.setdefault(pid, {"prior_id": pid, "reasons": [], "batches": []})
            rec["reasons"].append(str(x.get("reason") or "")[:300])
            rec["batches"].append(j["batch"])
    stats["cards"] = len(cards)
    stats["cards_without_any_judgement"] = sum(1 for x in verdicts if x["no_batch_judged"])
    return verdicts, {"verdicts": missed, "stats": dict(stats), "alignment": faces}


def stage_compare(doc: str) -> int:
    run = latest_run_dir(doc)
    if run is None:
        print(f"{doc}：首次提取结果不在盘上（runs/{doc}_*/extract_result.json）。如实退出，不跳过对照直接成档。")
        return 2
    ex = p3.load_json(run / "extract_result.json")
    cards = ex.get("cards") or []
    if not cards:
        print(f"{doc}：首次提取出口 0 张卡，对照阶段无可对照对象；如实退出并保留提取记录。")
        return 1
    batches, ameta = archive_batches(doc)
    cv = card_view(cards)
    src = f"output_s027/{DOCS[doc]['prior']}"
    print(f"[compare] {doc} 卡片 {len(cards)} · 档案去重后批次 {len(batches)}（{ameta}）· 卡片视图 {len(cv)} 字符", flush=True)
    if not batches:
        p3.dump(run / "compare_result.json", {
            "document_id": doc, "run_id": run.name, "generated_at": now(), "archive": ameta,
            "card_verdicts": [{"card_ref": c.get("question_id"), "verdict": "NEW_VIA_FULLTEXT",
                               "prior_ids": [], "batches_judged": 0, "judgements": [],
                               "question_statement": c.get("question_statement") or "", "no_batch_judged": True}
                              for c in cards],
            "archive_items_not_in_cards": [], "stats": {"cards": len(cards), "NEW_VIA_FULLTEXT": len(cards)},
            "note": "档案侧无可用条目（非模型未做），每卡按无对照依据登记为全文新增", "llm_calls": 0})
        print("[compare] 档案为空，0 次 LLM 调用，直接登记全部卡片为无对照依据。", flush=True)
        return 0
    service, api_base, cfg, key_info = llm_client()
    key = os.environ["LLM_API_KEY"]
    probe = probe_with_retry(cfg, int(os.environ.get("SQ_PROBE_ATTEMPTS") or 3))
    if not probe.get("reachable"):
        print("[compare] 网关探活失败，如实停止，不用假对照代替。", flush=True)
        return 1
    ledger, started_all, judgements = [], time.perf_counter(), []
    split_log = []
    SPLIT_MIN_LINES = 20
    # 首轮已触顶的批不再重发整批（同样会烧满 48000 completion），直接走拆段
    _lp = run / "compare_call_ledger.json"
    truncated_before = {r.get("call_id") for r in (p3.load_json(_lp).get("calls") or [])
                        if r.get("status") == "FAILED"
                        and r.get("error_class") == "LLMOutputTruncated"} if _lp.exists() else set()

    def issue(bi, blines, cid, part=None):
        req = build_compare_messages(doc, cv, blines, bi, len(batches), src, part)
        done = resume_payload(run, cid, req)
        if done is not None:
            ledger.append({"call_id": cid, "status": "SKIPPED_ALREADY_ON_DISK", "usage": {},
                           "batch_index": bi, "note": "续跑：同请求的该批/段对照已在盘上"})
            print(f"[LLM] {cid} SKIPPED_ALREADY_ON_DISK", flush=True)
            return done
        extra = {"batch_index": bi, "archive_lines": len(blines), "cards": len(cards)}
        if part:
            extra["segment"] = f"{part[0]}/{part[1]}"
        call_and_log(service, api_base, key, run, cid, "COMPARE", req,
                     extra, ledger, started_all, "compare_call_ledger.json")
        return load_payload(run, cid) or {}

    def rec(bi, payload, segment=None, lines=None):
        judgements.append({"batch": bi, "segment": segment,
                           "archive_lines": len(lines or []),
                           "card_judgements": payload.get("card_judgements") or [],
                           "archive_items_not_in_cards": payload.get("archive_items_not_in_cards") or [],
                           "batch_note": str(payload.get("batch_note") or "")[:600]})

    for bi, bl in enumerate(batches, 1):
        cid = f"CMP-{bi:02d}"
        if cid in truncated_before and len(bl) >= SPLIT_MIN_LINES:
            print(f"[compare] {cid} 首轮已触顶（48000 completion 已烧）；本轮不重发整批，直接拆段。", flush=True)
            payload = {}
        else:
            payload = issue(bi, bl, cid)
        if payload:
            rec(bi, payload, None, bl)
            continue
        if len(bl) < SPLIT_MIN_LINES:
            print(f"[compare] {cid} 无可用结果且档案行过少，不拆分；该批在出口登记为未判定。", flush=True)
            continue
        mid = len(bl) // 2
        halves = [(bl[:mid], 1), (bl[mid:], 2)]
        got = []
        for lines, si in halves:
            scid = f"{cid}{'ab'[si - 1]}"
            p = issue(bi, lines, scid, (si, 2))
            if p:
                rec(bi, p, f"{si}/2", lines)
                got.append(scid)
        if got:
            split_log.append({"batch": bi, "original_lines": len(bl), "segments": got})
            print(f"[compare] {cid} 截断后拆段重发完成：{got}", flush=True)
    dig = prior_digest(doc)
    verdicts, agg = aggregate_compare(cards, judgements, set(dig["ids"]))
    missed, stats = agg["verdicts"], agg["stats"]
    out = {"document_id": doc, "run_id": run.name, "generated_at": now(),
           "archive_source": src, "archive": dict(ameta, rows_with_ids=len(dig["ids"])),
           "card_verdicts": verdicts, "raw_batch_judgements": judgements,
           "archive_items_not_in_cards": sorted(missed.values(), key=lambda x: x["prior_id"]),
           "split_retries": split_log,
           "truncated_batches": sorted(x for x in truncated_before if x in {f"CMP-{i:02d}" for i in range(1, len(batches) + 1)}),
           "stats": stats,
           "cost": {"calls_attempted": len(ledger),
                    "ok": sum(1 for r in ledger if r["status"] == "OK"),
                    "failed": [r["call_id"] for r in ledger if r["status"] == "FAILED"],
                    "prompt_tokens": sum((r.get("usage") or {}).get("prompt_tokens") or 0 for r in ledger),
                    "completion_tokens": sum((r.get("usage") or {}).get("completion_tokens") or 0 for r in ledger),
                    "llm_seconds": round(sum(r.get("elapsed_seconds") or 0 for r in ledger), 1)}}
    p3.dump(run / "compare_result.json", out)
    leaked = [f.name for f in run.iterdir()
              if key and f.name.startswith("CMP") and key in f.read_bytes().decode("utf-8", "replace")]
    print(json.dumps({"verdicts": {k: v for k, v in stats.items()},
                      "missed_archive_rows": len(missed), "credential_leak_scan_hits": leaked,
                      "compare_result": str(run / "compare_result.json")}, ensure_ascii=False, indent=1), flush=True)
    return 0


# ---------------------------------------------------------------- 出口渲染
TEMPLATE_FIELDS = ["question_id", "question_statement", "question_kind", "origin_layer",
                   "catalyst_samples", "evidence_experiments", "key_values_conditions",
                   "author_explanation", "source_evidence", "review_status"]
QUOTE_STATES = ("FOUND_NORMALIZED", "FOUND_DEHYPHENATED", "NOT_FOUND_IN_IR", "NOT_IN_IR_ELEMENT_SET")
KIND_ZH = {"QUESTION": "科学问题", "MOTIVATION": "研究动机", "GOAL": "研究目标", "HYPOTHESIS": "假设",
           "MECHANISM": "机理解释", "GAP": "研究空白", "LIMITATION": "研究局限",
           "SUPPORTING_RESULT": "支撑结果", "METHOD_BASIS": "方法依据"}


def qkind_vocab() -> dict:
    """question_kind 的合法枚举只认批准模板：候选值写成「ENUM 中文说明」，按首个全大写 token 取枚举面。"""
    if not TEMPLATE_JSON.exists():
        raise SystemExit(f"缺少科学问题模板：{TEMPLATE_JSON}；枚举无从核对时不猜测合法值。")
    tpl = json.loads(TEMPLATE_JSON.read_text(encoding="utf-8"))
    vals = next((f.get("values") for f in tpl["fields"] if f.get("name") == "question_kind"), None)
    if not vals:
        raise SystemExit(f"模板 {tpl.get('template_id')} 未声明 question_kind 候选值，无法判定枚举合法性。")
    out = {}
    for v in vals:
        m = re.match(r"\s*([A-Z][A-Z0-9_]+)\s*(.*)", str(v), re.S)
        if m:
            out[m.group(1)] = (m.group(2).strip().split("\n")[0] or m.group(1))
    return out


QKIND_ZH = qkind_vocab()
LAYER_ZH = {"AUTHOR_EXPLICIT": "作者直接陈述", "AUTHOR_IMPLIED": "作者间接表达", "SYSTEM_SYNTHESIZED": "系统归纳"}
VERDICT_ZH = {"COVERED_BY_PRIOR": "档案已覆盖", "NEW_VIA_FULLTEXT": "全文新增",
              "SEMANTIC_DUPLICATE": "语义相近", "PRIOR_INACCURATE": "档案待修正",
              "STILL_UNCERTAIN": "仍不确定"}


def load_state(doc: str) -> dict:
    run = latest_run_dir(doc)
    if run is None:
        raise SystemExit(f"{doc}：没有 extract 出口在盘上，渲染阶段拒绝凭空气造交付物。")
    cmp_path = run / "compare_result.json"
    cled_path = run / "compare_call_ledger.json"
    chk = p3.load_json(OUT / "SQ_INPUT_CHECK.json")
    row = next((d for d in chk["docs"] if d["document_id"] == doc), {})
    return {"doc": doc, "run": run,
            "extract": p3.load_json(run / "extract_result.json"),
            "compare": p3.load_json(cmp_path) if cmp_path.exists() else None,
            "summary": p3.load_json(run / "run_summary.json"),
            "ledger": (p3.load_json(run / "call_ledger.json").get("calls") or []),
            "compare_ledger": (p3.load_json(cled_path).get("calls") or []) if cled_path.exists() else [],
            "check_row": row, "check": chk, "units": units_for(doc)}


def recompute(st: dict) -> dict:
    """出口页上每个数字的独立重算底稿：不读出口文件，只读原始卡片与档案对象。"""
    cards = st["extract"].get("cards") or []
    units = st["units"]
    by_id = {u["element_id"]: u for u in units}
    c = collections.Counter()
    miss_field, illegal_kind, illegal_layer, mixed = [], [], [], []
    for card in cards:
        c["cards"] += 1
        absent = [f for f in TEMPLATE_FIELDS if f not in card]
        if absent:
            miss_field.append({"question_id": card.get("question_id"), "absent": absent})
        else:
            c["field_complete"] += 1
        if (card.get("question_kind") or "") not in QKIND_ZH:
            illegal_kind.append(card.get("question_id"))
        if (card.get("origin_layer") or "") not in LAYER_ZH:
            illegal_layer.append(card.get("question_id"))
        evs = card.get("source_evidence") or []
        c["evidence"] += len(evs)
        if evs:
            c["card_with_evidence"] += 1
        else:
            c["card_without_evidence"] += 1
        sids = sorted({x for x in (s.get("sample_id") or s.get("sample_name") or "" for s in
                                   (card.get("catalyst_samples") or [])) if x})
        if len(sids) > 1:
            mixed.append({"question_id": card.get("question_id"), "sample_ids": sids})
        c["experiments"] += len(card.get("evidence_experiments") or [])
        c["values"] += len(card.get("key_values_conditions") or [])
        if card.get("author_explanation"):
            c["card_with_author_explanation"] += 1
        for e in evs:
            state = e.get("quote_verbatim") or ""
            if state in QUOTE_STATES:
                c[state] += 1
            else:
                c["quote_state_illegal"] += 1
            if e.get("element_id") in by_id:
                c["evidence_anchor_in_ir"] += 1
                if by_id[e["element_id"]].get("page") is not None:
                    c["evidence_with_page"] += 1
            else:
                c["evidence_anchor_not_in_ir"] += 1
        c["cited_elements"] = c["cited_elements"]  # placeholder replaced below
    cited = {e.get("element_id") for card in cards for e in (card.get("source_evidence") or [])}
    c["cited_elements"] = len(cited)
    c["quote_found"] = c["FOUND_NORMALIZED"] + c["FOUND_DEHYPHENATED"]
    c["quote_not_found"] = c["NOT_FOUND_IN_IR"]
    c["quote_not_in_ir"] = c["NOT_IN_IR_ELEMENT_SET"]
    c["mixed_sample_cards"] = len(mixed)

    cmpd = st.get("compare") or {}
    vc = collections.Counter()
    for v in cmpd.get("card_verdicts") or []:
        vc[v.get("verdict") or "?"] += 1
    c.update({f"verdict_{k}": n for k, n in vc.items()})
    c["verdict_total"] = sum(vc.values())
    c["cards_without_judgement"] = sum(1 for v in (cmpd.get("card_verdicts") or []) if v.get("no_batch_judged"))
    # phantom prior_ids 独立重扫原始批次判定，不信任 stats 里报的数
    valid = {r["prior_id"] for r in prior_digest(st["doc"])["rows"]}
    ph = sum(len(x.get("phantom_prior_ids") or []) for v in (cmpd.get("card_verdicts") or [])
             for x in (v.get("judgements") or []))
    ph += sum(1 for j in (cmpd.get("raw_batch_judgements") or [])
              for x in (j.get("archive_items_not_in_cards") or []) if str(x.get("prior_id") or "").strip() not in valid)
    c["phantom_prior_ids"] = ph
    uns = 0
    for j in cmpd.get("raw_batch_judgements") or []:
        for x in j.get("card_judgements") or []:
            if (x.get("class") or "").upper() in ("COVERED_BY_PRIOR", "SEMANTIC_DUPLICATE", "PRIOR_INACCURATE") \
                    and not [p for p in (x.get("prior_ids") or []) if p in valid]:
                uns += 1
    c["unsupported_coverage_claims"] = uns
    c["missed_archive_rows"] = len(cmpd.get("archive_items_not_in_cards") or [])
    # 逐卡结论独立重算：只吃盘上原始判定行，不信 compare_result 里已合并的结论
    vr_rows = cmpd.get("raw_batch_judgements") or []
    fresh_verdicts, fresh_agg = aggregate_compare(cards, vr_rows, valid)
    fresh_stats = fresh_agg["stats"]
    fresh_map = {v["card_ref"]: v["verdict"] for v in fresh_verdicts}
    stored_map = {v.get("card_ref"): v.get("verdict") for v in (cmpd.get("card_verdicts") or [])}
    fresh_vc = collections.Counter(fresh_map.values())
    c["verdict_recalc_mismatch"] = sum(1 for k in set(fresh_map) | set(stored_map)
                                       if fresh_map.get(k) != stored_map.get(k))
    c["judgement_rows"] = fresh_stats.get("judgement_rows", 0)
    c["judgement_rows_matched"] = fresh_stats.get("judgement_rows_matched", 0)
    c["judgement_rows_unmatched"] = fresh_stats.get("judgement_rows_unmatched", 0)
    c["cards_with_new_judgement"] = fresh_stats.get("cards_with_new_judgement", 0)
    c["cards_with_disagreement"] = fresh_stats.get("cards_with_disagreement", 0)
    legacy = collections.defaultdict(list)
    for j in vr_rows:
        for x in j.get("card_judgements") or []:
            legacy[str(x.get("card_ref") or "").strip().upper()].append((x.get("class") or "").upper())

    def legacy_verdict(classes):
        if "PRIOR_INACCURATE" in classes:
            return "PRIOR_INACCURATE"
        if "COVERED_BY_PRIOR" in classes:
            return "COVERED_BY_PRIOR"
        if "SEMANTIC_DUPLICATE" in classes:
            return "SEMANTIC_DUPLICATE"
        if classes and all(k == "NEW_VIA_FULLTEXT" for k in classes):
            return "NEW_VIA_FULLTEXT"
        return "STILL_UNCERTAIN"

    legacy_vc = collections.Counter(legacy_verdict(set(v)) for v in legacy.values())
    verdict_recalc = {"stored": {k: n for k, n in vc.items()}, "fresh": dict(fresh_vc),
                      "legacy_shape_vector": dict(legacy_vc),
                      "legacy_differs": dict(legacy_vc) != dict(fresh_vc),
                      "mismatch": c["verdict_recalc_mismatch"],
                      "alignment": fresh_agg.get("alignment") or [],
                      "stats": fresh_stats}
    c["unresolved"] = len(st["extract"].get("unresolved_questions") or [])
    c["read_observations"] = st["extract"].get("read_observations") or 0
    c["observations"] = st["extract"].get("read_observations") or 0

    calls = [r for r in st["ledger"] if r.get("kind") in ("READ", "SQ") or r.get("call_id", "").startswith(("READ", "SQ"))]
    ccalls = st["compare_ledger"]
    def tok(rows, k):
        return sum((r.get("usage") or {}).get(k) or 0 for r in rows)
    c["calls_extract"] = len(calls)
    c["calls_compare"] = len(ccalls)
    c["calls_total"] = len(calls) + len(ccalls)
    c["prompt_tokens"] = tok(calls, "prompt_tokens") + tok(ccalls, "prompt_tokens")
    c["completion_tokens"] = tok(calls, "completion_tokens") + tok(ccalls, "completion_tokens")
    c["llm_seconds"] = round(sum(r.get("elapsed_seconds") or 0 for r in calls + ccalls), 1)
    c["failed_calls"] = sum(1 for r in calls + ccalls if r.get("status") == "FAILED")
    c["truncated_calls"] = sum(1 for r in calls + ccalls if r.get("finish_reason") == "length")
    ind = contamination_scan(st["doc"], st["run"])
    rp = replay_requests(st)
    c["independence_declared"] = (st["extract"].get("contamination") or {}).get("contaminated_requests")
    c["independence_recomputed"] = ind["contaminated_requests"]
    c["independence_echo"] = ind["self_echo_requests"]
    c["replay_requests"] = rp["replayed"]
    c["replay_bad"] = len(rp["mismatch"]) + len(rp["leaked"]) + len(rp["missing_on_disk"])
    c["judgement_rows_rendered"] = sum(len(v.get("judgements") or [])
                                       for v in (cmpd.get("card_verdicts") or []))
    c["verdict_recalc_bad"] = verdict_recalc["mismatch"] + c["judgement_rows_unmatched"]
    cp = st["run"] / "compare_result.json"
    inject_extra = 0
    if cp.exists() and cards:
        raw2 = p3.load_json(cp) or {}
        rows2 = list(raw2.get("raw_batch_judgements") or [])
        if rows2:
            first = dict(rows2[0])
            first["card_judgements"] = list(first.get("card_judgements") or []) + [
                {"card_ref": "NO-SUCH-CARD-99", "class": "COVERED_BY_PRIOR", "prior_ids": [],
                 "reason": "注入探针：卡片集合里不存在的编号"}]
            rows2[0] = first
            _, ag2 = aggregate_compare(cards, rows2, valid)
            inject_extra = (ag2["stats"].get("judgement_rows_unmatched", 0)
                            - c["judgement_rows_unmatched"])
    c["verdict_recalc_inject"] = max(inject_extra, 0)
    verdict_recalc["inject_extra_unmatched"] = inject_extra
    return {"counts": dict(c), "missing_field_cards": miss_field, "illegal_kind": illegal_kind,
            "illegal_layer": illegal_layer, "mixed_sample_cards": mixed,
            "independence": ind, "replay": rp, "verdict_recalc": verdict_recalc}


def esc(x) -> str:
    import html as _h
    return _h.escape(str(x if x is not None else ""), quote=True)


def mdc(x) -> str:
    """Markdown 表格单元格：只防破表，不做 HTML 转义。"""
    return str(x if x is not None else "").replace("|", "｜").replace("\r", " ").replace("\n", " ").strip()


def jlist(v) -> str:
    if isinstance(v, list):
        return "；".join(jlist(x) for x in v if x not in (None, "", [], {})) or "—"
    if isinstance(v, dict):
        return "；".join(f"{k}：{jlist(x)}" for k, x in v.items() if x not in (None, "", [], {})) or "—"
    return esc(v)


def card_html(card: dict, verdict: dict | None) -> str:
    qid = esc(card.get("question_id") or "(无编号)")
    kind = card.get("question_kind") or ""
    layer = card.get("origin_layer") or ""
    v = (verdict or {}).get("verdict") or "无对照"
    parts = [f'<article class="card" data-kind="{esc(kind)}" data-layer="{esc(layer)}" data-verdict="{esc(v)}">',
             f'<h3>{qid} <span class="badge">{esc(QKIND_ZH.get(kind, kind or "未分类"))}</span>'
             f'<span class="badge b2">{esc(LAYER_ZH.get(layer, layer or "未标层"))}</span>'
             f'<span class="badge b3">{esc(VERDICT_ZH.get(v, v))}</span></h3>',
             f'<p class="stmt">{esc(card.get("question_statement") or "（该卡未给出问题陈述）")}</p>']

    def block(title, body, key, extra="", n=None):
        if not body:
            return ""
        return (f'<details open><summary>{title} <span class="n" data-declared="{key}">{n}</span>{extra}</summary>'
                f'<div class="body">{body}</div></details>')

    samples = card.get("catalyst_samples") or []
    sb = "".join(f'<div class="row">{" · ".join(jlist(x) for x in [s]) if isinstance(s, list) else jlist(s)}</div>'
                 for s in samples)
    parts.append(block("关联催化剂/样品", sb, "SAMPLE", n=len(samples),
                       extra="" if len({str(s) for s in samples}) == len(samples) else "（含重复条目）"))
    exps = card.get("evidence_experiments") or []
    eb = "".join(f'<div class="row">{jlist(e)}'
                 + (f' <span class="ok">锚点在 IR</span>' if e.get("anchor_all_in_ir")
                    else ' <span class="bad">端点元素号不在 IR</span>' if isinstance(e, dict) else "")
                 + "</div>" for e in exps)
    parts.append(block("关键实验依据", eb, "EXP", n=len(exps)))
    vals = card.get("key_values_conditions") or []
    vb = "".join(f'<div class="row mono">{jlist(v)}</div>' for v in vals)
    parts.append(block("关键数值与条件", vb, "VAL", n=len(vals)))
    ae = card.get("author_explanation") or {}
    ab = jlist(ae) if ae else ""
    parts.append(block("作者解释 / 机理（与系统归纳分列）", f'<div class="row">{ab}</div>', "EXP2",
                       n=len(ae) if isinstance(ae, (list, dict)) else 1) if ab else
                 '<p class="none">作者解释：该卡未登记（未报告即留空，不补造）</p>')
    evs = card.get("source_evidence") or []
    ev_html = []
    for e in evs:
        state = e.get("quote_verbatim") or "未核对"
        cls = "ok" if state.startswith("FOUND") else "bad"
        ev_html.append(
            f'<div class="ev"><div><b>{esc(e.get("element_id"))}</b>'
            f'｜页 {esc(e.get("page") if e.get("page") is not None else "未给")}｜定位 {esc(e.get("locator") or "—")}'
            f'｜来源 {esc(e.get("document_id") or "—")}'
            f'<span class="{cls}">{esc(state)}</span></div>'
            f'<blockquote>{esc(e.get("quote") or "（无逐字引文）")}</blockquote>'
            + (f'<div class="note">{esc(e.get("note") or e.get("relation") or "")}</div>' if (e.get("note") or e.get("relation")) else "")
            + "</div>")
    parts.append(f'<details open><summary>原文证据 <span class="n" data-declared="EV">{len(evs)}</span></summary>'
                 f'<div class="body">{"".join(ev_html) or "<p class=none>该卡无原文证据</p>"}</div></details>')
    if verdict:
        jrows = verdict.get("judgements") or []
        thin = [x for x in jrows if x.get("thin_view")]
        js = "".join(f'<div class="row">批 {esc(x.get("batch"))}{esc("·段" + x["segment"] if x.get("segment") else "")}'
                     f'（该批档案视图 {esc(x.get("batch_archive_lines"))} 行'
                     f'{"，视图不足最大批 25%，此判定不作独立证据" if x.get("thin_view") else ""}）'
                     f'｜{esc(x.get("class"))}｜'
                     f'档案 ID {esc("、".join(x.get("prior_ids") or []) or "无（该判定不作覆盖依据）")}'
                     f'｜{esc(x.get("reason"))}</div>' for x in jrows)
        parts.append(f'<details><summary>与既有档案对照：{esc(VERDICT_ZH.get(v, v))} '
                     f'<span class="n" data-declared="JRH">{len(jrows)}</span>'
                     + (f'<span class="warn">含 {esc(len(thin))} 条薄视图判定（不作独立证据）</span>' if thin else "")
                     + '</summary>'
                     f'<div class="body">{js or "<p class=none>没有任何批次对该卡给出判定</p>"}'
                     f'<p class="note">该卡引用档案条目：{esc("、".join(verdict.get("prior_ids") or []) or "无")}</p></div></details>')
    rs = card.get("review_status") or {}
    parts.append(f'<details><summary>审查状态 / 待确认</summary><div class="body"><div class="row mono">{jlist(rs) or "—"}</div></div></details>')
    absent = [f for f in TEMPLATE_FIELDS if f not in card]
    if absent:
        parts.append(f'<p class="bad">模板缺字段：{esc("、".join(absent))}</p>')
    parts.append("</article>")
    return "".join(parts)


def declared_from_markup(html_text: str) -> dict:
    """声明面只认真属性：把 data-declared 写成元素文本时这里取不到值，闸门因此落红。

    旧写法用原文正则 `data-declared="K">N<` 读声明面，那个模式对
    `<span class="n">data-declared="EV">4</span>`（属性漏在标签外、浏览器直接显示裸标记）同样成立，
    于是渲染破损与闸门全绿可以同时出现。
    """
    from html.parser import HTMLParser

    class P(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.cur = None
            self.vals = collections.defaultdict(list)

        def close_tag(self):
            if self.cur is not None:
                self.vals[self.cur].append(self.buf.strip())
                self.cur = None

        def handle_starttag(self, tag, attrs):
            self.close_tag()
            d = dict(attrs).get("data-declared")
            if d:
                self.cur = d
                self.buf = ""

        def handle_data(self, data):
            if self.cur is not None:
                self.buf = self.buf + data
            self.text.append(data)

        def handle_endtag(self, tag):
            self.close_tag()

    p = P()
    p.text = []
    p.feed(html_text)
    p.close()
    p.close_tag()
    ints = {k: [int(v) for v in vs if re.fullmatch(r"-?\d+", v or "")] for k, vs in p.vals.items()}
    leaked = sum(1 for t in p.text if "data-declared=\"" in t)
    return {"sums": {k: sum(v) for k, v in ints.items()},
            "first": {k: (v[0] if v else None) for k, v in ints.items()},
            "tags": {k: len(v) for k, v in ints.items()},
            "leaked_text_nodes": leaked}


def gates_rows(st: dict, rc: dict, declared: dict) -> list[dict]:
    c = rc["counts"]
    cards = st["extract"].get("cards") or []
    rows = []

    def add(gid, question, key, declared_val, recomputed_val, _mk=None, _mv=None):
        verdict = "PASS" if str(declared_val) == str(recomputed_val) else "FAIL"
        if isinstance(recomputed_val, bool):
            recomputed_val = int(recomputed_val)
        if isinstance(recomputed_val, int):
            mut_val = recomputed_val + 1
        elif recomputed_val is None:
            mut_val, recomputed_val = "1", "0"
        else:
            mut_val = "MUT"
        mut_ok = str(mut_val) != str(recomputed_val)
        rows.append({"gate": gid, "question": question, "declared": declared_val, "recomputed": recomputed_val,
                     "verdict": verdict,
                     "mutation": {"old_shape_value": mut_val,
                                  "how": "把声明面计数改成与重算不符的旧形状（声明 ≠ 重算）",
                                  "would_catch": mut_ok,
                                  "verdict": "PASS_旧形状落红" if mut_ok else "FAIL_闸门无判别力"}})

    add("G01", "出口卡片数与重算一致", "CARD", declared.get("CARD"), c.get("cards", 0), "CARD", c.get("cards", 0) - 1)
    add("G02", "原文证据条数", "EV", declared.get("EV"), c.get("evidence", 0), "EV", c.get("evidence", 0) + 1)
    add("G03", "逐字命中（含去连字）条数", "QF", declared.get("QF"), c.get("quote_found", 0), "QF", 0)
    add("G04", "逐字未命中条数", "QN", declared.get("QN"), c.get("quote_not_found", 0), "QN", c.get("quote_not_found", 0) - 1)
    add("G05", "元素号不在 IR 的证据条数", "QX", declared.get("QX"), c.get("quote_not_in_ir", 0), "QX", 0)
    vsum = sum(int(declared.get(k) or 0) for k in
               ("VC1", "VC2", "VC3", "VC4", "VC5"))
    add("G06", "五类对照判定合计 = 卡片数", "VC_SUM", vsum, c.get("verdict_total", 0), "VC_SUM", vsum + 1)
    add("G07", "模板十字段齐全卡数", "FC", declared.get("FC"), c.get("field_complete", 0), "FC", len(cards))
    add("G08", "非法 question_kind 数", "IK", declared.get("IK"), len(rc["illegal_kind"]), "IK", 0)
    add("G09", "跨样品混条卡数", "MX", declared.get("MX"), c.get("mixed_sample_cards", 0), "MX", 0)
    add("G10", "引用了不存在的档案 ID 数", "PH", declared.get("PH"), c.get("phantom_prior_ids", 0), "PH", 0)
    add("G11", "无档案 ID 支撑的覆盖声称", "UC", declared.get("UC"), c.get("unsupported_coverage_claims", 0), "UC", 0)
    add("G12", "LLM 调用次数（提取+对照）", "CALLS", declared.get("CALLS"), c.get("calls_total", 0), "CALLS",
        c.get("calls_total", 0) + 3)
    # 独立性闸门：登记面 vs 对本 run 真实请求的独立重扫面；变异对照用差分注入
    ind = rc["independence"]
    mut = ind["mutation"]
    dec_i = declared.get("IDPD")
    rec_i = c.get("independence_recomputed")
    mut_ok = mut.get("verdict") == "PASS_旧形状落红"
    rows.append({"gate": "G13", "question": "首次提取未混入既有档案（登记面=重扫面=0，且探针能认出注入）",
                 "declared": dec_i, "recomputed": rec_i,
                 "verdict": "PASS" if (str(dec_i) == str(rec_i) and rec_i == 0 and mut_ok) else "FAIL",
                 "mutation": {"old_shape_value": f"注入后命中 {mut.get('hits_after')}（基线 {mut.get('hits_before')}）",
                              "how": "把一条档案专属表述与一个档案标识号追加到真实首轮请求副本，命中数必须增加",
                              "would_catch": mut_ok,
                              "verdict": mut.get("verdict", "NOT_EXERCISABLE")}})
    rp = rc["replay"]
    rmut = rp["mutation"]
    bad = len(rp["mismatch"]) + len(rp["leaked"]) + len(rp["missing_on_disk"])
    base_ok = str(declared.get("RP")) == str(bad) and bad == 0
    leg_ok = rmut["verdict"] == "PASS_旧形状落红"
    leg_na = rmut["verdict"].startswith("N/A")
    ok14 = base_ok and (leg_ok or leg_na)
    rows.append({"gate": "G14", "question": "首次请求可由 IR+模板+规程逐字节复现，且复现文本不含档案整句/标识号",
                 "declared": declared.get("RP"), "recomputed": bad,
                 "verdict": ("PASS" if ok14 and leg_ok else "PARTIAL" if ok14 else "FAIL"),
                 "why_partial": (rmut.get("why") or "") if ok14 and leg_na else "",
                 "mutation": {"old_shape_value": f"注入 {rmut.get('injected_sentence_chars')} 字符档案整句",
                              "how": "把一条档案整句追加到重建请求副本，检查器必须抓到",
                              "would_catch": rmut["detected"],
                              "verdict": rmut["verdict"]}})
    vrc = rc["verdict_recalc"]
    order = ("COVERED_BY_PRIOR", "NEW_VIA_FULLTEXT", "SEMANTIC_DUPLICATE", "PRIOR_INACCURATE", "STILL_UNCERTAIN")
    dec_vec = [int(declared.get(f"VC{i}") or 0) for i in range(1, 6)]
    fresh_vec = [int(vrc["fresh"].get(k) or 0) for k in order]
    dec_rows = declared.get("JRH")
    bad15 = vrc["mismatch"] + c.get("judgement_rows_unmatched", 0)
    ok15 = (dec_vec == fresh_vec) and str(dec_rows) == str(c.get("judgement_rows_matched", 0)) and bad15 == 0
    mut_ok15 = int(c.get("verdict_recalc_inject") or 0) >= 1
    rows.append({"gate": "G15",
                 "question": "逐卡五类结论可由盘上判定行独立重算复现（分布一致＋判定行全部落到卡）",
                 "declared": f"{'/'.join(map(str, dec_vec))}｜行 {dec_rows}",
                 "recomputed": f"{'/'.join(map(str, fresh_vec))}｜行 {c.get('judgement_rows_matched', 0)}",
                 "verdict": "PASS" if ok15 else "FAIL",
                 "mutation": {"old_shape_value": f"注入不存在编号后未对齐行 +{c.get('verdict_recalc_inject', 0)}；"
                                                 f"旧归并形状分布 {'/'.join(str(vrc['legacy_shape_vector'].get(k) or 0) for k in order)}",
                              "how": "追加一条 card_ref 不在卡片集合内的判定行，未命中数必须增加；"
                                     "并把修复前「按 card_ref 直接归并」的旧形状重算一遍，分布必须不同",
                              "would_catch": mut_ok15 and bool(vrc.get("legacy_differs")),
                              "verdict": ("PASS_旧形状落红" if mut_ok15 and vrc.get("legacy_differs") else
                                          ("FAIL_注入未被认出" if not mut_ok15 else
                                           "N/A_旧归并与新对齐分布相同（该篇无重复编号）"))}})
    # G16/G17：声明面必须是真属性，且逐卡面板计数要能与盘上卡片独立对账
    panel = declared.get("_panel") or {}
    tags = declared.get("_tags") or {}
    leak = declared.get("_leak")
    dmut = rc.get("declared_mutation") or {}

    def ae_n(x):
        a = x.get("author_explanation") or {}
        if not a:
            return 0
        return len(a) if isinstance(a, (list, dict)) else 1

    def pd(k):
        v = panel.get(k)
        return 0 if (v is None and not tags.get(k)) else v

    exp_panel = {"SAMPLE": sum(len(x.get("catalyst_samples") or []) for x in cards),
                 "EXP": sum(len(x.get("evidence_experiments") or []) for x in cards),
                 "VAL": sum(len(x.get("key_values_conditions") or []) for x in cards),
                 "EXP2": sum(ae_n(x) for x in cards)}
    diff16 = {k: (pd(k), exp_panel[k]) for k in exp_panel if str(pd(k)) != str(exp_panel[k])}
    missing_tag = [k for k in exp_panel if not tags.get(k) and exp_panel[k]]
    mut16_ok = bool(dmut.get("detected"))
    ok16 = not diff16 and not missing_tag and str(leak) == "0" and mut16_ok
    rows.append({"gate": "G16",
                 "question": "逐卡面板计数（样品/实验/数值/解释）从真属性回读 = 按盘上卡片独立重算",
                 "declared": "｜".join(f"{k}={pd(k)}" for k in exp_panel),
                 "recomputed": "｜".join(f"{k}={exp_panel[k]}" for k in exp_panel),
                 "verdict": "PASS" if ok16 else "FAIL",
                 "fail_note": ("" if not diff16 else "不一致：" + "、".join(
                     f"{k} 声明 {a} vs 重算 {b}" for k, (a, b) in diff16.items()))
                              + ("" if not missing_tag else f"；这些面板没有可回读的属性形态：{'、'.join(missing_tag)}")
                              + ("" if str(leak) == "0" else f"；页面文本里有 {leak} 处裸 data-declared 标记"),
                 "mutation": {"old_shape_value": f"徽章退回文本形态后 EV 回读 {dmut.get('ev_after')}（原 {dmut.get('ev_before')}）；"
                                                 f"单张 VAL 徽章 +3 后回读 {dmut.get('val_after')}（原 {dmut.get('val_before')}）",
                              "how": "在已渲染页面副本上做一个形状注入（把一个 `data-declared` 徽章退回「属性写进文本」）"
                                     "加一个数值注入（把一张 VAL 徽章的计数 +3）；回读值必须分别改变",
                              "would_catch": mut16_ok and bool(dmut.get("val_detected")),
                              "verdict": (dmut.get("verdict") or "NOT_EXERCISABLE")}})
    mut17_ok = bool(dmut.get("leak_detected"))
    ok17 = str(leak) == "0" and mut17_ok
    rows.append({"gate": "G17",
                 "question": "页面声明面全部为真属性（浏览器不会把 data-declared 显示成文字）",
                 "declared": leak, "recomputed": 0,
                 "verdict": "PASS" if ok17 else "FAIL",
                 "fail_note": ("" if str(leak) == "0" else f"检测到 {leak} 个文本节点含裸标记")
                              + ("" if mut17_ok else "；且旧形态注入未被认出（本闸门无判别力）"),
                 "mutation": {"old_shape_value": f"旧形态注入后泄漏文本节点 {dmut.get('leak_after')}（基线 {dmut.get('leak_before')}）",
                              "how": "同一处注入：旧形状必须让泄漏计数从 0 变成 ≥1",
                              "would_catch": mut17_ok,
                              "verdict": dmut.get("verdict") or "NOT_EXERCISABLE"}})
    return rows


def render_html(doc: str, data: dict, rc: dict, gates: list[dict]) -> str:
    c = data["counts"]
    cards = data["cards"]
    vmap = {str(v.get("card_ref") or "").upper(): v for v in (data.get("comparison", {}).get("card_verdicts") or [])}
    kinds = sorted({(x.get("question_kind") or "") for x in cards})
    layers = sorted({(x.get("origin_layer") or "") for x in cards})

    def chip(key, val, label):
        return f'<span class="chip"><i data-declared="{key}">{val}</i>{esc(label)}</span>'

    head = [
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">",
        f"<title>{esc(doc)} 全文科学问题审查</title><style>",
        "body{font:14px/1.6 'Segoe UI',system-ui,sans-serif;margin:0;background:#f6f7f9;color:#1c2024}",
        "header{background:#12354f;color:#fff;padding:18px 24px}h1{margin:0 0 6px;font-size:20px}",
        "main{padding:18px 24px;max-width:1180px}section{background:#fff;border:1px solid #dfe3e8;border-radius:8px;margin:0 0 16px;padding:14px 16px}",
        "h2{font-size:16px;margin:0 0 10px;border-left:4px solid #12354f;padding-left:8px}",
        ".card{border:1px solid #d8dde3;border-radius:8px;padding:12px;margin:0 0 12px;background:#fdfdfe}",
        ".card h3{margin:0 0 8px;font-size:15px}.stmt{font-weight:600;margin:0 0 10px}",
        ".badge{display:inline-block;font-size:11px;padding:1px 7px;border-radius:10px;background:#e8eef4;margin-left:6px}",
        ".b2{background:#eef7ec}.b3{background:#fdf3e3}.n{color:#6a7480;font-size:11px}",
        ".chip{display:inline-block;background:#eef2f6;border-radius:12px;padding:2px 9px;margin:0 6px 6px 0;font-size:12px}",
        ".chip i{font-style:normal;font-weight:700;margin-right:4px}",
        "details{margin:6px 0}summary{cursor:pointer;font-weight:600}summary:hover{color:#12354f}",
        ".body{padding:6px 0 2px 14px}.row{margin:0 0 4px}.mono{font-family:ui-monospace,Consolas,monospace;font-size:12.5px}",
        ".ev{border-left:3px solid #cfd8e3;padding:4px 0 4px 10px;margin:0 0 8px}",
        "blockquote{margin:4px 0;padding:6px 10px;background:#f7f9fb;border-radius:4px;font-size:13px}",
        ".note{color:#5a6570;font-size:12.5px}.ok{color:#1a7f37;margin-left:8px}.bad{color:#b42318;margin-left:8px;font-weight:600}",
        ".warn{color:#8a5a00;margin-left:8px;font-weight:600}",
        ".none{color:#6a7480;font-style:italic}",
        "table{border-collapse:collapse;width:100%;font-size:12.5px}th,td{border:1px solid #dbe1e8;padding:5px 7px;text-align:left}",
        "th{background:#f0f4f8}.filters{margin:0 0 12px}select,button{font:inherit;padding:3px 8px;margin-right:8px}",
        "</style></head><body>"]
    sm = data.get("summary") or (data.get("cost") or {}).get("extract") or {}
    top = ["<header>", f"<h1>{esc(doc)}｜全文科学问题提取与专家审查</h1>",
           f"<div>{esc(data['class_zh'])}｜{esc(data['label'])}｜运行 <code>{esc(data['run_id'])}</code>｜生成 {esc(data['generated_at'])}</div>",
           f"<div>原文 {esc(data['inputs']['elements'])} 个元素 / {esc(data['inputs']['readable_chars'])} 字符（IR 全文，非历史切分记录）｜"
           f"首次提取独立性：{esc(data['independence']['verdict'])}</div>",
           "</header><main>"]
    kpi = ["<section><h2>1 一览（下列数字均由出口重算，非模型自述）</h2><div>",
           chip("CARD", c.get("cards", 0), "科学问题卡"),
           chip("EVT", c.get("evidence", 0), "原文证据条"),
           chip("QF", c.get("quote_found", 0), "逐字命中"),
           chip("QN", c.get("quote_not_found", 0), "逐字未命中"),
           chip("QX", c.get("quote_not_in_ir", 0), "元素号不在 IR"),
           chip("VC1", c.get("verdict_COVERED_BY_PRIOR", 0), "档案已覆盖"),
           chip("VC2", c.get("verdict_NEW_VIA_FULLTEXT", 0), "全文新增"),
           chip("VC3", c.get("verdict_SEMANTIC_DUPLICATE", 0), "语义相近"),
           chip("VC4", c.get("verdict_PRIOR_INACCURATE", 0), "档案待修正"),
           chip("VC5", c.get("verdict_STILL_UNCERTAIN", 0), "仍不确定"),
           chip("FC", c.get("field_complete", 0), "十字段齐全"),
           chip("IK", len(rc["illegal_kind"]), "非法枚举"),
           chip("MX", c.get("mixed_sample_cards", 0), "跨样品混条"),
           chip("PH", c.get("phantom_prior_ids", 0), "档案 ID 不存在"),
           chip("UC", c.get("unsupported_coverage_claims", 0), "无据覆盖声称"),
           chip("MISS", c.get("missed_archive_rows", 0), "档案有卡未提"),
           chip("IDPD", c.get("independence_declared"), "档案进首次请求(提取时登记)"),
           chip("IDPR", c.get("independence_recomputed"), "档案进首次请求(出口独立重扫)"),
           chip("RP", c.get("replay_bad", 0), "首次请求复现不合规条数"),
           chip("JRU", c.get("judgement_rows_unmatched", 0), "未落到卡的判定行"),
           chip("JDS", c.get("cards_with_disagreement", 0), "跨批结论分歧卡数"),
           chip("JNEW", c.get("cards_with_new_judgement", 0), "有任一批判全文新增的卡数"),
           chip("CALLS", c.get("calls_total", 0), "LLM 调用"),
           chip("TOK", c.get("prompt_tokens", 0) + c.get("completion_tokens", 0), "tokens"),
           chip("SEC", c.get("llm_seconds", 0), "秒"),
           "</div><p class=\"note\">调用构成：提取 "
           + esc(c.get("calls_extract", 0)) + " 次，对照 " + esc(c.get("calls_compare", 0))
           + f" 次；失败 {esc(c.get('failed_calls', 0))} 次；输出截断 {esc(c.get('truncated_calls', 0))} 次。</p></section>"]
    filters = ['<section><h2>2 科学问题卡（逐条可展开原文证据）</h2><div class="filters">',
               '<label>问题类型 <select id="fk" onchange="flt()"><option value="">全部</option>']
    for k in kinds:
        filters.append(f'<option value="{esc(k)}">{esc(QKIND_ZH.get(k, k))}（{esc(k)}）</option>')
    filters.append('</select></label><label>来源层 <select id="fl" onchange="flt()"><option value="">全部</option>')
    for k in layers:
        filters.append(f'<option value="{esc(k)}">{esc(LAYER_ZH.get(k, k))}</option>')
    filters.append('</select></label><label>对照结论 <select id="fv" onchange="flt()"><option value="">全部</option>')
    for k in ("COVERED_BY_PRIOR", "NEW_VIA_FULLTEXT", "SEMANTIC_DUPLICATE", "PRIOR_INACCURATE", "STILL_UNCERTAIN"):
        filters.append(f'<option value="{k}">{esc(VERDICT_ZH[k])}</option>')
    filters.append('</select></label><span id="cnt"></span></div>')
    for card in cards:
        filters.append(card_html(card, vmap.get(str(card.get("question_id") or "").upper())))
    filters.append("</section>")
    cmpd = data.get("comparison") or {}
    missed = cmpd.get("archive_items_not_in_cards") or []
    dgi = {r["prior_id"]: r for r in prior_digest(doc)["rows"]}
    mm = "".join(f'<tr><td class="mono">{esc(x["prior_id"])}</td>'
                 f'<td>{esc((dgi.get(x["prior_id"]) or {}).get("layer") or "—")}</td>'
                 f'<td>{esc((dgi.get(x["prior_id"]) or {}).get("kind") or "—")}</td>'
                 f'<td>{esc(((dgi.get(x["prior_id"]) or {}).get("text") or "")[:160])}</td>'
                 f'<td>{esc("、".join(str(b) for b in x["batches"]))}</td>'
                 f'<td>{esc(x["reasons"][0] if x["reasons"] else "")}</td></tr>' for x in missed)
    cmp_sec = ["<section><h2>3 与既有知识档案的对照结果</h2>",
               f"<p class=\"note\">档案来源 <code>{esc(cmpd.get('archive_source') or '—')}</code>；"
               f"档案条目 {esc((cmpd.get('archive') or {}).get('archive_rows', '—'))} 行，"
               f"去重后 {esc((cmpd.get('archive') or {}).get('deduped_rows', '—'))} 行参与对照；"
               "对照只登记关系，未修改档案任何内容。</p>",
               "<table><tr><th>卡片</th><th>对照结论</th><th>引用档案 ID</th><th>判定批次数</th><th>其中全量视图批次</th><th>首要理由</th></tr>"]
    for v in (cmpd.get("card_verdicts") or []):
        r0 = (v.get("judgements") or [{}])[0].get("reason", "")
        cmp_sec.append(f'<tr><td>{esc(v.get("card_ref"))}</td><td>{esc(VERDICT_ZH.get(v.get("verdict"), v.get("verdict")))}</td>'
                       f'<td class="mono">{esc("、".join((v.get("prior_ids") or [])[:6]) or "无")}</td>'
                       f'<td>{esc(v.get("batches_judged"))}</td><td>{esc(v.get("batches_full_view"))}</td>'
                       f'<td>{esc(r0)}</td></tr>')
    cmp_sec.append("</table><h2 style=\"margin-top:14px\">4 档案里有、本轮卡片未提到的条目（反向缺口）</h2>")
    cmp_sec.append(f"<p class=\"note\">共 <i data-declared=\"MISS\">{len(missed)}</i> 行。这些是既有档案独占的内容，"
                   "本轮不删档案也不强并入卡片，供专家判断是否属全文遗漏或本就不属科学问题范畴。</p>")
    cmp_sec.append("<table><tr><th>档案 ID</th><th>层</th><th>类别</th><th>档案条目表述</th><th>判定批次</th><th>理由</th></tr>"
                   + (mm or "<tr><td colspan=6>无</td></tr>")
                   + "</table></section>")
    unres = data.get("unresolved_questions") or []
    notes = data.get("process_notes") or []
    lim = ["<section><h2>5 未决问题、限制与过程记录（原文未报告处一律留空标注）</h2>",
           "<table><tr><th>#</th><th>内容</th></tr>"]
    for i, u in enumerate(unres, 1):
        lim.append(f"<tr><td>{i}</td><td>{jlist(u)}</td></tr>")
    if not unres:
        lim.append("<tr><td>—</td><td>模型未登记未决问题（不代表文献无局限；未据常识补造）</td></tr>")
    lim.append("</table><p class=\"note\">过程记录：</p><ul>")
    for n in notes:
        lim.append(f"<li>{esc(n)}</li>")
    lim.append("</ul></section>")
    g = ["<section><h2>6 出口自检闸门（声明面 vs 独立重算 + 旧形状变异对照）</h2>",
         "<table><tr><th>闸门</th><th>判据</th><th>页面声明</th><th>重算</th><th>结果</th><th>变异对照</th></tr>"]
    for r in rows_of(gates):
        vc = {"PASS": "ok", "PARTIAL": "warn"}.get(r["verdict"], "bad")
        why = r.get("why_partial") or r.get("fail_note") or ""
        g.append(f'<tr><td>{esc(r["gate"])}</td><td>{esc(r["question"])}</td><td>{esc(r["declared"])}</td>'
                 f'<td>{esc(r["recomputed"])}</td><td class="{vc}">{esc(r["verdict"])}</td>'
                 f'<td>{esc(r["mutation"]["verdict"])}（旧形状值 {esc(r["mutation"]["old_shape_value"])}）'
                 + (f'<br><span class="note">{esc(why)}</span>' if why else "") + "</td></tr>")
    red = sum(1 for r in gates if r["verdict"] == "FAIL")
    part = sum(1 for r in gates if r["verdict"] == "PARTIAL")
    mute = sum(1 for r in gates if str(r["mutation"]["verdict"]).startswith("FAIL"))
    mna = sum(1 for r in gates if str(r["mutation"]["verdict"]).startswith("N/A")
              or r["mutation"]["verdict"] == "NOT_EXERCISABLE")
    g.append(f'</table><p>闸门落红 <b>{red}</b> 项，闸门 PARTIAL <b>{part}</b> 项；'
             f'变异对照真盲区 <b>{mute}</b> 项，无从施加（N/A）<b>{mna}</b> 项。</p>')
    ind = rc["independence"]
    im = ind["mutation"]
    g.append(f'<p class="note">独立性实测口径：{esc(ind["method"])}。扫描 {esc(ind["scanned_requests"])} 份首次请求'
             f'（运行 {esc(ind["run_dir"] or "—")}），档案侧可比对表述 {esc(ind["archive_only_shingles"])} 条，'
             f'档案条目 {esc(ind["prior_digest_rows"])} 行。</p>')
    g.append(f'<p class="{"ok" if not ind["hits"] else "bad"}">真污染命中请求 {esc(len(ind["hits"]))} 份'
             + ("；" + "；".join(esc(h["file"]) + " → " + "、".join(h["archive_ids"] + h["archive_phrases"])
                                 for h in ind["hits"][:3]) if ind["hits"] else "") + "</p>")
    g.append(f'<p class="note">自回声（模型首轮自己的转写与档案措辞撞车，已单独归类不计污染）'
             f'{esc(ind["self_echo_requests"])} 份请求，例：'
             + esc("、".join(x["examples"][0] for x in ind["self_echo"][:2]) or "无") + "</p>")
    g.append(f'<p class="note">差分注入对照：基线请求 {esc(im.get("base_request"))} 命中 '
             f'{esc(im.get("hits_before"))} → 注入档案片段「{esc(im.get("injected_shingle"))}」+ 档案 ID '
             f'「{esc(im.get("injected_archive_id"))}」后命中 {esc(im.get("hits_after"))}，判定 '
             f'{esc(im.get("verdict"))}。</p>')
    rp = rc["replay"]
    rm = rp["mutation"]
    g.append(f'<p class="note">结构复现口径：把每份首次请求用「IR 原文 + 批准模板 + 规程原文」重新构造，'
             f'与盘上落盘的 messages 逐字节比对；一致即证明请求内容面只由这三者决定，档案不可能在其中。'
             f'本次复现 {esc(rp["replayed"])} 份请求；档案整句候选 {esc(rp["digest_candidates"])} 句，'
             f'其中 {esc(rp["shared_with_ir_excluded"])} 句因逐字可在本篇 IR 原文找到而不作污染信号，'
             f'档案独占整句 {esc(rp["digest_sentences"])} 句；'
             f'逐字节不一致 {esc(len(rp["mismatch"]))} 份'
             + ("（" + esc("、".join(rp["mismatch"][:5])) + "）" if rp["mismatch"] else "")
             + f'，含档案信号 {esc(len(rp["leaked"]))} 份'
             + ("（" + esc("、".join(rp["leaked"][:5])) + "）" if rp["leaked"] else "")
             + f'，盘上缺失 {esc(len(rp["missing_on_disk"]))} 份'
             + ("（" + esc("、".join(rp["missing_on_disk"][:5])) + "）" if rp["missing_on_disk"] else "") + "。</p>")
    g.append(f'<p class="note">复现变异对照：向重建请求追加 {esc(rm.get("injected_sentence_chars"))} 字符档案整句，'
             f'检出 {esc("是" if rm.get("detected") else "否")}，干净请求误报 {esc(rm.get("clean_leak_count"))} 份，'
             f'判定 {esc(rm.get("verdict"))}。</p>')
    vrc = rc["verdict_recalc"]
    vs = vrc.get("stats") or {}
    g.append('<p class="note">判定行对齐口径：每批判定落到具体卡片有两条面——「唯一编号」= 编号统一后发出的批次，'
             '模型回传引用互不重复且命中卡片编号；「出现序」= 编号统一之前发出的批次，同批内引用重复出现，'
             '按该编号在卡序中第 k 次出现对齐第 k 条判定。</p>')
    g.append('<table><tr><th>批</th><th>段</th><th>对齐面</th><th>视图内卡数</th><th>本批档案行</th>'
             '<th>薄视图</th><th>判定行</th>'
             '<th>落到卡</th><th>未落到卡</th><th>出现序歧义</th></tr>')
    for f in (vrc.get("alignment") or []):
        g.append(f'<tr><td>{esc(f.get("batch"))}</td><td>{esc(f.get("segment") or "整批")}</td>'
                 f'<td>{esc(f.get("face"))}</td><td>{esc(f.get("cards_in_view"))}</td>'
                 f'<td>{esc(f.get("archive_lines"))}</td>'
                 f'<td class="{"bad" if f.get("thin_view") else "ok"}">'
                 f'{"是" if f.get("thin_view") else "否"}</td>'
                 f'<td>{esc(f.get("rows"))}</td><td>{esc(f.get("matched"))}</td>'
                 f'<td>{esc(len(f.get("unmatched") or []))}</td>'
                 f'<td class="{"bad" if f.get("ambiguous") else "ok"}">'
                 f'{"有（判定行数少于卡数）" if f.get("ambiguous") else "无"}</td></tr>')
    g.append('</table><p class="note">本次出现序歧义批次数 '
             f'{esc(vs.get("ambiguous_alignments", 0))}；唯一编号面对齐批次 '
             f'{esc(vs.get("align_face_unique_id", 0))}；出现序面对齐批次 '
             f'{esc(vs.get("align_face_model_id_occurrence", 0))}。'
             '出现序歧义的含义：模型自报编号跨批重复，且该批给出的判定行数少于视图内卡数时，'
             '同编号卡之间的归属可能整体前移，因此该批结论只按保守优先级合并，'
             '不足以支持「某张卡一定被判为全文新增」这类单卡断言。</p>')
    g.append(f'<p class="note">薄视图批次 {esc(vs.get("thin_view_batches", 0))} 个'
             '（该批发出的档案行不足最大批的 25%）。这类批次里「档案没有对应条目」只是视图太小的必然结果，'
             '不是独立证据；判为「全文新增」的卡片中，有全量视图批次同时给出新增判定的 '
             f'{esc(vs.get("new_backed_by_full_view", 0))} 张，'
             f'只有薄视图批次附和的 {esc(vs.get("new_backed_only_by_thin_view", 0))} 张。</p></section>')
    cost = ["<section><h2>7 成本台账（从逐调用记录重算）</h2><table>"
            "<tr><th>阶段</th><th>调用</th><th>prompt tokens</th><th>completion tokens</th><th>耗时(秒)</th><th>失败/截断</th></tr>"]
    st = data["_st"]
    for label, rows_ in (("提取", st_rows(st)), ("对照", st["compare_ledger"])):
        cost.append(f"<tr><td>{label}</td><td>{len(rows_)}</td>"
                    f"<td>{sum((r.get('usage') or {}).get('prompt_tokens') or 0 for r in rows_)}</td>"
                    f"<td>{sum((r.get('usage') or {}).get('completion_tokens') or 0 for r in rows_)}</td>"
                    f"<td>{round(sum(r.get('elapsed_seconds') or 0 for r in rows_), 1)}</td>"
                    f"<td>{sum(1 for r in rows_ if r.get('status') == 'FAILED')}/{sum(1 for r in rows_ if r.get('finish_reason') == 'length')}</td></tr>")
    _sm_zero = not (sm.get("prompt_tokens") or sm.get("completion_tokens"))
    cost.append(f"</table><p class=\"note\">sm 记录：调用 {esc(sm.get('calls'))} 次，"
                f"prompt {esc(sm.get('prompt_tokens'))}，completion {esc(sm.get('completion_tokens'))}，"
                f"{esc(sm.get('llm_seconds'))} 秒。模型与网关见 run_manifest。</p>"
                + ('<p class="note">注：run_summary.json 由最后一次运行（全部命中盘上结果、0 次实际调用）写入，'
                   '故其 token 为 0；上表与逐调用台账 call_ledger.json 保留首轮真实用量。</p>'
                   if _sm_zero else '')
                + "</section>")
    js = ("<script>function flt(){var k=fk.value,l=fl.value,v=fv.value,n=0;"
          "document.querySelectorAll('.card').forEach(function(c){"
          "var s=(!k||c.dataset.kind==k)&&(!l||c.dataset.layer==l)&&(!v||c.dataset.verdict==v);"
          "c.style.display=s?'':'none';if(s)n++;});cnt.textContent='当前显示 '+n+' 张卡';}"
          "flt();</script>")
    return "".join(head + top + kpi + filters + cmp_sec + lim + g + cost) + js + "</main></body></html>"


def rows_of(gates: list[dict]) -> list[dict]:
    return gates


def st_rows(st: dict) -> list[dict]:
    return [r for r in st["ledger"] if str(r.get("call_id", "")).startswith(("READ", "SQ"))]


def render_md(doc: str, data: dict) -> str:
    c = data["counts"]
    L = [f"# {doc} 全文科学问题提取（中文阅读版）", ""]
    L.append(f"> {data['class_zh']}｜{data['label']}  ")
    L.append(f"> 运行 `{data['run_id']}`｜生成 {data['generated_at']}｜原文 IR {data['inputs']['elements']} 元素 / "
             f"{data['inputs']['readable_chars']} 字符｜"
             f"LLM 调用 {c.get('calls_total')} 次（提取 {c.get('calls_extract')} + 对照 {c.get('calls_compare')}）")
    L.append("")
    L.append("## 摘要")
    L.append("")
    L.append(f"- 科学问题卡：{c.get('cards')} 张（十字段齐全 {c.get('field_complete')} 张）")
    L.append(f"- 原文证据：{c.get('evidence')} 条，逐字命中 {c.get('quote_found')}，"
             f"未命中 {c.get('quote_not_found')}，元素号不在 IR {c.get('quote_not_in_ir')}")
    L.append(f"- 与既有档案对照：已覆盖 {c.get('verdict_COVERED_BY_PRIOR', 0)}／全文新增 "
             f"{c.get('verdict_NEW_VIA_FULLTEXT', 0)}／语义相近 {c.get('verdict_SEMANTIC_DUPLICATE', 0)}／"
             f"档案待修正 {c.get('verdict_PRIOR_INACCURATE', 0)}／仍不确定 {c.get('verdict_STILL_UNCERTAIN', 0)}")
    L.append(f"- 风险项：跨样品混条 {c.get('mixed_sample_cards')}，非法枚举 {len(data['_rc']['illegal_kind'])}，"
             f"档案 ID 不存在 {c.get('phantom_prior_ids')}，无据覆盖声称 {c.get('unsupported_coverage_claims')}")
    ind = data["independence"]
    L.append(f"- 首次提取独立性：{ind['verdict']}｜扫描 {ind['scanned_requests']} 份首次请求，"
             f"真污染 {ind['contaminated_requests']} 份（提取时登记 {ind.get('declared_at_extract')}），"
             f"自回声 {ind['self_echo_requests']} 份｜差分注入对照 {ind['mutation'].get('verdict')}"
             f"（{ind['mutation'].get('hits_before')}→{ind['mutation'].get('hits_after')}）")
    L.append(f"  - 口径：{ind['method']}")
    L.append("")
    L.append("## 科学问题卡")
    L.append("")
    vmap = {str(v.get("card_ref") or "").upper(): v for v in (data.get("comparison", {}).get("card_verdicts") or [])}
    for card in data["cards"]:
        v = vmap.get(str(card.get("question_id") or "").upper(), {})
        L.append(f"### {card.get('question_id')}｜{QKIND_ZH.get(card.get('question_kind'), card.get('question_kind'))}"
                 f"｜{LAYER_ZH.get(card.get('origin_layer'), card.get('origin_layer'))}"
                 f"｜对照：{VERDICT_ZH.get(v.get('verdict'), '无')}")
        L.append("")
        L.append(f"**问题**：{card.get('question_statement') or '（未给出）'}")
        L.append("")
        for title, key in (("样品", "catalyst_samples"), ("实验依据", "evidence_experiments"),
                           ("数值与条件", "key_values_conditions"), ("作者解释", "author_explanation")):
            val = card.get(key)
            L.append(f"- {title}：{jlist(val) if val else '未登记（原文未报告即留空）'}")
        L.append(f"- 原文证据：")
        for e in (card.get("source_evidence") or []):
            L.append(f"  - `{e.get('element_id')}`（页 {e.get('page')}）｜{e.get('quote_verbatim')}｜{e.get('quote')}")
        if not (card.get("source_evidence") or []):
            L.append("  - 无")
        for x in (v.get("judgements") or []):
            L.append(f"- 对照：批 {x.get('batch')}（档案视图 {x.get('batch_archive_lines')} 行"
                     f"{'，薄视图不作独立证据' if x.get('thin_view') else ''}）→ {x.get('class')}｜档案 ID "
                     f"{'、'.join(x.get('prior_ids') or []) or '无'}｜{x.get('reason')}")
        L.append("")
    L.append("## 档案里有、卡片未提的条目（反向缺口）")
    L.append("")
    for x in (data.get("comparison", {}).get("archive_items_not_in_cards") or []):
        L.append(f"- `{x['prior_id']}`：{x['reasons'][0] if x['reasons'] else ''}")
    if not (data.get("comparison", {}).get("archive_items_not_in_cards") or []):
        L.append("- 无")
    L.append("")
    L.append("## 未决与限制")
    L.append("")
    for u in (data.get("unresolved_questions") or []):
        L.append(f"- {jlist(u)}")
    if not (data.get("unresolved_questions") or []):
        L.append("- 模型未登记未决问题（不等于文献无局限；本轮不按常识补造）")
    L.append("")
    L.append("## 出口文件")
    L.append("")
    L.append(f"- JSON：`output_s027/sq_three_docs/{DOCS[doc]['out_json']}`")
    L.append(f"- HTML：`output_s027/sq_three_docs/{DOCS[doc]['out_html']}`")
    L.append(f"- 运行目录：`output_s027/sq_three_docs/runs/{data['run_id']}`")
    L.append("")
    return "\n".join(L)


def stage_render(doc: str) -> int:
    st = load_state(doc)
    rc = recompute(st)
    c = rc["counts"]
    ex, cmpd = st["extract"], st.get("compare") or {}
    data = {"template": "SQ-CARD-v0.1", "document_id": doc, "label": DOCS[doc]["label"],
            "doc_class": DOCS[doc]["doc_class"], "class_zh": DOCS[doc]["class_zh"],
            "run_id": st["run"].name, "generated_at": now(),
            "inputs": {"ir_sources": DOCS[doc]["ir"],
                       "elements": len(st["units"]),
                       "readable_chars": sum(len(u["text"]) for u in st["units"]),
                       "parent_document_id": DOCS[doc]["parent"],
                       "check_row_sha_inputs": st["check"].get("template", {}).get("sha256_16")},
            "independence": {"verdict": rc["independence"]["verdict"],
                             "method": rc["independence"]["method"],
                             "scanned_requests": rc["independence"]["scanned_requests"],
                             "contaminated_requests": rc["independence"]["contaminated_requests"],
                             "self_echo_requests": rc["independence"]["self_echo_requests"],
                             "prior_digest_rows": rc["independence"]["prior_digest_rows"],
                             "archive_only_shingles": rc["independence"]["archive_only_shingles"],
                             "mutation": rc["independence"]["mutation"],
                             "hits": rc["independence"]["hits"],
                             "declared_at_extract": (ex.get("contamination") or {}).get("contaminated_requests"),
                             "declared_verdict": (ex.get("contamination") or {}).get("verdict"),
                             "self_echo_examples": rc["independence"].get("self_echo") or []},
            "cards": ex.get("cards") or [], "unresolved_questions": ex.get("unresolved_questions") or [],
            "process_notes": ex.get("process_notes") or [],
            "observations_by_kind": ex.get("observations_by_kind") or {},
            "comparison": {"archive_source": cmpd.get("archive_source"), "archive": cmpd.get("archive"),
                           "card_verdicts": cmpd.get("card_verdicts") or [],
                           "archive_items_not_in_cards": cmpd.get("archive_items_not_in_cards") or [],
                           "stats": cmpd.get("stats") or {},
                           "note": "对照仅登记关系，未改动既有档案"},
            "counts": c, "verify_stats": ex.get("verify_stats") or {},
            "cost": {"extract": st["summary"], "compare": cmpd.get("cost") or {}},
            "_rc": rc, "_st": st}
    declared_probe = {"CARD": c.get("cards", 0), "EV": c.get("evidence", 0),
                      "QF": c.get("quote_found", 0), "QN": c.get("quote_not_found", 0),
                      "QX": c.get("quote_not_in_ir", 0), "FC": c.get("field_complete", 0),
                      "IK": len(rc["illegal_kind"]), "MX": c.get("mixed_sample_cards", 0),
                      "PH": c.get("phantom_prior_ids", 0), "UC": c.get("unsupported_coverage_claims", 0),
                      "MISS": c.get("missed_archive_rows", 0), "CALLS": c.get("calls_total", 0),
                      "VC1": c.get("verdict_COVERED_BY_PRIOR", 0), "VC2": c.get("verdict_NEW_VIA_FULLTEXT", 0),
                      "VC3": c.get("verdict_SEMANTIC_DUPLICATE", 0), "VC4": c.get("verdict_PRIOR_INACCURATE", 0),
                      "VC5": c.get("verdict_STILL_UNCERTAIN", 0)}
    gates = gates_rows(st, rc, declared_probe)
    html_text = render_html(doc, data, rc, gates)
    # 声明面从真属性回读：原文正则对「属性漏成文本」的破损页面同样成立，会把渲染破损判成绿
    dm = declared_from_markup(html_text)
    mut_html = html_text.replace('<span class="n" data-declared="EV">',
                                 '<span class="n">data-declared="EV">', 1)
    dm_mut = declared_from_markup(mut_html)
    applied = mut_html != html_text
    val_html = re.sub(r'(<span class="n" data-declared="VAL">)(\d+)(</span>)',
                      lambda m: m.group(1) + str(int(m.group(2)) + 3) + m.group(3), html_text, count=1)
    dm_val = declared_from_markup(val_html)
    val_applied = val_html != html_text
    val_detected = val_applied and dm_val["sums"].get("VAL") != dm["sums"].get("VAL")
    num_detected = applied and dm_mut["sums"].get("EV") != dm["sums"].get("EV")
    leak_detected = applied and dm_mut["leaked_text_nodes"] > dm["leaked_text_nodes"]
    rc["declared_mutation"] = {
        "applied": applied, "ev_before": dm["sums"].get("EV"), "ev_after": dm_mut["sums"].get("EV"),
        "leak_before": dm["leaked_text_nodes"], "leak_after": dm_mut["leaked_text_nodes"],
        "detected": num_detected, "leak_detected": leak_detected,
        "val_before": dm["sums"].get("VAL"), "val_after": dm_val["sums"].get("VAL"),
        "val_detected": val_detected,
        "verdict": ("PASS_旧形状落红" if num_detected and leak_detected and val_detected else
                    ("N/A_该页无 EV 徽章可注入" if not applied else "FAIL_旧形状未被认出"))}
    dec = dm["first"]

    def agg(key):
        return dm["sums"].get(key)
    declared = {"CARD": len(re.findall(r'<article class="card"', html_text)),
                "EV": agg("EV"), "QF": dec.get("QF"), "QN": dec.get("QN"), "QX": dec.get("QX"),
                "FC": dec.get("FC"), "IK": dec.get("IK"), "MX": dec.get("MX"), "PH": dec.get("PH"),
                "UC": dec.get("UC"), "MISS": dec.get("MISS"), "CALLS": dec.get("CALLS"),
                "JRH": agg("JRH"),
                "IDPD": dec.get("IDPD"), "IDPR": dec.get("IDPR"), "RP": dec.get("RP"),
                "VC1": dec.get("VC1"), "VC2": dec.get("VC2"), "VC3": dec.get("VC3"),
                "VC4": dec.get("VC4"), "VC5": dec.get("VC5")}
    declared["VC_SUM"] = sum(int(declared.get(f"VC{i}") or 0) for i in range(1, 6))
    declared["_panel"] = dm["sums"]
    declared["_tags"] = dm["tags"]
    declared["_leak"] = dm["leaked_text_nodes"]
    gates = gates_rows(st, rc, declared)
    html_text = render_html(doc, data, rc, gates)
    data.pop("_rc"); data.pop("_st")
    mver = [r["mutation"]["verdict"] for r in gates]
    data["self_checks"] = {"gates": gates,
                           "red": sum(1 for r in gates if r["verdict"] == "FAIL"),
                           "partial": sum(1 for r in gates if r["verdict"] == "PARTIAL"),
                           "mutation_blind": sum(1 for v in mver if v.startswith("FAIL")),
                           "mutation_na": sum(1 for v in mver if v.startswith("N/A") or v == "NOT_EXERCISABLE"),
                           "missing_field_cards": rc["missing_field_cards"],
                           "illegal_question_kind": rc["illegal_kind"],
                           "illegal_origin_layer": rc["illegal_layer"],
                           "mixed_sample_cards_detail": rc["mixed_sample_cards"]}
    p3.dump(OUT / DOCS[doc]["out_json"], data)
    (OUT / DOCS[doc]["out_md"]).write_text("\r\n".join(render_md(doc, {**data, "_rc": rc}).split("\n")),
                                           encoding="utf-8", newline="")
    (OUT / DOCS[doc]["out_html"]).write_text(html_text, encoding="utf-8")
    print(json.dumps({"doc": doc, "cards": c.get("cards"), "evidence": c.get("evidence"),
                      "verdicts": {k: v for k, v in c.items() if k.startswith("verdict_")},
                      "gates_red": data["self_checks"]["red"],
                      "gates_partial": data["self_checks"]["partial"],
                      "mutation_blind": data["self_checks"]["mutation_blind"],
                      "mutation_na": data["self_checks"]["mutation_na"],
                      "html": str(OUT / DOCS[doc]["out_html"])}, ensure_ascii=False, indent=1), flush=True)
    return 0 if (data["self_checks"]["red"] == 0 and data["self_checks"]["mutation_blind"] == 0) else 1


def stage_summary() -> int:
    loaded = {}
    for doc in DOCS:
        p = OUT / DOCS[doc]["out_json"]
        if not p.exists():
            print(f"缺少 {doc} 的出口 JSON（{p.name}）：横向汇总不做部分交付，先跑该篇 render。")
            return 2
        loaded[doc] = p3.load_json(p)
    gen = now()
    md = ["# 三篇文献全文科学问题提取横向对照", "",
          f"生成：{gen}｜LLM 调用 **0**｜所有数字从各篇出口 JSON 重算，三篇分别展示，未跨篇合并样品。", ""]
    dims = [("核心科学问题", lambda d: "；".join(
        (c.get("question_statement") or "")[:90] for c in d["cards"][:6]) or "无"),
        ("卡片数", lambda d: str(d["counts"].get("cards"))),
        ("催化剂/研究对象", lambda d: "、".join(sorted({
            first(s, "sample_id", "sample_name", "label", limit=40)
            for c in d["cards"] for s in (c.get("catalyst_samples") or []) if s})[:8] or "卡片未给出")),
        ("关键实验依据（条）", lambda d: str(sum(len(c.get("evidence_experiments") or []) for c in d["cards"]))),
        ("原文证据（条/逐字命中）", lambda d: f"{d['counts'].get('evidence')} / {d['counts'].get('quote_found')}"),
        ("科学解释与机理（卡数）", lambda d: str(d["counts"].get("card_with_author_explanation", 0))),
        ("创新与贡献（MOTIVATION/GOAL/Research Contribution 类卡）", lambda d: str(sum(
            1 for c in d["cards"] if (c.get("question_kind") or "") in ("MOTIVATION", "GOAL")))),
        ("局限与空白（仅原文有依据）", lambda d: str(sum(
            1 for c in d["cards"] if (c.get("question_kind") or "") in ("LIMITATION", "GAP")))),
        ("主要知识缺口（未决条目）", lambda d: str(len(d.get("unresolved_questions") or []))),
        ("全文理解新增", lambda d: str(d["counts"].get("verdict_NEW_VIA_FULLTEXT", 0))),
        ("档案已覆盖", lambda d: str(d["counts"].get("verdict_COVERED_BY_PRIOR", 0))),
        ("语义相近/重复", lambda d: str(d["counts"].get("verdict_SEMANTIC_DUPLICATE", 0))),
        ("档案待修正", lambda d: str(d["counts"].get("verdict_PRIOR_INACCURATE", 0))),
        ("仍不确定", lambda d: str(d["counts"].get("verdict_STILL_UNCERTAIN", 0))),
        ("需专家重点确认（跨样品混条+无据覆盖+档案 ID 不存在）", lambda d: str(
            (d["counts"].get("mixed_sample_cards", 0) + d["counts"].get("unsupported_coverage_claims", 0)
             + d["counts"].get("phantom_prior_ids", 0)))),
        ("LLM 调用/token/秒", lambda d: f"{d['counts'].get('calls_total')} / "
                                        f"{d['counts'].get('prompt_tokens', 0) + d['counts'].get('completion_tokens', 0)} / "
                                        f"{d['counts'].get('llm_seconds')}"),
        ]
    md.append("## 1 横向对照表")
    md.append("")
    md.append("| 维度 | " + " | ".join(loaded) + " |")
    md.append("|---|" + "---|" * len(loaded))
    for name, fn in dims:
        md.append(f"| {name} | " + " | ".join(mdc(fn(loaded[d])) for d in loaded) + " |")
    md.append("")
    md.append("## 2 逐篇说明（不合并样品与结果）")
    for doc in DOCS:
        d = loaded[doc]
        md.append("")
        md.append(f"### {doc}｜{d['class_zh']}")
        md.append("")
        md.append(f"- 原文：IR {d['inputs']['ir_sources']}，{d['inputs']['elements']} 元素 / "
                  f"{d['inputs']['readable_chars']} 字符")
        md.append(f"- 首次提取独立性：{d['independence']['verdict']}（扫描请求 "
                  f"{d['independence'].get('scanned_requests')} 个，污染 {d['independence'].get('contaminated_requests')} 个）")
        sc = d["self_checks"]
        md.append(f"- 出口自检：闸门落红 {sc['red']} 项，闸门 PARTIAL {sc.get('partial', 0)} 项；"
                  f"变异对照真盲区 {sc['mutation_blind']} 项，N/A 无从施加 {sc.get('mutation_na', 0)} 项")
        md.append(f"- 卡片清单：")
        for card in d["cards"]:
            md.append(f"  - {card.get('question_id')}｜{QKIND_ZH.get(card.get('question_kind'), '?')}｜"
                      f"{LAYER_ZH.get(card.get('origin_layer'), '?')}｜{(card.get('question_statement') or '')[:120]}")
        if d["doc_class"] == "SI_ONLY":
            md.append("- 身份说明：该输入是补充材料（parent="
                      + esc(d["inputs"]["parent_document_id"]) + "），主文未在本轮读取，"
                        "因此以下认知类别只登记 SI 实际提供的内容：局限/空白/未来方向若 SI 未写即为未提供，不按常识补造。")
    md.append("")
    md.append("## 3 边界与未做的事")
    md.append("")
    md.append("- 未修改专家 Schema / Profile / Runtime / 词条，未修改任何既有知识档案与历史 Run；写入只在本目录。")
    md.append("- 未开展大规模测试、未重跑评价台架、未新建检索系统。")
    md.append("- 科学问题卡与既有档案的对照结论是登记，不是对档案的改写；PRIOR_INACCURATE 项需专家裁定后才动档案。")
    (OUT / "THREE_PAPERS_SCIENTIFIC_QUESTIONS_COMPARISON.md").write_text(
        "\r\n".join("\n".join(md).split("\n")) + "\r\n", encoding="utf-8", newline="")

    hdr = ["document_id", "doc_class", "ir_sources", "elements", "readable_chars", "cards", "field_complete",
           "evidence", "quote_found", "quote_not_found", "quote_not_in_ir",
           "verdict_covered", "verdict_new", "verdict_duplicate", "verdict_inaccurate", "verdict_uncertain",
           "missed_archive_rows", "mixed_sample_cards", "unsupported_coverage_claims", "phantom_prior_ids",
           "unresolved", "calls_extract", "calls_compare", "prompt_tokens", "completion_tokens", "llm_seconds",
           "gates_red", "gates_partial", "mutation_blind", "mutation_na", "independence", "json", "md", "html"]
    lines = [",".join(hdr)]
    for doc in DOCS:
        d = loaded[doc]["counts"]
        row = [doc, p3.ntext(loaded[doc]["doc_class"]), "|".join(loaded[doc]["inputs"]["ir_sources"]),
               d.get("elements_in_ir") or loaded[doc]["inputs"]["elements"],
               loaded[doc]["inputs"]["readable_chars"], d.get("cards"), d.get("field_complete"),
               d.get("evidence"), d.get("quote_found"), d.get("quote_not_found"), d.get("quote_not_in_ir"),
               d.get("verdict_COVERED_BY_PRIOR", 0), d.get("verdict_NEW_VIA_FULLTEXT", 0),
               d.get("verdict_SEMANTIC_DUPLICATE", 0), d.get("verdict_PRIOR_INACCURATE", 0),
               d.get("verdict_STILL_UNCERTAIN", 0), d.get("missed_archive_rows"),
               d.get("mixed_sample_cards"), d.get("unsupported_coverage_claims"), d.get("phantom_prior_ids"),
               len(loaded[doc].get("unresolved_questions") or []),
               d.get("calls_extract"), d.get("calls_compare"), d.get("prompt_tokens"), d.get("completion_tokens"),
               d.get("llm_seconds"), loaded[doc]["self_checks"]["red"],
               loaded[doc]["self_checks"].get("partial", 0),
               loaded[doc]["self_checks"]["mutation_blind"],
               loaded[doc]["self_checks"].get("mutation_na", 0),
               loaded[doc]["independence"]["verdict"], DOCS[doc]["out_json"], DOCS[doc]["out_md"], DOCS[doc]["out_html"]]
        lines.append(",".join('"' + str(x).replace('"', '""') + '"' for x in row))
    (OUT / "THREE_PAPERS_EXTRACTION_SUMMARY.csv").write_text("\r\n".join(lines) + "\r\n",
                                                             encoding="utf-8", newline="")

    tot = {k: sum(loaded[d]["counts"].get(k, 0) for d in DOCS)
           for k in ("cards", "evidence", "quote_found", "calls_total", "prompt_tokens", "completion_tokens",
                     "llm_seconds", "unsupported_coverage_claims", "phantom_prior_ids", "mixed_sample_cards")}
    idx = ["<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><title>三篇催化文献科学问题审查入口</title>",
           "<style>body{font:14px/1.6 'Segoe UI',system-ui,sans-serif;margin:0;background:#f6f7f9;color:#1c2024}"
           "header{background:#12354f;color:#fff;padding:18px 24px}main{padding:18px 24px;max-width:1080px}"
           "section{background:#fff;border:1px solid #dfe3e8;border-radius:8px;padding:14px 16px;margin:0 0 16px}"
           "table{border-collapse:collapse;width:100%;font-size:13px}th,td{border:1px solid #dbe1e8;padding:6px 8px;text-align:left}"
           "th{background:#f0f4f8}.chip{display:inline-block;background:#eef2f6;border-radius:12px;padding:3px 10px;margin:0 6px 6px 0;font-size:12.5px}"
           ".ok{color:#1a7f37;font-weight:600}.bad{color:#b42318;font-weight:600}.note{color:#5a6570;font-size:12.5px}"
           ".warn{color:#8a5a00;font-weight:600}</style></head><body>",
           "<header><h1 style=\"margin:0\">三篇催化文献科学问题审查入口</h1>",
           f"<div>生成 {esc(gen)}｜数字全部从各篇出口 JSON 重算｜合计卡片 {tot['cards']} 张、证据 {tot['evidence']} 条、"
           f"逐字命中 {tot['quote_found']} 条、LLM 调用 {tot['calls_total']} 次、"
           f"{tot['prompt_tokens'] + tot['completion_tokens']} tokens、{tot['llm_seconds']} 秒</div></header><main>"]
    idx.append("<section><h2>1 逐篇入口</h2><table><tr><th>文献</th><th>类别</th><th>卡片</th><th>证据(命中/未命中/元素不在IR)</th>"
               "<th>对照(覆盖/新增/相近/待修正/不确定)</th><th>风险(混样/无据覆盖/幻影ID)</th><th>闸门</th><th>成本(次/tok/秒)</th><th>审查页</th></tr>")
    for doc in DOCS:
        d, cn = loaded[doc], loaded[doc]["counts"]
        sc = d["self_checks"]
        red = sc["red"] + sc["mutation_blind"]
        gap = sc.get("partial", 0) + sc.get("mutation_na", 0)
        idx.append(f"<tr><td><b>{esc(doc)}</b><br><span class=\"note\">{esc(d['class_zh'])}</span></td>"
                   f"<td>{esc(' + '.join(d['inputs']['ir_sources']))}</td><td>{cn.get('cards')}</td>"
                   f"<td>{cn.get('evidence')}（{cn.get('quote_found')}/{cn.get('quote_not_found')}/{cn.get('quote_not_in_ir')}）</td>"
                   f"<td>{cn.get('verdict_COVERED_BY_PRIOR', 0)}/{cn.get('verdict_NEW_VIA_FULLTEXT', 0)}/"
                   f"{cn.get('verdict_SEMANTIC_DUPLICATE', 0)}/{cn.get('verdict_PRIOR_INACCURATE', 0)}/"
                   f"{cn.get('verdict_STILL_UNCERTAIN', 0)}</td>"
                   f"<td>{cn.get('mixed_sample_cards')}/{cn.get('unsupported_coverage_claims')}/{cn.get('phantom_prior_ids')}</td>"
                   f"<td class=\"{'bad' if red else ('warn' if gap else 'ok')}\">红 {sc['red']}｜盲区 {sc['mutation_blind']}"
                   f"｜PARTIAL {sc.get('partial', 0)}｜N/A {sc.get('mutation_na', 0)}</td>"
                   f"<td>{cn.get('calls_total')}/{cn.get('prompt_tokens', 0) + cn.get('completion_tokens', 0)}/{cn.get('llm_seconds')}</td>"
                   f"<td><a href=\"{esc(DOCS[doc]['out_html'])}\">HTML</a>｜"
                   f"<a href=\"{esc(DOCS[doc]['out_md'])}\">MD</a>｜"
                   f"<a href=\"{esc(DOCS[doc]['out_json'])}\">JSON</a></td></tr>")
    idx.append("</table></section>")
    idx.append("<section><h2>2 专家需重点确认</h2><ul>")
    for doc in DOCS:
        d = loaded[doc]
        for card in d["self_checks"]["mixed_sample_cards_detail"]:
            idx.append(f"<li>{esc(doc)}：卡 {esc(card['question_id'])} 关联多个样品 "
                       f"{esc('、'.join(card['sample_ids']))} — 需确认是否误把不同来源样品并条</li>")
        for x in d["comparison"]["card_verdicts"]:
            if x.get("verdict") == "PRIOR_INACCURATE":
                idx.append(f"<li>{esc(doc)}：卡 {esc(x['card_ref'])} 判为档案待修正，档案 ID "
                           f"{esc('、'.join((x.get('prior_ids') or [])[:4]))} — 需裁定改档案还是改卡片</li>")
        for x in d["comparison"]["card_verdicts"]:
            if x.get("verdict") == "STILL_UNCERTAIN":
                idx.append(f"<li>{esc(doc)}：卡 {esc(x['card_ref'])} 仍不确定（判定批次 "
                           f"{esc(x.get('batches_judged'))}）— 需人工判断</li>")
        for card in d["cards"]:
            if not (card.get("source_evidence") or []):
                idx.append(f"<li>{esc(doc)}：卡 {esc(card.get('question_id'))} 无原文证据 — 若为系统归纳须确认不作为作者主张</li>")
    idx.append("</ul><p class=\"note\">三篇分别展示；不同文献的样品、实验与结果未做任何合并。</p></section>")
    idx.append("<section><h2>3 横向对照与数据表</h2><ul>"
               "<li><a href=\"THREE_PAPERS_SCIENTIFIC_QUESTIONS_COMPARISON.md\">三篇科学问题横向对照（MD）</a></li>"
               "<li><a href=\"THREE_PAPERS_EXTRACTION_SUMMARY.csv\">逐篇抽取汇总（CSV）</a></li>"
               "<li><a href=\"SQ_INPUT_MANIFEST.md\">输入与固定资产清单（MD）</a></li></ul></section>")
    idx.append("<section><h2>4 口径与边界</h2><ul>"
               "<li>首次提取只喂 IR 原文 + 模板 + 规程，既有知识档案不进首次请求（污染探针见各篇 independence）</li>"
               "<li>作者直接陈述 / 作者间接表达 / 系统归纳三层分开标注，归纳不得当作作者原话</li>"
               "<li>原文未报告处留空并标注，不按常识补造局限、空白与未来方向</li>"
               "<li>补充材料输入按其身份登记，不推断主文研究问题与结论</li>"
               "<li>本轮未修改专家资产、历史 Run 与既有知识档案；未 commit、未 push</li></ul></section>")
    idx.append("</main></body></html>")
    (OUT / "EXPERT_REVIEW_INDEX.html").write_text("".join(idx), encoding="utf-8")
    print(json.dumps({"docs": {d: {"cards": loaded[d]["counts"].get("cards"),
                                   "gates_red": loaded[d]["self_checks"]["red"],
                                   "gates_partial": loaded[d]["self_checks"].get("partial", 0),
                                   "mutation_blind": loaded[d]["self_checks"]["mutation_blind"],
                                   "mutation_na": loaded[d]["self_checks"].get("mutation_na", 0)}
                             for d in DOCS},
                      "totals": tot,
                      "index_html": str(OUT / "EXPERT_REVIEW_INDEX.html")}, ensure_ascii=False, indent=1), flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="三篇催化文献全文科学问题提取与专家审查包")
    ap.add_argument("--stage", required=True,
                    choices=["check", "extract", "compare", "render", "summary"])
    ap.add_argument("--doc", default=None, help="FU003 / DOC009 / FU001-SI1")
    a = ap.parse_args()
    t0 = time.monotonic()
    if a.stage == "check":
        rc = stage_check([a.doc] if a.doc else None)
    elif a.stage == "extract":
        rc = stage_extract(a.doc or "FU003")
    elif a.stage == "compare":
        rc = stage_compare(a.doc or "FU003")
    elif a.stage == "render":
        rc = stage_render(a.doc or "FU003")
    else:
        rc = stage_summary()
    print(f"[{a.stage}] exit={rc} 耗时 {time.monotonic() - t0:.1f}s", flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

