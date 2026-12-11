"""P5-S02.6 U12e — 科研可读 HTML（单一数据口径）

All numbers and rows are read from `output_s026/final_knowledge/` (the single U12c出口) and the U12d
tables generated from it, so index.html, the per-document pages, the two reports, the tables and
manifest.json share one data basis.  Nothing here re-runs extraction or re-reads historical runs.

Defects fixed (PI §U12e): blank detail pages for unprocessed files, raw JSON dumps, empty attribute
objects, scattered sample/property/value/relation rows, "p. ?" evidence, ledger/page statistics
mismatch.
"""
from __future__ import annotations

import ast
import collections
import csv
import hashlib
import json
import os
import pathlib
import re
from datetime import datetime, timezone

PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or pathlib.Path(__file__).resolve().parents[1])
S026 = pathlib.Path(os.environ.get("P5_CHAIN_DIR") or PILOT / "output_s026")
# 批次标识从批根目录名派生：页面写死上一批编号会让读者把本批真实批次的数据读成历史批次。
_m = re.fullmatch(r"output_s(\d{3})", S026.name.lower())
BATCH_ID = "S" + _m.group(1) if _m else "S026"
BATCH_SHORT = f"S{BATCH_ID[1:3]}.{BATCH_ID[3]}"
BATCH_LABEL = f"P5-{BATCH_SHORT}"
EX = pathlib.Path(os.environ.get("P5_FINAL_KNOWLEDGE_DIR") or S026 / "final_knowledge")
TABLES = EX / "tables"
HTML_DIR = S026 / "html"
REPORTS = S026 / "reports"
U12B_SRC = pathlib.Path(os.environ.get("P5_U12B_DIR") or REPORTS / "u12b_data")
# 预处理/路由台账是上游输入：跟着入口传的批根走，否则搬家后的链路读不到（交付内两处内容逐字节相同）。
PREP_ROOT = pathlib.Path(os.environ.get("P5_PREPROCESSED_DIR") or os.environ.get("P5_IR_ROOT") or S026)

PROCESSED: tuple[str, ...] = ()   # derived from出口 records, see below
TABLE_FILES = {
    "A": "A_文献基本信息", "B": "B_催化剂组成", "C": "C_催化剂制备", "D": "D_表征分析",
    "E": "E_反应条件", "F": "F_催化性能", "G": "G_科学关系与机理", "H": "H_知识缺口",
    "I": "I_作者解释与证据陈述", "J": "J_谱峰信号与归属",
}
# 逐记录事实表：凡新增承载 records 的表，都要进这里，否则该表的行在页面统计里凭空消失。
FACT_KEYS = ("B", "C", "D", "E", "F", "I", "J")


def sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def jsonl(p: pathlib.Path) -> list[dict]:
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def read_table(key: str) -> tuple[list[str], list[dict]]:
    path = TABLES / f"{TABLE_FILES[key]}.csv"
    with open(path, encoding="utf-8", newline="") as fh:
        rows = [{(k or "").lstrip("﻿"): (v if v is not None else "") for k, v in r.items()} for r in csv.DictReader(fh)]
    return list(rows[0]) if rows else [], rows


records = jsonl(EX / "records.jsonl")
relations = jsonl(EX / "relations.jsonl")
evidence = jsonl(EX / "evidence.jsonl")
unresolved = jsonl(EX / "unresolved.jsonl")
rejected = jsonl(EX / "rejected_union_rows.jsonl")
# 页面覆盖哪些文献来自出口本身：出口新增一篇文献，页面就多出它，不需要改脚本。
_in_exit = list(dict.fromkeys(str(r["document_id"]) for r in records))
_pref = [d.strip() for d in os.environ.get("P5_HTML_DOC_ORDER", "").split(",") if d.strip()]
if unknown := [d for d in _pref if d not in _in_exit]:
    raise SystemExit(f"P5_HTML_DOC_ORDER 点名了出口中不存在的文献 {unknown}；出口实际含 {_in_exit}。")
PROCESSED = tuple([d for d in _pref if d in _in_exit] + [d for d in _in_exit if d not in _pref])
if not PROCESSED:
    raise SystemExit(f"出口 {EX} 的 records.jsonl 没有任何文献行。")
chunk_gate = json.loads((EX / "chunk_gate.json").read_text(encoding="utf-8"))
coverage = json.loads((EX / "coverage_final.json").read_text(encoding="utf-8"))
final_manifest = json.loads((EX / "manifest.json").read_text(encoding="utf-8"))
tables_manifest = json.loads((TABLES / "tables_manifest.json").read_text(encoding="utf-8"))
preproc = json.loads((PREP_ROOT / "preprocessing_manifest.json").read_text(encoding="utf-8"))
routes = json.loads((PREP_ROOT / "route_plan_manifest.json").read_text(encoding="utf-8"))
u12b = json.loads((U12B_SRC / "31_u12b_summary.json").read_text(encoding="utf-8"))
u12b_conflict = json.loads((U12B_SRC / "32_u12b_conflicts.json").read_text(encoding="utf-8"))
u12b_agree = json.loads((U12B_SRC / "30_u12b_agreement.json").read_text(encoding="utf-8"))
tables = {k: read_table(k) for k in TABLE_FILES}
xlsx = TABLES / f"{BATCH_ID}_科研结构化数据表.xlsx"

DOC_META = {d["document_id"]: d for d in preproc["documents"]}
DOC_ROUTES = {p["document_id"]: p for p in routes["plans"]}

# Verbatim IR text, keyed by the same element_id the出口 anchors cite (display only, no statistics).
IR_TEXT: dict[str, dict[str, str]] = {}
IR_FILE: dict[str, str] = {}
IR_SHA: dict[str, str] = {}
IR_MISSING: list[str] = []
for _doc in PROCESSED:
    _rel = str((DOC_META.get(_doc) or {}).get("document_ir") or "").replace("\\", "/")
    if not _rel:
        IR_MISSING.append(_doc)
        continue
    _p = PILOT / _rel
    if _p.exists():
        IR_FILE[_doc] = _rel
        IR_SHA[_doc] = sha(_p)
        IR_TEXT[_doc] = {e["element_id"]: (e.get("text") or "")
                         for e in json.loads(_p.read_text(encoding="utf-8"))["elements"]}

# ---------------------------------------------------------------- state classification (PI §U12e)
STATE_RULE = {
    "已处理": "该文件的全部计划分块都跑到终态，并且终态行进入 U12c 最终有效出口（strict_gate=PASS）。",
    "部分处理": "有分块进入终态但另一部分分块未产出出口内容。",
    "处理失败": "该文件没有任何分块通过严格闸门（出口中无该文件记录）。",
    "本轮未纳入抽取范围": "PI 裁定：S02.6 收口完成前不启动剩余 9 个文献文件的批量抽取。IR 预处理与路由已完成。",
}


STATE_CLASS = {"已处理": "done", "部分处理": "part", "处理失败": "fail", "本轮未纳入抽取范围": "out"}


def doc_state(doc: str) -> str:
    if doc not in PROCESSED:
        return "本轮未纳入抽取范围"
    n_rec = sum(1 for r in records if r["document_id"] == doc)
    gated = [g for g in chunk_gate if g["chunk"].split("/")[0] == doc]
    if n_rec == 0 or not gated:
        return "处理失败"
    planned = [c for c in coverage["chunks"] if c["document_id"] == doc]
    in_exit = sum(1 for c in planned if c["status"] in ("VALID", "FAILED_WITH_PARTIAL"))
    return "已处理" if in_exit == len(planned) else "部分处理"


# ---------------------------------------------------------------- cell rendering helpers
EVIDENCE_COLS = {"证据element_id", "标题证据element_id", "DOI证据element_id"}
LONG_COLS = {"原文证据", "原文表述", "说明", "原文/语义保留", "陈述原文", "涉及性能指标",
             "研究对象（由本轮已抽取实体归纳）", "步骤", "前驱体/原料", "特征/峰", "其他已报告条件",
             "反应体系/上下文", "同证据原文的作者解释", "词条引用(registry)", "出口中的关联对象",
             "关联数值", "参数引用(parameter_refs)", "所得样品", "样品", "性能指标/对象", "主体", "客体",
             "归一属性", "数值候选", "解析依据", "备注", "制备方法", "条件", "进料组成", "溶剂", "气氛",
             "时间/时长", "时间/接触", "温度", "压力", "浓度", "表征技术", "仪器/参数", "预处理",
             "测量指标", "数值+单位", "组成/化学式（原文）", "负载量", "其他关联实体", "样品编号/名称",
             "活性组分", "载体", "助剂/改性", "角色", "条件记录", "关联任务", "关联方式", "关系",
             "限定词", "证据位置", "分块", "标题", "源文件", "DOI", "归属", "父文献", "文献编号"}
BADGE_COLS = {"知识来源类别", "信息状态", "映射状态", "严格闸门", "本轮处理状态", "IR源文件校验和一致",
              "数据出处(layer)", "行角色", "缺口类型", "原因码", "陈述类型", "客体是否落在出口记录"}
DICT_COLS = {"专家知识定义绑定", "限定词"}
BOLD_COLS = {"数值", "单位"}

ORIGIN_CLASS = {"本研究实验结果（作者陈述）": "o-this", "本研究实验结果（直接观测）": "o-this",
                "本研究实验结果（关系陈述）": "o-this", "外部文献引用": "o-ext",
                "作者解释（文内推断）": "o-interp", "作者解释（同证据原文）": "o-interp"}
BRACE = re.compile(r"^(\{.*?\})(?:（(.*?)）)?$", re.S)
ELEM = re.compile(r"[A-Za-z0-9\-]+_p\d+_e\d+[a-z]?")


def esc(v) -> str:
    return (str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


# 严格评价台账可能被入口指向历史批次（P5_U12B_DIR）：不写明数据基，读者会把上一批的评价读成本批次得分。
_U12B_LOCAL = pathlib.Path(U12B_SRC).resolve() == (REPORTS / "u12b_data").resolve()
_U12B_ARCH = " / ".join(str(k) for k in (u12b.get("summary") or {}))
_U12B_SIBLING = sorted(p.name for p in S026.glob("*_association_*.json"))
U12B_BANNER = (
    f"<p class='note'>数据基：本节严格评价数字逐字取自 U12b 对账台账 "
    f"<code class='sm'>{esc(str(U12B_SRC))}</code>（<code>31_u12b_summary.json</code> sha256 "
    f"<code class='sm'>{sha(pathlib.Path(U12B_SRC) / '31_u12b_summary.json')[:16]}…</code>），"
    f"评价对象列为 {_U12B_ARCH}。"
    + ("<b>该台账不属于本批次运行目录，因此本节是历史基线，不得读作 "
       f"{BATCH_LABEL} 批次的得分</b>。" if not _U12B_LOCAL else "该台账即本批次目录内的评价产物。")
    + (f"本批次自己的同口径对比见批根目录下的 "
       + "、".join(f"<code>{esc(n)}</code>" for n in _U12B_SIBLING) + "。"
       if (not _U12B_LOCAL and _U12B_SIBLING) else "")
    + "</p>")


def page_of(anchor: dict) -> str:
    """Anchors without an explicit `page` still carry it inside `locator` (page:2/block:3)."""
    p = anchor.get("page")
    if isinstance(p, int) and p > 0:
        return str(p)
    m = re.search(r"page[:\s]*(\d+)", str(anchor.get("locator") or ""))
    return m.group(1) if m else "—"


def chips(items: list[str], cls: str = "") -> str:
    return " ".join(f'<span class="chip {cls}">{esc(i)}</span>' for i in items) or '<span class="na">—</span>'


def binding_html(text: str) -> str:
    m = BRACE.match(text.strip())
    if not m:
        return esc(text)
    try:
        d = ast.literal_eval(m.group(1))
    except (ValueError, SyntaxError):
        return esc(text)
    term = d.get("term_id") or d.get("term") or "—"
    reg = d.get("registry_id") or "—"
    ver = d.get("registry_version") or ""
    status = m.group(2) or d.get("mapping_status") or ""
    title = f"registry={reg} version={ver}" + (f" {status}" if status else "")
    return (f'<span class="chip term" title="{esc(title)}">{esc(term)}'
            f'<i>{esc(reg)}{("/" + esc(ver)) if ver else ""}</i>'
            f'{("<b>" + esc(status) + "</b>") if status else ""}</span>')


def qualifier_html(text: str) -> str:
    if not text.strip().startswith("{"):
        return esc(text)
    try:
        d = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return esc(text)
    if not d:
        return '<span class="na">出口中该关系无限定词（qualifiers={}）</span>'
    return "".join(f'<div class="kv"><span>{esc(k)}</span><em>{esc(v)}</em></div>' for k, v in d.items())


def cell_html(col: str, val: str, doc: str | None = None) -> str:
    v = (val or "").strip()
    if not v:
        return '<td class="empty"><span class="na" title="出口未给出该字段">—</span></td>'
    if col in DICT_COLS:
        return f"<td>{binding_html(v) if col == '专家知识定义绑定' else qualifier_html(v)}</td>"
    if col in EVIDENCE_COLS:
        return "<td>" + " ".join(ev_refs(x.strip(), doc)
                                 for x in re.split(r"[;；、]", v) if x.strip()) + "</td>"
    if col == "证据位置":
        return f'<td class="mono">{esc(v)}</td>'
    if col in BADGE_COLS:
        cls = ORIGIN_CLASS.get(v, "")
        return f'<td><span class="badge {cls}">{esc(v)}</span></td>'
    if col in BOLD_COLS:
        return f'<td class="num"><b>{esc(v)}</b></td>'
    if len(v) > 220:
        head = v[:220]
        return (f'<td class="clip"><details><summary>{esc(head)}…<span class="more">展开（共 '
                f'{len(v)} 字）</span></summary><p>{esc(v)}</p></details></td>')
    if "\n" in v:
        return f'<td class="wrapcell">{esc(v).replace(chr(10), "<br>")}</td>'
    return f"<td>{esc(v)}</td>"


def row_anchor(row: dict) -> str:
    rid = row.get("记录ID") or row.get("关系ID") or ""
    return f' id="row-{esc(rid)}"' if rid else ""


def table_html(key: str, doc: str | None = None, limit: int | None = None) -> str:
    cols, rows = tables[key]
    if doc is not None:
        rows = [r for r in rows if r.get("文献编号") == doc]
    total = len(rows)
    if limit:
        rows = rows[:limit]
    if not rows:
        return f'<p class="note">本表在出口中没有该文献的行（0 行）。缺口说明见「知识缺口」一节。</p>'
    src = tables_manifest["tables"].get(key, {}).get("source", "")
    parts = [f'<div class="tblwrap"><table class="grid"><caption>{esc(TABLE_FILES[key])} · '
             f'本页 {total} 行<span class="src">数据源：{esc(src)}</span></caption><thead><tr>'
             + "".join(f"<th>{esc(c)}</th>" for c in cols) + "</tr></thead><tbody>"]
    for r in rows:
        origin = ORIGIN_CLASS.get(r.get("知识来源类别", ""), "")
        parts.append(f"<tr{row_anchor(r)} class='{origin}'>"
                     + "".join(cell_html(c, r.get(c, ""), doc) for c in cols) + "</tr>")
    parts.append("</tbody></table></div>")
    if limit and total > limit:
        parts.append(f'<p class="note">页面只展示前 {limit} 行；该文献共 {total} 行，'
                     f'完整内容见 <a href="{esc(XLSX_REL)}">Excel 数据表</a> 与 '
                     f'<a href="{esc(TABLES_REL)}">{esc(TABLE_FILES[key])}.csv/.jsonl</a>。</p>')
    return "".join(parts)


def gap_note(col: str) -> str:
    return tables_manifest["known_empty_columns"].get(col, "")


# ---------------------------------------------------------------- evidence index (section 11)
EV = collections.defaultdict(lambda: {"pages": set(), "locators": set(), "types": set(),
                                      "excerpt": "", "rows": []})
for e in evidence:
    k = e["element_id"]
    d = EV[k]
    if e.get("page"):
        d["pages"].add(str(e["page"]))
    loc = str(e.get("locator") or "")
    if loc:
        d["locators"].add(loc)
    if e.get("element_type"):
        d["types"].add(e["element_type"])
    if len(str(e.get("element_text_excerpt") or "")) > len(d["excerpt"]):
        d["excerpt"] = str(e["element_text_excerpt"] or "")
    d["rows"].append((e["row_uid"].split("|")[-1], e["row_identity"]))

anchor_pages: dict[str, str] = {}
for r in records:
    for a in r.get("anchors") or []:
        anchor_pages[a.get("element_id")] = page_of(a)
for rel in relations:
    for a in rel.get("anchors") or []:
        anchor_pages.setdefault(a.get("element_id"), page_of(a))

CARD_IDS: dict[str, set[str]] = collections.defaultdict(set)
for e in evidence:
    CARD_IDS[e["document_id"]].add(e["element_id"])

NO_CARD = "该元素在出口中没有证据行，故无回链卡片"


def ev_ref(eid: str, doc: str | None) -> str:
    """Link to the section-10 card only when the出口 actually records evidence for it."""
    if not eid:
        return '<span class="na">—</span>'
    if doc and eid in CARD_IDS.get(doc, ()):
        return f'<a class="evlink" href="#ev-{esc(eid)}">{esc(eid)}</a>'
    return (f'<span class="evplain">{esc(eid)}</span>'
            f'<span class="sm na">（{NO_CARD}）</span>')


def ev_refs(text: str, doc: str | None) -> str:
    """Render a cell of element ids: real ids become links or plain text, notes stay as written."""
    out, last = [], 0
    for m in ELEM.finditer(text or ""):
        out.append(esc(text[last:m.start()]))
        out.append(ev_ref(m.group(0), doc))
        last = m.end()
    if not out:
        t = (text or "").strip()
        if t and re.fullmatch(r"[\w.\-]+", t):      # other IR id schemes (para_00001 等)
            return ev_ref(t, doc)
        return t and esc(t) or '<span class="na">—</span>'
    out.append(esc(text[last:]))
    return "".join(out)


def no_card_ids(doc: str) -> list[str]:
    """Element ids cited by this document's table cells but absent from evidence.jsonl."""
    cited: set[str] = set()
    for key in TABLE_FILES:
        cols, rows = tables[key]
        for r in rows:
            if r.get("文献编号") != doc:
                continue
            for c in cols:
                if c not in EVIDENCE_COLS:
                    continue
                for part in re.split(r"[;；、]", r.get(c, "") or ""):
                    part = part.strip()
                    cited.update(ELEM.findall(part))
                    if part and re.fullmatch(r"[\w.\-]+", part):
                        cited.add(part)
    return sorted(cited - CARD_IDS.get(doc, set()))


def evidence_html_section(doc: str) -> str:
    ids = sorted({e["element_id"] for e in evidence if e["document_id"] == doc})
    body = []
    for eid in ids:
        d = EV[eid]
        page = (d["pages"] or {anchor_pages.get(eid, "—")}).pop()
        loc = "; ".join(sorted(d["locators"])) or "—"
        rows = list(dict.fromkeys(d["rows"]))
        excerpt = d["excerpt"]
        ir_txt = (IR_TEXT.get(doc) or {}).get(eid, "").strip()
        if ir_txt:
            main = ir_txt if len(ir_txt) <= 1200 else ir_txt[:1200] + " …（截断，完整元素见 IR）"
            text_html = (f'<div class="evlabel">IR 逐字原文（{esc(IR_FILE.get(doc, "document_ir"))} · '
                         f'同一 element_id，未改动）</div><p class="evtext">{esc(main)}</p>'
                         f'<details><summary>出口 evidence.jsonl 存储的匹配串'
                         f'<span class="more">展开</span></summary>'
                         f'<p>{esc(excerpt if len(excerpt) <= 1200 else excerpt[:1200] + " …")}</p></details>')
        else:
            clipped = excerpt if len(excerpt) <= 900 else excerpt[:900] + " …（截断，完整元素见 IR）"
            text_html = (f'<div class="evlabel">出口存储串（IR 中未找到该元素文本）</div>'
                         f'<p class="evtext">{esc(clipped)}</p>')
        body.append(
            f'<div class="evcard" id="ev-{esc(eid)}"><div class="evhead"><b class="mono">{esc(eid)}</b>'
            f'<span class="badge">第 {esc(page)} 页</span><span class="mono sm">{esc(loc)}</span>'
            f'<span class="badge">{esc("/".join(sorted(d["types"])) or "类型未记录")}</span>'
            f'<span class="badge">{len(rows)} 行引用</span></div>'
            + text_html +
            f'<div class="backrow">引用该元素的行：'
            + " ".join(f'<a class="rowlink" href="#row-{esc(i)}">{esc(lbl)}</a>' for i, lbl in rows[:24])
            + ("…" if len(rows) > 24 else "") + "</div></div>")
    miss = no_card_ids(doc)
    return (f'<p class="note">本出口共 {len(ids)} 个被引用的原文元素（IR element 级）。'
            f'页码来自锚点；锚点未带页码时从 locator 的 <code>page:N</code> 解析，'
            f'因此本页不出现"页码未知"占位符。逐行原文引用见各表「原文证据 / 证据位置」列。</p>'
            '<p class="note"><b>证据文本口径（如实披露）</b>：出口 <code>evidence.jsonl</code> 与各表'
            '「原文证据 / 原文表述」列存储的是<b>锚点匹配用归一化串</b>（去除空白并转小写），'
            '所以直接阅读时字间无空格。本节卡片按<b>同一 element_id</b> 精确回显 IR 逐字原文'
            '（未做任何改写、补全或模糊匹配），归一化存储串折叠保留在原卡片内。'
            '该归一化发生在上游证据生成阶段，本次收口不改写出口数据，已登记为待 PI 裁定的发现'
            '（见 <code>html_manifest.json</code> 的 <code>findings</code>）。'
            '各表单元格仍按出口原样显示，需要逐字原文时点击该行的 element_id 跳到本节卡片核对。</p>'
            + (f'<p class="note">另有 {len(miss)} 个 element_id 被本页表格引用，但在出口 evidence.jsonl '
               f'中没有证据行（多为标题、DOI 等文献元信息：本轮没有为它们生成抽取记录）。'
               f'这些标识符按纯文本显示、不生成回链卡片，样例：'
               f'<span class="mono sm">{esc("、".join(miss[:6]))}{"…" if len(miss) > 6 else ""}</span>。</p>'
               if miss else "")
            + "".join(body))


def binding_section(doc: str) -> str:
    hit = collections.Counter()
    terms = collections.defaultdict(list)
    for key in FACT_KEYS:
        for r in tables[key][1]:
            if r.get("文献编号") != doc:
                continue
            m = BRACE.match((r.get("专家知识定义绑定") or "").strip())
            if m:
                d = ast.literal_eval(m.group(1))
                status = m.group(2) or ""
                hit[status] += 1
                terms[(d.get("registry_id"), d.get("term_id"))].append(r.get("记录ID") or r.get("关系ID"))
            elif (r.get("专家知识定义绑定") or "").strip():
                hit["无结构化定义（仅有表述）"] += 1
    unmapped = sum(1 for key in FACT_KEYS for r in tables[key][1]
                   if r.get("文献编号") == doc and r.get("映射状态") == "UNMAPPED_CANDIDATE")
    registry_rows = []
    for (reg, term), ids in sorted(terms.items(), key=lambda x: (str(x[0][0]), str(x[0][1]))):
        registry_rows.append((reg or "—", term or "—", len(ids), "、".join(i for i in ids if i)[:120]))
    body = [f'<p class="note">本列显示每条已抽取记录与专家知识定义（registry 词条）的绑定情况；'
            f'绑定状态来自出口 <code>vocabulary_ref</code> + <code>mapping_status</code>，'
            f'未匹配的候选（UNMAPPED_CANDIDATE，共 {unmapped} 行）不猜测别名、不强行合并。</p>',
            "<table class='mini'><thead><tr><th>映射状态</th><th>行数</th></tr></thead><tbody>"]
    for k, v in hit.most_common():
        body.append(f"<tr><td>{esc(k or '—')}</td><td class='num'>{v}</td></tr>")
    body.append("</tbody></table>")
    if registry_rows:
        body.append("<table class='mini'><thead><tr><th>registry_id</th><th>term_id</th>"
                    "<th>绑定行数</th><th>记录ID</th></tr></thead><tbody>")
        for reg, term, n, ids in registry_rows:
            body.append(f"<tr><td>{esc(reg)}</td><td class='mono'>{esc(term)}</td>"
                        f"<td class='num'>{n}</td><td class='mono sm'>{esc(ids)}</td></tr>")
        body.append("</tbody></table>")
    return "".join(body)


PROVENANCE_SECTIONS: dict[str, tuple[str, str]] = {}


def provenance_section(doc: str) -> str:
    gated = [g for g in chunk_gate if g["chunk"].split("/")[0] == doc]
    cov = [c for c in coverage["chunks"] if c["document_id"] == doc]
    parts = ["<table class='mini'><thead><tr><th>分块</th><th>首抽终态</th><th>知识层数</th>"
             "<th>并集Records</th><th>并集Relations</th><th>并集未解决</th><th>可引用元素</th>"
             "<th>严格闸门</th><th>闸门判定</th><th>采纳/拒绝补充轮</th></tr></thead><tbody>"]
    for g in gated:
        parts.append(f"<tr><td class='mono sm'>{esc(g['chunk'])}</td>"
                     f"<td><span class='badge'>{esc(g['first_pass_status'])}</span></td>"
                     f"<td class='num'>{g['layers']}</td><td class='num'>{g['records_in_union']}</td>"
                     f"<td class='num'>{g['relations_in_union']}</td>"
                     f"<td class='num'>{g['unresolved_in_union']}</td>"
                     f"<td class='num'>{g['citable_elements']}</td>"
                     f"<td><span class='badge {'ok' if g['strict_gate']=='PASS' else 'bad'}'>"
                     f"{esc(g['strict_gate'])}</span></td>"
                     f"<td class='mono sm'>{esc(g['gate_step'])}</td>"
                     f"<td class='num'>{g['rounds_retained']}/{g['rejected_rounds']}</td></tr>")
    parts.append("</tbody></table>")
    lin = collections.Counter()
    for c in cov:
        for k, v in (c.get("lineage_rows") or {}).items():
            lin[k] += v
    if not lin:
        for r in records:
            if r["document_id"] == doc:
                lin["+".join(dict.fromkeys(r.get("lineage") or [])) or "（无 lineage 字段）"] += 1
    parts.append("<p class='note'>数据来源层（lineage）分布 — <code>first_pass</code> 首轮抽取、"
                 "<code>repair_recovery</code> 自动恢复、<code>directed_R1/R2</code> 定向补充轮："
                 "</p><table class='mini'><thead><tr><th>lineage</th><th>行数</th></tr></thead><tbody>")
    for k, v in lin.most_common():
        parts.append(f"<tr><td class='mono sm'>{esc(k)}</td><td class='num'>{v}</td></tr>")
    parts.append("</tbody></table>")
    src = final_manifest["sources"]
    parts.append("<p class='note'>运行来源（只读，不改写历史）："
                 f"<br>首轮抽取 run <code>{esc(src['first_pass']['run'])}</code>"
                 f" manifest_sha256 <code>{esc(src['first_pass']['manifest_sha256'][:16])}…</code>"
                 f"<br>自动恢复 <code>{esc(src['repair_recovery']['dir'].split(chr(92))[-1])}</code>"
                 f" manifest_sha256 <code>{esc(src['repair_recovery']['manifest_sha256'][:16])}…</code>"
                 + "".join(f"<br>定向补充轮 {i+1} <code>{esc(d['dir'].split(chr(92))[-1])}</code>"
                           f" sha <code>{esc(d['manifest_sha256'][:16])}…</code>"
                           for i, d in enumerate(src["directed_rounds"]))
                 + "</p>")
    parts.append(f"<p class='note'>结构契约 version <code>{esc(src['schema_version'])}</code>；"
                 f"校验器 <code>{esc(src['validator'])}</code>（未修改）。"
                 f"本页面所有统计均可由 <code>{esc(str(EX))}</code> 下的 jsonl 重算，"
                 f"出口 manifest sha256 <code>{esc(final_manifest_sha[:16])}…</code>。</p>")
    if doc in IR_TEXT:
        ids = {e["element_id"] for e in evidence if e["document_id"] == doc}
        have = sum(1 for i in ids if IR_TEXT[doc].get(i, "").strip())
        parts.append(f"<p class='note'>IR 输入文件：<code>{esc(IR_FILE[doc])}</code>"
                     f"（sha256 <code>{esc(IR_SHA[doc][:16])}…</code>，只读）。"
                     f"第 11 节 {len(ids)} 个被引用元素中有 {have} 个可按同一 element_id "
                     f"回显 IR 逐字原文；IR 仅用于原文显示，不参与任何统计或计数。</p>")
    return "".join(parts)


def overview_cards(doc: str) -> str:
    a = [r for r in tables["A"][1] if r.get("文献编号") == doc][0]
    n_rec = int(a["有效Records"])
    n_rel = int(a["有效Relations"])
    cnt = collections.Counter()
    for key in FACT_KEYS:
        cnt[key] = sum(1 for r in tables[key][1] if r.get("文献编号") == doc)
    org = collections.Counter(r.get("知识来源类别", "") for key in FACT_KEYS
                              for r in tables[key][1] if r.get("文献编号") == doc and r.get("知识来源类别"))
    items = [("B 催化剂组成/样品", cnt["B"]), ("C 催化剂制备", cnt["C"]), ("D 表征分析", cnt["D"]),
             ("E 反应条件", cnt["E"]), ("F 催化性能/数值", cnt["F"]), ("I 作者解释与证据陈述", cnt["I"]),
             ("J 谱峰信号与归属", cnt["J"]),
             ("G 科学关系", n_rel), ("H 知识缺口",
                                    sum(1 for r in tables["H"][1] if r.get("文献编号") == doc)),
             ("证据元素", len({e["element_id"] for e in evidence if e["document_id"] == doc}))]
    sec_of = {"B": "2", "C": "3", "D": "4", "E": "5", "F": "6", "G": "7", "H": "10", "I": "8",
              "J": "9", "EV": "11"}
    cards = "".join(
        f'<a class="card" href="#sec-{sec_of["EV" if label.startswith("证据") else label[0]]}">'
        f'<b>{v}</b><span>{esc(label)}</span></a>' for label, v in items)
    legend = "".join(f'<span class="badge {ORIGIN_CLASS.get(k, "")}">{esc(k)} · {v}</span>'
                     for k, v in org.most_common())
    return (f'<div class="cards">{cards}</div><p class="note">知识来源构成（区分本研究实验结果 / '
            f'外部文献引用 / 作者解释）：{legend}</p>')


SECTIONS = [
    ("1", "文献基本信息", "Document identity"),
    ("2", "催化剂组成与样品", "Catalyst composition &amp; samples"),
    ("3", "催化剂制备", "Preparation"),
    ("4", "表征分析", "Characterization"),
    ("5", "反应条件", "Reaction conditions"),
    ("6", "催化性能", "Catalytic performance"),
    ("7", "科学关系与机理", "Relations &amp; mechanism"),
    ("8", "作者解释与证据陈述", "Author interpretation &amp; claims"),
    ("9", "谱峰信号与归属", "Peak signals &amp; assignment"),
    ("10", "知识缺口", "Knowledge gaps"),
    ("11", "证据回链", "Evidence anchors"),
    ("12", "专家知识绑定", "Expert-knowledge binding"),
    ("13", "运行与数据口径", "Run provenance &amp; data basis"),
]

CSS = """
:root{--bd:#d7dce3;--mut:#66707f;--fg:#12171f;--bg:#f6f7f9;--ac:#1f5fbf;--warn:#b25a00;--bad:#b3261e}
*{box-sizing:border-box}body{margin:0;font:14px/1.6 "Segoe UI","Microsoft YaHei",system-ui,sans-serif;
color:var(--fg);background:var(--bg)}
header.top{background:#0f1720;color:#fff;padding:14px 22px}
header.top h1{margin:0;font-size:19px}header.top .sub{color:#9fb0c4;font-size:12.5px;margin-top:4px}
.wrap{display:flex;align-items:flex-start;gap:18px;padding:18px;max-width:1780px;margin:0 auto}
nav.side{position:sticky;top:14px;flex:0 0 236px;background:#fff;border:1px solid var(--bd);
border-radius:10px;padding:12px}nav.side ol{margin:0;padding-left:18px}
nav.side a{color:var(--ac);text-decoration:none;display:block;font-size:13px}
nav.side a span{color:var(--mut);font-size:11px;display:block;margin-bottom:6px}
main{flex:1 1 auto;min-width:0}
section.card{background:#fff;border:1px solid var(--bd);border-radius:10px;padding:14px 16px;margin:0 0 16px}
section>h2{margin:0 0 4px;font-size:16.5px;border-bottom:2px solid var(--ac);padding-bottom:6px}
section>h2 em{font-style:normal;color:var(--mut);font-weight:400;font-size:12.5px;margin-left:8px}
h3{font-size:14px;margin:14px 0 6px}
.note{color:var(--mut);font-size:12.5px;margin:6px 0}
.tblwrap{overflow:auto;max-height:720px;border:1px solid var(--bd);border-radius:8px;margin-top:8px}
table.grid{border-collapse:collapse;font-size:12.3px;width:max-content;min-width:100%}
table.grid caption{text-align:left;font-weight:600;padding:6px 8px;background:#eef2f7;
position:sticky;top:0;z-index:3}
table.grid caption .src{font-weight:400;color:var(--mut);font-size:11.5px;margin-left:10px}
table.grid th{position:sticky;top:32px;background:#f3f5f8;border-bottom:1px solid var(--bd);
padding:6px;white-space:nowrap;text-align:left;font-size:12px;z-index:2}
table.grid td{border-bottom:1px solid #eceff3;padding:6px;vertical-align:top}
.hscroll{overflow-x:auto;margin:8px 0}
table.mini{border-collapse:collapse;font-size:12.5px}
table.mini th,table.mini td{border:1px solid var(--bd);padding:5px 8px;text-align:left}
table.mini{table-layout:auto}
table.mini th{white-space:nowrap}
table.mini td{overflow-wrap:normal;word-break:normal}
table.mini td:first-child{min-width:6.5em}
main{min-width:0}section.card{min-width:0}
table.mini th{background:#f3f5f8}
td.num{text-align:right;font-variant-numeric:tabular-nums}td.mono,.mono{font-family:ui-monospace,Consolas,monospace}
.sm{font-size:11.5px}.wrapcell{white-space:normal;max-width:420px}
td.empty .na{color:#aab3bf}
.badge{display:inline-block;background:#eef2f7;border:1px solid var(--bd);border-radius:11px;
padding:1px 7px;font-size:11.5px;white-space:nowrap}
.badge.o-this{background:#e8f3ea;border-color:#b9d9c1}
.badge.o-ext{background:#fdf1e3;border-color:#e8cfa4}
.badge.o-interp{background:#eeeafb;border-color:#c9c0ef}
.badge.ok{background:#e8f3ea;border-color:#b9d9c1}.badge.bad{background:#fbe9e7;border-color:#eab8b1}
.chip{display:inline-block;background:#f1f4f8;border:1px solid var(--bd);border-radius:5px;
padding:1px 6px;margin:1px 3px 1px 0;font-size:12px}
.chip.term i{color:var(--mut);font-style:normal;font-size:10.5px;margin-left:5px}
.chip.term b{color:var(--warn);font-weight:600;font-size:10.5px;margin-left:5px}
.evlink{color:var(--ac);text-decoration:none;font-family:ui-monospace,Consolas,monospace;font-size:11.8px}
.evlink:hover{text-decoration:underline}
details summary{cursor:pointer;list-style:none}details summary::-webkit-details-marker{display:none}
details .more{color:var(--ac);font-size:11px;margin-left:6px}details p{background:#fbfcfe;
border-left:3px solid var(--ac);padding:6px 8px;margin:6px 0;white-space:pre-wrap;overflow-wrap:anywhere}
.evcard{border:1px solid var(--bd);border-radius:8px;padding:9px 11px;margin:8px 0;background:#fff}
.evhead{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.evtext{margin:6px 0;white-space:pre-wrap;color:#22303f;font-size:12.6px;overflow-wrap:anywhere}
.evlabel{font-size:11px;color:var(--mut);margin:7px 0 2px}
.backrow{font-size:11.8px;color:var(--mut)}
.rowlink{margin:0 4px 0 0;font-family:ui-monospace,Consolas,monospace;overflow-wrap:anywhere}
.chip,.evlink{overflow-wrap:anywhere}
.evplain{font-family:ui-monospace,Consolas,monospace;font-size:11.8px;color:#42566b}
.na{color:#aab3bf}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(168px,1fr));gap:9px;margin:8px 0}
a.card{display:block;background:#fff;border:1px solid var(--bd);border-radius:9px;padding:9px 11px;
text-decoration:none;color:var(--fg)}a.card b{display:block;font-size:20px;color:var(--ac)}
a.card span{font-size:12px;color:var(--mut)}
table.docs{border-collapse:collapse;font-size:12.8px;background:#fff;
width:100%;min-width:1090px;table-layout:fixed}
table.docs th,table.docs td{border:1px solid var(--bd);padding:6px 8px;vertical-align:top;
text-align:left;overflow-wrap:anywhere;word-break:normal}
table.docs th{background:#f3f5f8;position:sticky;top:0;z-index:1;white-space:nowrap;
vertical-align:middle}
table.docs td.st{white-space:normal;line-height:1.35}
.st{font-weight:600;white-space:nowrap}.st.done{color:#1a7f37}.st.part{color:var(--warn)}
.st.fail{color:var(--bad)}.st.out{color:var(--mut)}
footer{color:var(--mut);font-size:12px;padding:16px 22px 34px;max-width:1780px;margin:0 auto}
code{background:#f1f4f8;padding:1px 4px;border-radius:4px;font-size:12px}
ul.tight{margin:6px 0;padding-left:20px}
.mono{overflow-wrap:anywhere}
.fname{display:-webkit-box;-webkit-line-clamp:2;line-clamp:2;-webkit-box-orient:vertical;
overflow:hidden;max-width:150px}
@media (max-width:1000px){.wrap{flex-direction:column;align-items:stretch}nav.side{position:static;flex:none;width:100%}
nav.side ol{display:grid;grid-template-columns:1fr 1fr;column-gap:14px}
section.card{padding:11px 12px}}
"""

XLSX_REL = f"../final_knowledge/tables/{BATCH_ID}_科研结构化数据表.xlsx"   # used from html/ and reports/
XLSX_REL_INDEX = f"final_knowledge/tables/{BATCH_ID}_科研结构化数据表.xlsx"   # used from index.html
TABLES_REL = "../final_knowledge/tables/"
final_manifest_sha = sha(EX / "manifest.json")


def page(title: str, sub: str, nav: str, body: str, home: str = "../index.html") -> str:
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)}</title><style>{CSS}</style></head><body>
<header class="top"><h1>{esc(title)}</h1><div class="sub">{sub}</div></header>
<div class="wrap"><nav class="side">{nav}</nav><main>{body}</main></div>
<footer>数据口径：<code>{esc(str(EX))}</code>（U12c 最终有效出口）。
本页所有行数与统计均由该出口的 jsonl 重算，并与 <code>tables/tables_manifest.json</code> 对账。
数据口径时间 {esc((final_manifest.get("created_at") or "（出口未记录时间）")[:16].replace("T", " ") + " UTC")}。</footer></body></html>"""


def doc_nav(doc: str) -> str:
    li = "".join(f'<li><a href="#sec-{n}">{esc(t)}<span>{en}</span></a></li>'
                 for n, t, en in SECTIONS)
    return (f'<h3 style="margin-top:0">{esc(doc)}</h3>'
            f'<p class="note"><a href="../index.html">← 返回总览 index.html</a><br>'
            f'<a href="{XLSX_REL}">Excel 科研数据表</a><br>'
            f'<a href="../final_knowledge/manifest.json">出口 manifest.json</a><br>'
            f'<a href="../reports/科学质量评价报告.html">科学质量评价报告</a><br>'
            f'<a href="../reports/知识覆盖与补充抽取报告.html">知识覆盖与补充抽取报告</a></p>'
            f'<ol>{li}</ol>')


def build_doc_page(doc: str) -> str:
    a = [r for r in tables["A"][1] if r.get("文献编号") == doc][0]
    meta = DOC_META[doc]
    counts = meta.get("counts") or {}
    st = doc_state(doc)
    secs = []

    def sec(num: str, title: str, en: str, inner: str):
        secs.append(f'<section class="card" id="sec-{num}"><h2>{num}. {esc(title)} <em>{en}</em></h2>{inner}</section>')

    sec("1", "文献基本信息", "Document identity",
        f"<table class='mini'><tbody>"
        f"<tr><th>文献编号</th><td>{esc(doc)}</td></tr>"
        f"<tr><th>标题</th><td>{esc(a.get('标题'))}　证据 {ev_refs(a.get('标题证据element_id'), doc)}</td></tr>"
        f"<tr><th>归属</th><td>{esc(a.get('归属'))}　父文献：{esc(a.get('父文献'))}</td></tr>"
        f"<tr><th>DOI</th><td>{esc(a.get('DOI') or '出口未抽得 DOI')}　"
        f"证据 {ev_refs(a.get('DOI证据element_id'), doc)}</td></tr>"
        f"<tr><th>源文件</th><td class='mono sm'>{esc(meta.get('path'))}</td></tr>"
        f"<tr><th>IR 校验</th><td>{esc(a.get('IR源文件校验和一致'))}（bytes {meta.get('actual_bytes')}，"
        f"sha256 <code>{str(meta.get('actual_sha256'))[:16]}…</code>）；页数 {meta.get('page_count') or '未记录'}；"
        f"元素 {counts.get('elements')}（文本 {counts.get('text_elements')}、表格 "
        f"{counts.get('table_elements')}、图片 {counts.get('image_elements')}）</td></tr>"
        f"<tr><th>预处理限制</th><td>{esc('; '.join(meta.get('limitations') or []) or '无')}</td></tr>"
        f"<tr><th>研究对象</th><td>{esc(a.get('研究对象（由本轮已抽取实体归纳）'))}</td></tr>"
        f"<tr><th>本轮处理状态</th><td><span class='badge ok'>{esc(st)}</span> — {esc(STATE_RULE[st])}</td></tr>"
        f"<tr><th>出口规模</th><td>有效 Records {a['有效Records']} · Relations {a['有效Relations']} · "
        f"证据行 {a['证据行']} · 知识缺口行 {a['知识缺口行']}</td></tr>"
        f"<tr><th>备注</th><td>{esc(a.get('备注') or '无')}</td></tr></tbody></table>")

    sec("2", "催化剂组成与样品", "Catalyst composition & samples",
        overview_cards(doc) + table_html("B", doc)
        + f"<p class='note'>「负载量」列本轮全部为空，原因（不擅自填充）：{esc(gap_note('B.负载量'))}</p>")
    sec("3", "催化剂制备", "Preparation", table_html("C", doc))
    sec("4", "表征分析", "Characterization",
        table_html("D", doc)
        + f"<p class='note'>「数值+单位」列为空的行，其原因是：{esc(gap_note('D.数值+单位'))}</p>")
    sec("5", "反应条件", "Reaction conditions", table_html("E", doc))
    sec("6", "催化性能", "Catalytic performance",
        "<p class='note'>数值只来自出口中该行的 <code>raw_value/raw_unit</code>、原文表述或归一标签中"
        "唯一可判定的带单位数值；同一行存在多个候选时不指定单一值（见「解析依据 / 数值候选」两列）。"
        "凡有明确关系或字段引用才关联样品与条件，否则标注「无关系边、无字段引用」。</p>"
        + table_html("F", doc))
    sec("7", "科学关系与机理", "Relations & mechanism",
        table_html("G", doc, limit=140))
    sec("8", "作者解释与证据陈述", "Author interpretation & claims", table_html("I", doc))
    sec("9", "谱峰信号与归属", "Peak signals & assignment",
        "<p class='note'>本节行来自出口里的 <code>PeakSignal</code> 记录本身（核种、峰标签、归属、归属依据"
        "等字段原样显示）；出口未抽得化学位移时明确写「本轮未抽得数值」，不按谱图猜测。"
        "「sample_ref落点记录类型」列显示该字段引用实际指向的记录类型——若指向的并非样品记录，"
        "此处如实标出，不把它当作样品身份。</p>" + table_html("J", doc))
    sec("10", "知识缺口", "Knowledge gaps",
        "<p class='note'>缺口分三类来源：抽取阶段显式未解决（含原因码）、覆盖检查未满足的定向任务、"
        "以及未通过严格闸门而被排除出出口的行。文献本身未报告的信息记为缺口，不虚构补全。</p>"
        + table_html("H", doc, limit=140))
    sec("11", "证据回链", "Evidence anchors", evidence_html_section(doc))
    sec("12", "专家知识绑定", "Expert-knowledge binding", binding_section(doc))
    sec("13", "运行与数据口径", "Run provenance & data basis", provenance_section(doc))

    sub = (f"{esc(doc)} · {esc(a.get('标题'))} — 知识增强文献结构化最终成果（{BATCH_LABEL} U12e）")
    return page(f"{doc} 科研结构化知识页面", sub, doc_nav(doc), "".join(secs))


def build_index() -> str:
    rows = []
    state_counts = collections.Counter()
    for a in tables["A"][1]:
        doc = a["文献编号"]
        st = doc_state(doc)
        state_counts[st] += 1
        meta = DOC_META[doc]
        counts = meta.get("counts") or {}
        rp = DOC_ROUTES.get(doc) or {}
        rpc = rp.get("matched_profile_counts") or {}
        cls = {"已处理": "done", "部分处理": "part", "处理失败": "fail", "本轮未纳入抽取范围": "out"}[st]
        if doc in PROCESSED:
            idcell = (f"<b><a class='dl' href='html/{esc(doc)}.html'>{esc(doc)}</a></b>"
                      f"<br><span class='sm'>详情页</span>")
        else:
            idcell = (f"<b>{esc(doc)}</b><br><span class='sm na' style='color:var(--mut)'>"
                      f"本轮未抽取<br>无详情页</span>")
        rows.append(
            f"<tr data-doc='{esc(doc)}'><td>{idcell}</td>"
            f"<td class='st {cls}'>{esc(st)}</td>"
            f"<td>{esc(a.get('标题'))}<br><span class='sm' style='color:var(--mut)'>"
            f"归属 {esc(a.get('归属'))} · 父文献 {esc(a.get('父文献'))}</span></td>"
            f"<td class='mono sm'><span class='fname' title=\"完整文件名见 A_文献基本信息.csv 的「源文件」列\">{esc(meta.get('path').split('/')[-1])}</span><br>"
            f"IR 元素 {counts.get('elements')} / 表格 {counts.get('table_elements')} / "
            f"图片 {counts.get('image_elements')}</td>"
            f"<td class='num'>{esc(a.get('有效Records'))}</td><td class='num'>{esc(a.get('有效Relations'))}</td>"
            f"<td class='num'>{esc(a.get('证据行'))}</td><td class='num'>{esc(a.get('知识缺口行'))}</td>"
            f"<td class='num'>{rp.get('route_count', '—')}<br><span class='sm' style='color:var(--mut)'>"
            + " ".join(f"{k.split('_')[0]}:{v}" for k, v in sorted(rpc.items())) + "</span></td></tr>")
    tot_rec, tot_rel = len(records), len(relations)
    n_all = len(tables["A"][1])
    n_pages = len(PROCESSED)
    n_out = sum(1 for r in tables["A"][1] if r["本轮处理状态"] == "本轮未纳入抽取范围")
    n_done = sum(1 for r in tables["A"][1] if r["本轮处理状态"] == "已处理")
    n_sheets = len(tables_manifest.get("xlsx_sheets") or []) or "—"
    badge_line = "　".join(
        f"<span class='st {STATE_CLASS[k]}'>{k} {v}</span>" for k, v in state_counts.items())
    cards = "".join(
        f'<a class="card" href="final_knowledge/tables/{esc(TABLE_FILES[k])}.csv">'
        f'<b>{len(tables[k][1])}</b><span>{esc(TABLE_FILES[k])}</span></a>'
        for k in sorted(TABLE_FILES))
    body = f"""
<section class="card" id="sec-overview"><h2>总览 · Overview<em>{n_all} 个文献文件的处理状态与出口规模</em></h2>
<p class="note">状态判定：{esc('；'.join(f"{k}＝{v}" for k, v in STATE_RULE.items()))}</p>
<p>{badge_line}</p>
<p class="note">本轮完成处理的文件共 {n_done} 个，出口规模：Records {tot_rec} · Relations {tot_rel} ·
证据行 {len(evidence)} · 未解决 {len(unresolved)} · 被严格闸门排除的行 {len(rejected)}。
其余 {n_out} 个文件按 PI 裁定未启动批量抽取（IR 与路由已就绪，见下表路由列）。</p>
<div class="cards">{cards}
<a class="card" href="{XLSX_REL_INDEX}"><b>{n_sheets}</b><span>Excel 科研结构化数据表（{n_sheets} 个工作表）</span></a>
<a class="card" href="reports/科学质量评价报告.html"><b>U12b</b><span>科学质量评价报告</span></a>
<a class="card" href="reports/知识覆盖与补充抽取报告.html"><b>U11</b><span>知识覆盖与定向补充抽取报告</span></a>
<a class="card" href="final_knowledge/manifest.json"><b>json</b><span>出口 manifest</span></a></div>
<p class="note">下表 9 列，容器宽度不足时可横向滚动（列宽固定，不会把标题压成竖排单字）。
只有 {' / '.join(esc(d) for d in PROCESSED)} 共 {n_pages} 个文件生成详情页，其余 {n_all - n_pages} 个文件在「文献编号」列直接标注
「本轮未抽取 · 无详情页」，不生成空白页面。
「源文件与 IR」列的文件名仅显示两行（超出部分省略），完整文件名在该列鼠标悬停提示、
详情页第 1 节以及 <code>A_文献基本信息.csv</code> 的「源文件」列中给出，未做任何删减。</p>
<div class="tblwrap"><table class="docs"><colgroup>
<col style="width:88px"><col style="width:104px"><col style="width:296px"><col style="width:168px">
<col style="width:76px"><col style="width:80px"><col style="width:62px"><col style="width:68px">
<col style="width:148px"></colgroup>
<thead><tr><th>文献编号</th><th>处理状态</th><th>标题 / 归属</th><th>源文件与 IR</th>
<th>有效<br>Records</th><th>有效<br>Relations</th><th>证据行</th><th>知识缺口</th>
<th>路由<br>(route/profile)</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>
<p class="note">FU001-SI1 是 FU001 的 Supporting Information：其证据只覆盖该附件正文，
因此成果不能宣称代表完整论文及其全部附件（PI §U12a 限制）。</p>
</section>
<section class="card" id="sec-read"><h2>如何阅读本页<em>Reading guide</em></h2>
<ul class="tight">
<li>每张表的每一行都对应出口 <code>records.jsonl / relations.jsonl</code> 中一条记录，
可用「记录ID / 关系ID」直接定位。</li>
<li>「证据element_id」「证据位置」「原文证据」三列给出 IR 元素级回链；点击 element_id 跳转到
详情页第 11 节查看原文片段与引用该元素的其它行。</li>
<li>「知识来源类别」徽章区分 本研究实验结果 / 外部文献引用 / 作者解释（绿 / 橙 / 紫）。</li>
<li>「关联方式」列说明样品—条件—数值是如何关联的：关系边、字段引用（<code>*_ref</code>）、
引用未落到出口记录、或确实无关联（保留为「无关系边、无字段引用」，不擅自绑定）。</li>
<li>数值列遵循 PI 裁定：单位差异先做等价归一（例如 40 bar = 4 MPa）后才比较；
同一标签但不同 Ref.、不同条件或不同来源的记录不合并，逐行保留。</li>
<li>本页面与数据表、两份报告、manifest 使用同一份最终有效数据；任何数字都可以在
<code>output_s026/final_knowledge/</code> 下重算复核。</li>
</ul></section>
<section class="card" id="sec-quality"><h2>科学质量与覆盖（摘要）<em>Quality &amp; coverage summary</em></h2>
{_quality_summary_block()}
<p class="note">完整方法与逐项对账见
<a href="reports/科学质量评价报告.html">科学质量评价报告</a> 与
<a href="reports/知识覆盖与补充抽取报告.html">知识覆盖与定向补充抽取报告</a>。</p></section>"""
    nav = (f"<h3 style='margin-top:0'>{BATCH_SHORT} 成果入口</h3>"
           f"<p class='note'><a href='#sec-overview'>总览（{n_all} 个文件）</a>"
           "<a href='#sec-read'>阅读指引</a><a href='#sec-quality'>质量与覆盖摘要</a></p>"
           "<h3>逐篇页面</h3><ol>"
           + "".join(f"<li><a href='html/{d}.html'>{d}<span>{'、'.join(str(r['研究对象（由本轮已抽取实体归纳）']).split('、')[:3]) if (r := next((x for x in tables['A'][1] if x['文献编号'] == d), {})) else ''}</span></a></li>"
                     for d in PROCESSED)
           + "</ol><h3>数据表</h3><p class='note'><a href='" + XLSX_REL_INDEX + "'>Excel（"
           + f"{n_sheets} 表）</a>"
           "<a href='final_knowledge/tables/'>CSV + JSONL 目录</a></p>")
    return page(f"{BATCH_LABEL} 知识增强文献结构化 · 最终成果入口",
                "统一自动化流程：文献输入 → IR 预处理 → 专家知识识别 → 关联任务规划 → 定向证据定位 → "
                "知识增强 LLM 抽取 → 结构校验 → 自动恢复 → 知识覆盖检查 → 定向补充抽取 → 最终知识合并 → "
                "科研结构化数据表 → 科研可读 HTML", nav, body, home="index.html")


def _quality_summary_block() -> str:
    s = u12b["summary"]
    head = (U12B_BANNER
            + "<table class='mini'><thead><tr><th>架构</th><th>HIT</th><th>PARTIAL</th><th>MISS</th>"
            "<th>CONFLICT</th><th>UNEVALUABLE</th><th>严格召回<br>recall_strict</th>"
            "<th>含部分分召回</th><th>关系 HIT</th><th>关系成立率</th></tr></thead><tbody>")
    rows = []
    for arch in ("U7", "U8", "U10b", "S02.6出口"):
        t = s[arch]["totals"]
        v = t["verdict_counts"]
        rows.append(f"<tr><td><b>{esc(arch)}</b></td>"
                    + "".join(f"<td class='num'>{v[k]}</td>" for k in
                              ("HIT", "PARTIAL", "MISS", "CONFLICT", "UNEVALUABLE"))
                    + f"<td class='num'>{t['recall_strict']:.4f}</td>"
                      f"<td class='num'>{t['recall_credit_partial']:.4f}</td>"
                      f"<td class='num'>{t['relations']['per_reference_relation']['HIT']}</td>"
                      f"<td class='num'>{t['relations']['rate']:.4f}</td></tr>")
    den = s["S02.6出口"]["totals"]["denominators"]
    total_ref = sum(v["reference_facts"] for v in den.values())
    total_uneval = sum(v["unevaluable"] for v in den.values())
    per_doc_ref = " / ".join(f"{k} {den[k]['reference_facts']}" for k in sorted(den))
    return (head + "".join(rows) + "</tbody></table>"
            f"<p class='note'>分母：独立参考事实集 {total_ref} 条（{per_doc_ref}），"
            f"在 U11-e 之前冻结；可评分子集 = {total_ref} − {total_uneval}（UNEVALUABLE）。"
            "注意最终出口的严格召回低于 U7/U8（出口只保留严格闸门通过的行），"
            "而关系成立率为四者最高 — 两者需在报告中并列阅读。</p>")


ARCH_ORDER = ("U7", "U8", "U10b", "S02.6出口")


def _fact_card(fid: str, d: dict) -> str:
    ex = d.get("extracted") or {}
    rel = d.get("relation") or {}
    ev = d.get("evidence") or {}
    earlier = "、".join(f"{k}→{v}" for k, v in (d.get("earlier_architectures") or {}).items())
    return (f'<div class="evcard"><div class="evhead"><b class="mono">{esc(fid)}</b>'
            f'<span class="badge">{esc(d.get("category"))}</span>'
            f'<span class="badge">{esc(d.get("statement_status"))}</span></div>'
            f'<p class="evtext"><b>参考事实：</b>{esc(d.get("fact"))}<br>'
            f'<b>样品：</b>{esc(d.get("sample") or "—")}　<b>属性：</b>{esc(d.get("property") or "—")}　'
            f'<b>值：</b>{esc(d.get("value"))} {esc(d.get("unit") or "")}<br>'
            f'<b>原文证据：</b>{esc(ev.get("quote") or "—")}（{esc(ev.get("element_id"))}，'
            f'第 {esc(ev.get("page"))} 页；{esc(ev.get("locator"))}）<br>'
            f'<b>出口中抽取到的对象：</b>{esc(ex.get("record_type") or ex.get("kind"))} · '
            f'{esc(ex.get("label") or ex.get("record_id"))}（{esc(ex.get("record_id"))}）　'
            f'anchors：{"、".join(ex.get("anchors") or []) or "—"}<br>'
            f'<b>关系判定：</b>{esc(rel.get("verdict"))} · {esc(rel.get("predicate"))}｜'
            f'主体 {esc(rel.get("subject"))} → 客体 {esc(rel.get("object"))}'
            f'（参考：{esc(rel.get("reference_subject"))} —[{esc(rel.get("reference_predicate"))}]→ '
            f'{esc(rel.get("reference_object"))}）<br>'
            f'<b>此前架构判定：</b>{esc(earlier) or "无"}</div></div>')


def build_quality_report() -> str:
    s = u12b["summary"]
    ref = u12b["reference_set"]
    totals_rows = "".join(
        f"<tr><td><b>{esc(a)}</b></td>"
        + "".join(f"<td class='num'>{s[a]['totals']['verdict_counts'][k]}</td>"
                  for k in ("HIT", "PARTIAL", "MISS", "CONFLICT", "UNEVALUABLE"))
        + f"<td class='num'>{s[a]['totals']['recall_strict']:.4f}</td>"
          f"<td class='num'>{s[a]['totals']['recall_credit_partial']:.4f}</td>"
          f"<td class='num'>{s[a]['totals']['relations']['per_reference_relation']['HIT']}</td>"
          f"<td class='num'>{s[a]['totals']['relations']['per_reference_relation']['PARTIAL']}</td>"
          f"<td class='num'>{s[a]['totals']['relations']['per_reference_relation']['MISS']}</td>"
          f"<td class='num'>{s[a]['totals']['relations']['rate']:.4f}</td></tr>"
        for a in ARCH_ORDER)
    cats = list(s["U7"]["totals"]["by_category"])
    cat_rows = "".join(
        f"<tr><td>{esc(c)}</td><td class='num'>{s['U7']['totals']['by_category'][c]['facts']}</td>"
        + "".join(f"<td class='num'>{s[a]['totals']['by_category'][c]['HIT']}/"
                  f"{s[a]['totals']['by_category'][c]['scored']}</td>" for a in ARCH_ORDER) + "</tr>"
        for c in cats)
    prec_rows = "".join(
        f"<tr><td><b>{esc(a)}</b></td>"
        + "".join(f"<td class='num'>{s[a]['precision'].get(k, 0)}</td>"
                  for k in ("MATCHED_REFERENCE", "SUPPORTED_OUTSIDE_REFERENCE_SET", "PARTIALLY_SUPPORTED",
                            "UNSUPPORTED_IN_CITED_ELEMENT", "NON_DISCRIMINATING")) + "</tr>"
        for a in ARCH_ORDER)
    proj_rows = "".join(
        f"<tr><td><b>{esc(doc)}</b></td>"
        + "".join(f"<td class='num'>{s[a]['projection'][doc]['records']} / "
                  f"{s[a]['projection'][doc]['relations']}</td>" for a in ARCH_ORDER)
        + f"<td class='num'>{s['S02.6出口']['projection'][doc]['added_records_by_supplement']} / "
          f"{s['S02.6出口']['projection'][doc]['added_relations_by_supplement']}</td>"
          f"<td class='num'>{s['S02.6出口']['projection'][doc]['valid_chunks']} / "
          f"{s['S02.6出口']['projection'][doc]['non_valid_chunks']}</td>"
          f"<td class='num'>{s['S02.6出口']['projection'][doc]['adopted_rounds']} / "
          f"{s['S02.6出口']['projection'][doc]['rejected_rounds']}</td></tr>"
        for doc in PROCESSED)
    conf = []
    for arch in ARCH_ORDER:
        for c in (u12b_conflict["architectures"].get(arch) or {}).get("conflicts") or []:
            conf.append(f"<tr><td>{esc(arch)}</td><td class='mono'>{esc(c['fact_id'])}</td>"
                        f"<td>{esc(c['category'])}</td><td>{esc(c['fact'])}</td>"
                        f"<td>{esc('、'.join(c.get('reference_routes') or []))}</td>"
                        f"<td>{esc('、'.join(c.get('extracted_routes') or []))}</td>"
                        f"<td class='mono sm'>{esc((c.get('extracted') or {}).get('record_id'))}</td></tr>")
    new_hits = u12b["s026_exit_new_hits_vs_u10b"]
    only_exit = u12b["s026_exit_hits_no_earlier_architecture"]
    eq_rules = "".join(f"<li>{esc(r)}</li>" for r in u12b["rules"])
    sha_rows = "".join(f"<tr><td class='mono sm'>{esc(k)}</td><td class='mono sm'>{esc(v)}</td></tr>"
                       for k, v in ref["sha256"].items())
    conf_table = (
        f"<table class='mini'><thead><tr><th>架构</th><th>参考事实</th><th>类别</th><th>参考事实内容</th>"
        f"<th>参考合成路线</th><th>抽取路线</th><th>出口行</th></tr></thead><tbody>{''.join(conf)}</tbody></table>"
        if conf else "<p class='note'>本轮四架构均未检出语义冲突。</p>")

    body = f"""
<section class="card" id="sec-1"><h2>1. 判据与分母<em>Method</em></h2>
<ul class="tight">{eq_rules}</ul>
<p class="note">独立参考事实集共 {ref['facts']} 条（{'；'.join(f'{k} {v}' for k, v in ref['by_document'].items())}），
在 U11-e 之前冻结：<b>{esc(str(ref['frozen_before_u11e']))}</b>。参考事实由三篇文献的原始 IR 逐条人工核对得到，
不使用模型输出。锚点逐字命中只证明"证据定位正确"，不单独等于科学语义正确 — 因此 HIT 还要求判别属性
加绑定（引用元素、样品标签或元素内短语）。单位差异先做等价归一后才判冲突（PI 裁定 40 bar = 4 MPa）。</p>
<table class="mini"><thead><tr><th>参考集文件</th><th>sha256</th></tr></thead><tbody>{sha_rows}</tbody></table>
<p class="note">评价范围限制：FU001-SI1 是 FU001 的 Supporting Information，本表只能代表"三篇文献（其中一篇为附件正文）"，
不能宣称已完成三篇完整论文及其全部附件的评价。</p></section>

<section class="card" id="sec-2"><h2>2. 四架构横向对比<em>Attribute / relation agreement</em></h2>
<h3>2.1 参考事实逐条判定（分母 {ref['facts']}，可评分子集 {ref['facts'] - s['U7']['totals']['verdict_counts']['UNEVALUABLE']}）</h3>
<table class="mini"><thead><tr><th>架构</th><th>HIT</th><th>PARTIAL</th><th>MISS</th><th>CONFLICT</th>
<th>UNEVALUABLE</th><th>recall_strict</th><th>recall（含部分分）</th><th>关系HIT</th><th>关系PARTIAL</th>
<th>关系MISS</th><th>关系成立率</th></tr></thead><tbody>{totals_rows}</tbody></table>
<p class="note">读法：S02.6 出口的严格召回（{s['S02.6出口']['totals']['recall_strict']:.4f}）低于 U7（{s['U7']['totals']['recall_strict']:.4f}）
与 U8（{s['U8']['totals']['recall_strict']:.4f}），根因是出口只保留严格闸门通过的行，而 U7/U8 的对照投影包含未过闸的行；
同时出口的关系成立率（{s['S02.6出口']['totals']['relations']['rate']:.4f}）为四者最高，关系 HIT 由 U7 的
{s['U7']['totals']['relations']['per_reference_relation']['HIT']} 条增至 {s['S02.6出口']['totals']['relations']['per_reference_relation']['HIT']} 条。
两个方向必须并列陈述，不能只报有利的一侧。</p>
<h3>2.2 分类别：严格命中 / 可评分母</h3>
<table class="mini"><thead><tr><th>类别</th><th>参考事实数</th>{''.join(f'<th>{esc(a)}</th>' for a in ARCH_ORDER)}
</tr></thead><tbody>{cat_rows}</tbody></table>
<h3>2.3 出口行的证据支持分级（按行统计）</h3>
<table class="mini"><thead><tr><th>架构</th><th>MATCHED_REFERENCE</th><th>SUPPORTED_OUTSIDE_REFERENCE_SET</th>
<th>PARTIALLY_SUPPORTED</th><th>UNSUPPORTED_IN_CITED_ELEMENT</th><th>NON_DISCRIMINATING</th></tr></thead>
<tbody>{prec_rows}</tbody></table>
<p class="note">SUPPORTED_OUTSIDE_REFERENCE_SET 指取值不在参考集内、但在其引用元素内可逐字定位的行：
按 PI §U12b 裁定不自动判为错误（参考集不穷尽文献）。UNSUPPORTED_IN_CITED_ELEMENT
（出口 {s['S02.6出口']['precision'].get('UNSUPPORTED_IN_CITED_ELEMENT')} 行）是在被引用元素中找不到支持的行，
属于必须披露的真实缺陷；本轮不删除这些行，也不放宽判据把它们改判。</p></section>

<section class="card" id="sec-3"><h2>3. 出口投影与补充抽取贡献<em>Projection</em></h2>
<table class="mini"><thead><tr><th>文献</th>{''.join(f'<th>{esc(a)}<br>Records/Relations</th>' for a in ARCH_ORDER)}
<th>定向补充新增<br>Records/Relations</th><th>VALID/非VALID 分块</th><th>采纳/拒绝补充轮</th></tr></thead>
<tbody>{proj_rows}</tbody></table></section>

<section class="card" id="sec-4"><h2>4. 语义冲突与单位等价<em>Conflicts &amp; unit equivalence</em></h2>
{conf_table}
<p class="note">单位等价实际应用次数：四架构均为 {s['U7']['totals']['unit_equivalence_applied']} —
本批三篇的参考事实中没有"同一物理量仅单位表达不同"的成对记录，因此等价规则未被触发。
裁定本身已写入 §1 判据并在后续批次生效；这里不虚构等价命中。</p></section>

<section class="card" id="sec-5"><h2>5. U11-e 定向补充带来的新增正确科学知识<em>New verified facts</em></h2>
<p class="note">下列 {len(new_hits)} 条在 U10b 为 PARTIAL/MISS、在最终 S02.6 出口为 HIT
（含判别属性 + 绑定关系）。这是真实知识增强实例，不是统计数字。</p>
{''.join(_fact_card(k, v) for k, v in new_hits.items())}</section>

<section class="card" id="sec-6"><h2>6. 仅最终出口命中的事实<em>Hits unique to the final出口</em></h2>
<p class="note">下列 {len(only_exit)} 条在 U7 / U8 / U10b 三种架构中都未 HIT，只有最终出口命中。</p>
{''.join(_fact_card(k, v) for k, v in only_exit.items())}</section>

<section class="card" id="sec-7"><h2>7. 剩余缺口<em>Remaining gaps</em></h2>
<p class="note">MISS {s['S02.6出口']['totals']['verdict_counts']['MISS']} 条、PARTIAL
{s['S02.6出口']['totals']['verdict_counts']['PARTIAL']} 条。三类主因：
(a) 关系端点未与样品/条件绑定 — 出口既无 HAS_VALUE 边也无 <code>*_ref</code> 字段（见逐篇页面 H 表
<code>RELATION_ENDPOINT_NOT_REPORTED</code>、<code>RELATION_ENDPOINT_TYPE_NOT_ALLOWED</code>）；
(b) 同一行存在多个带单位数值而出口未指定单一值（F 表「数值候选」列）；
(c) 当前 Schema 无法表达该事实。逐行明细见
<a href="../index.html">index</a> → 逐篇页面第 6、10 节，以及 <code>tables/H_知识缺口.csv</code>。</p></section>"""
    doc_links = "".join(f"<a href='../html/{esc(d)}.html'>{esc(d)} 页面</a><br>" for d in PROCESSED)
    audit_links = "".join(f"<a href='../audit_html/{esc(d)}.html'>{esc(d)} 审计页</a><br>"
                          for d in PROCESSED if (S026 / "audit_html" / f"{d}.html").exists())
    nav = ("<h3>科学质量评价</h3><p class='note'><a href='../index.html'>← 返回总览</a><br>"
           "<a href='./知识覆盖与补充抽取报告.html'>知识覆盖报告</a><br>"
           f"{doc_links}{audit_links}</p>"
           "<ol><li><a href='#sec-1'>判据与分母</a></li><li><a href='#sec-2'>四架构对比</a></li>"
           "<li><a href='#sec-3'>出口投影</a></li><li><a href='#sec-4'>冲突与单位等价</a></li>"
           "<li><a href='#sec-5'>新增正确事实</a></li><li><a href='#sec-6'>仅出口命中</a></li>"
           "<li><a href='#sec-7'>剩余缺口</a></li></ol>")
    return page("科学质量评价报告（U12b）",
                "与冻结的独立参考事实集逐条对账：命中 / 部分 / 缺失 / 冲突 / 不可评。"
                + U12B_BANNER, nav, body, home="../index.html")


SIX = ["COVERED_IN_CHUNK_EVIDENCE", "COVERED_BY_OFF_CHUNK_EVIDENCE",
       "EXPLICIT_UNRESOLVED_WITH_REASON", "SENT_BUT_NOT_ADDRESSED",
       "SENT_BUT_CHUNK_OUTPUT_EMPTY", "NOT_SENT_TO_REQUEST"]


def build_coverage_report() -> str:
    r = coverage["rollup"]
    st = r["state_totals"]
    six_rows = "".join(
        f"<tr><td class='mono sm'>{k}</td><td class='num'>{st[k]}</td>"
        f"<td class='num'>{st[k] / r['planned_task_chunk_pairs']:.2%}</td>"
        f"<td class='num'>{r['document_level_unique_tasks'][k]}</td></tr>" for k in SIX)
    dl_rows = "".join(f"<tr><td class='mono sm'>{esc(k)}</td><td class='num'>{v}</td>"
                      f"<td>{'通过（0）' if v == 0 else '需披露，见下'}</td></tr>"
                      for k, v in r["red_lines"].items())
    gate_by_chunk = {g["chunk"]: g for g in chunk_gate}
    chunk_rows = []
    for c in coverage["chunks"]:
        key = f"{c['document_id']}/{c['profile_id']}/{c['chunk_id']}"
        g = gate_by_chunk.get(key)
        chunk_rows.append(
            f"<tr><td class='mono sm'>{esc(c['chunk'])}</td>"
            f"<td><span class='badge {'ok' if c['status'] == 'VALID' else 'bad'}'>{esc(c['status'])}</span></td>"
            f"<td class='num'>{c['planned_tasks']}</td><td class='num'>{c['sent_directives']}</td>"
            + "".join(f"<td class='num'>{c['counts'][k]}</td>" for k in SIX)
            + f"<td class='mono sm'>{esc('、'.join(f'{k}:{v}' for k, v in (c.get('not_sent_reasons') or {}).items()) or '—')}</td>"
              f"<td class='num'>{(g or {}).get('layers', '—')}</td>"
              f"<td class='mono sm'>{esc((g or {}).get('gate_step', '—'))}</td>"
              f"<td class='num'>{(g or {}).get('rounds_retained', '—')}/{(g or {}).get('rejected_rounds', '—')}</td></tr>")
    unit = r["source_unit_coverage"]
    rej_step = collections.Counter(x["gate_step"] for x in rejected)
    rej_doc = collections.Counter(x["document_id"] for x in rejected)
    proj = u12b["summary"]["S02.6出口"]["projection"]
    gain_rows = "".join(
        f"<tr><td><b>{d}</b></td><td class='num'>{proj[d]['added_records_by_supplement']}</td>"
        f"<td class='num'>{proj[d]['added_relations_by_supplement']}</td>"
        f"<td class='num'>{proj[d]['adopted_rounds']}</td><td class='num'>{proj[d]['rejected_rounds']}</td>"
        f"<td class='mono sm'>{esc('；'.join(f'{k} {v}' for k, v in (proj[d]['lineage_rows'] or {}).items()))}</td></tr>"
        for d in PROCESSED)
    body = f"""
<section class="card" id="sec-1"><h2>1. 六态覆盖判据<em>Six-state ruler</em></h2>
<p class="note">对每个（分块 × 计划抽取任务）组合判定六态之一。正式处理终态仅允许 VALID / FAILED，
不引入人工 NEEDS_REVIEW 终态；文献未报告的信息按缺口记录，不为凑数强行抽取。
分母：{r['chunks']} 个分块 × 计划任务 = {r['planned_task_chunk_pairs']} 个组合，
其中实际下发定向指令 {r['directives_sent']} 条。</p>
<table class="mini"><thead><tr><th>状态</th><th>(分块,任务) 组合数</th><th>占计划</th>
<th>按文献去重后的任务数</th></tr></thead><tbody>{six_rows}</tbody></table>
<p class="note">按文献去重的唯一任务覆盖率 = {r['unique_task_coverage']:.4f}
（唯一任务 {r['document_level_unique_tasks']['total']} 个）。未下发原因分布：
{esc('；'.join(f'{k} {v}' for k, v in r['not_reasons'].items())) if 'not_reasons' in r else esc('；'.join(f'{k} {v}' for k, v in r['not_sent_reasons'].items()))} —
<code>not_prompt_eligible</code> 是当前 Prompt 通道无法表达该任务（Schema/契约层限制），
<code>not_relevant_to_chunk</code> 是该任务与本片证据无关，两者都不是遗漏。</p></section>

<section class="card" id="sec-2"><h2>2. 红线自检<em>Red lines</em></h2>
<table class="mini"><thead><tr><th>检查项</th><th>数量</th><th>结论</th></tr></thead>
<tbody>{dl_rows}</tbody></table>
<p class="note"><code>unresolved_without_explanation = {r['red_lines']['unresolved_without_explanation']}</code>：
全部为 <code>ENDPOINT_TYPE_MISMATCH_DEMOTED</code>（关系端点类型不合法被降级），其解释写在
<code>reason</code>／<code>details</code> 之外的键上，属台账字段命名差异而非信息缺失 —
逐篇页面 H 表已以可读形式呈现说明。不删条目、不改 Schema 把它做成"0"。</p></section>

<section class="card" id="sec-3"><h2>3. 逐分块覆盖与补充轮<em>Per-chunk</em></h2>
<div class="tblwrap"><table class="grid"><thead><tr><th>分块</th><th>终态</th><th>计划任务</th>
<th>下发指令</th><th>本片内已覆盖</th><th>片外证据覆盖</th><th>显式未解决</th><th>下发未响应</th>
<th>输出为空</th><th>未下发</th><th>未下发原因</th><th>知识层数</th><th>闸门判定</th>
<th>采纳/拒绝轮</th></tr></thead><tbody>{''.join(chunk_rows)}</tbody></table></div>
<p class="note"><code>gate_step</code> 取值：<code>base_and_rounds_all_strict</code>（首抽与补充轮都过严格闸门）、
<code>no_round_increments_produced</code>（连续补充未产生新增有效科学知识，按 PI §U11-e 停止并记录原因）、
<code>base_only_no_round_survived</code>（仅首抽留存）、<code>base_failed_strict_gate</code>（首抽未过闸）。
补充轮按"增量并集"合并，绝不把多轮结果相加，也不重复统计首抽与恢复。</p></section>

<section class="card" id="sec-4"><h2>4. 证据引用覆盖与归档原因<em>Citation coverage</em></h2>
<table class="mini"><tbody>
<tr><th>IR 可引用源单元</th><td class='num'>{unit['source_units']}</td></tr>
<tr><th>被至少一条出口行引用</th><td class='num'>{unit['cited_units']}</td></tr>
<tr><th>未被引用</th><td class='num'>{unit['uncited_units']}</td></tr>
<tr><th>引用比例</th><td class='num'>{unit['cited_ratio']:.4f}</td></tr>
<tr><th>显式未解决条目</th><td class='num'>{len(unresolved)}（原因：
{esc('；'.join(f'{k} {v}' for k, v in r['filed_reason_totals'].items()))}）</td></tr>
<tr><th>被严格闸门排除、未进入出口的行</th><td class='num'>{len(rejected)}
（{esc('／'.join(f'{k} {rej_doc[k]}' for k in sorted(rej_doc)))}；闸门步骤：
{esc('；'.join(f'{k} {v}' for k, v in rej_step.most_common()))}）</td></tr>
</tbody></table>
<p class="note">被排除的行完整保留在 <code>final_knowledge/rejected_union_rows.jsonl</code>，
并在 H 表「未进入严格出口的行」中呈现，不静默丢弃。</p></section>

<section class="card" id="sec-5"><h2>5. 定向补充的真实增益<em>Measured supplement gain</em></h2>
<table class="mini"><thead><tr><th>文献</th><th>新增 Records</th><th>新增 Relations</th>
<th>采纳轮</th><th>拒绝轮</th><th>lineage 组合分布</th></tr></thead><tbody>{gain_rows}</tbody></table>
<p class="note">出口共因定向补充新增 {sum(proj[d]['added_records_by_supplement'] for d in PROCESSED)} 条 Records、
{sum(proj[d]['added_relations_by_supplement'] for d in PROCESSED)} 条 Relations；
其中在独立参考集上判为 HIT 的新增事实见
<a href='./科学质量评价报告.html'>科学质量评价报告 §5—§6</a>。行数增益本身不等于科学质量提升，必须与 §2.1 并列阅读。</p></section>"""
    nav = ("<h3>知识覆盖与补充抽取</h3><p class='note'><a href='../index.html'>← 返回总览</a><br>"
           "<a href='./科学质量评价报告.html'>科学质量评价报告</a></p>"
           "<ol><li><a href='#sec-1'>六态覆盖判据</a></li><li><a href='#sec-2'>红线自检</a></li>"
           "<li><a href='#sec-3'>逐分块</a></li><li><a href='#sec-4'>证据引用</a></li>"
           "<li><a href='#sec-5'>补充增益</a></li></ol>")
    return page("知识覆盖与定向补充抽取报告（U11）",
                "自适应知识覆盖检查：六态判据、逐分块结果、停止原因与补充轮增益", nav, body,
                home="../index.html")


HTML_DIR.mkdir(parents=True, exist_ok=True)
REPORTS.mkdir(parents=True, exist_ok=True)
U12B_DATA = REPORTS / "u12b_data"
U12B_DATA.mkdir(parents=True, exist_ok=True)
u12b_copies = {}
u12b_same_dir = U12B_SRC.resolve() == U12B_DATA.resolve()
for name in ("30_u12b_agreement.json", "31_u12b_summary.json", "32_u12b_conflicts.json"):
    dest = U12B_DATA / name
    src = U12B_SRC / name
    if not src.exists():
        raise SystemExit(f"U12b 输入缺失：{src}（可用 P5_U12B_DIR 指向权威目录）")
    if not u12b_same_dir:
        dest.write_bytes(src.read_bytes())
    u12b_copies[name] = {"path": str(dest), "sha256": sha(dest),
                         "provenance": "in_exit_copy" if u12b_same_dir else "copied_from_source",
                         "identical_to_source": None if u12b_same_dir else sha(dest) == sha(src)}
quality_html_path = REPORTS / "科学质量评价报告.html"
coverage_html_path = REPORTS / "知识覆盖与补充抽取报告.html"


MINI_TBL_RE = re.compile(r"""<table\s+class=["']mini["'][^>]*>.*?</table>""", re.S)


def wrap_mini_tables(html: str) -> str:
    return MINI_TBL_RE.sub(lambda m: '<div class="hscroll">' + m.group(0) + "</div>", html)


def write_page(path: pathlib.Path, html: str) -> None:
    path.write_text(wrap_mini_tables(html), encoding="utf-8")


def _index_row_check(index: pathlib.Path, rows_a: list[dict]) -> dict:
    """index 是否列出 A 表的全部文献：读盘复算，不按文献个数写死。"""
    text = index.read_text(encoding="utf-8")
    ids = re.findall(r"<tr data-doc='([^']+)'", text)
    want = [str(r["文献编号"]) for r in rows_a]
    return {"A表文献数": len(want), "index行数": len(ids),
            "缺失": sorted(set(want) - set(ids)), "多出": sorted(set(ids) - set(want)),
            "一致": len(ids) == len(want) and set(ids) == set(want)}


def _index_state_check(index: pathlib.Path, rows_a: list[dict]) -> dict:
    """index 的每种处理状态徽章必须与 A 表计数的字面文本一致（含条数），缺一即 FAIL。"""
    text = index.read_text(encoding="utf-8")
    census = collections.Counter(str(r["本轮处理状态"]) for r in rows_a)
    per_state = {k: f"台账{n}／页面{'命中' if f'>{k} {n}<' in text else '未命中'}" for k, n in census.items()}
    return {"状态数": len(census), "逐状态": per_state, "一致": all("命中" in v for v in per_state.values())}


write_page(quality_html_path, build_quality_report())
write_page(coverage_html_path, build_coverage_report())

# ---------------------------------------------------------------- per-doc pages
built: dict[str, dict] = {}

for doc in PROCESSED:
    p = HTML_DIR / f"{doc}.html"
    write_page(p, build_doc_page(doc))
    built[doc] = {"path": str(p), "sha256": sha(p)}

index = S026 / "index.html"
write_page(index, build_index())

# ---------------------------------------------------------------- consistency gates
problems: list[str] = []
cc = tables_manifest["cross_checks"]

recount = {
    "出口records": len(records), "出口relations": len(relations), "出口evidence": len(evidence),
    "表B+C+D+E+F+I+J事实行数": sum(len(tables[k][1]) for k in FACT_KEYS),
    "表G行数应等于出口Relations": {"表G": len(tables["G"][1]), "出口": len(relations),
                                          "一致": len(tables["G"][1]) == len(relations)},
    "表H行数": len(tables["H"][1]),
}
for k, v in recount.items():
    if cc.get(k) != v:
        problems.append(f"台账/页面口径不一致：{k} tables_manifest={cc.get(k)!r} 重算={v!r}")

per_doc_page = {}
for doc in PROCESSED:
    a = [r for r in tables["A"][1] if r["文献编号"] == doc][0]
    expect = {
        "有效Records": sum(1 for r in records if r["document_id"] == doc),
        "有效Relations": sum(1 for r in relations if r["document_id"] == doc),
        "证据行": sum(1 for r in evidence if r["document_id"] == doc),
        "知识缺口行": sum(1 for r in unresolved if r["document_id"] == doc),
    }
    for k, v in expect.items():
        if int(a[k]) != v:
            problems.append(f"{doc} A 表 {k}={a[k]} 与 jsonl 重算 {v} 不一致")
    per_doc_page[doc] = dict(expect, pages=1)

# page-level checks: every rendered row id exists in the出口; every evidence link resolves
all_row_ids = {r.get("record_id") for r in records} | {r.get("relation_id") for r in relations}
ev_ids = {e["element_id"] for e in evidence}
link_re = re.compile(r'href="#ev-([^"]+)"')
row_re = re.compile(r'id="row-([^"]+)"')
page_stats = {}
for doc in PROCESSED:
    html = (HTML_DIR / f"{doc}.html").read_text(encoding="utf-8")
    missing_ev = sorted({m for m in link_re.findall(html) if m not in ev_ids and m != ""})
    if missing_ev:
        problems.append(f"{doc} 页面有 {len(missing_ev)} 个证据链接指向不存在的 IR 元素：{missing_ev[:5]}")
    if "p. ?" in html or "p.?" in html:
        problems.append(f"{doc} 页面仍出现 'p. ?' 占位")
    raw_json = [m for m in re.findall(r"\{[^{}]{6,}\}", html) if '":' in m]
    if raw_json:
        problems.append(f"{doc} 页面仍直接渲染原始 JSON：{raw_json[:3]}")
    ids = row_re.findall(html)
    bad = [i for i in ids if i not in all_row_ids]
    if bad:
        problems.append(f"{doc} 页面渲染了出口之外的行 ID：{bad[:5]}")
    secs = [n for n, _, _ in SECTIONS]
    for n in secs:
        if f'id="sec-{n}"' not in html:
            problems.append(f"{doc} 页面缺少第 {n} 节")
    cards = html.count('class="evcard"')
    verbatim = html.count('<div class="evlabel">IR 逐字原文（')
    no_text = html.count('class="evcard"') - html.count('<div class="evlabel">')
    if no_text:
        problems.append(f"{doc} 页面有 {no_text} 张证据卡片没有原文文本块")
    if cards != len({e["element_id"] for e in evidence if e["document_id"] == doc}):
        problems.append(f"{doc} 页面证据卡片数 {cards} 与出口被引用元素数不一致")
    page_stats[doc] = {"rows_rendered": len(ids), "sections": len(secs),
                       "evidence_cards": cards, "ir_verbatim_cards": verbatim,
                       "empty_cells": html.count('<span class="na"'),
                       "unbound_rows": html.count("无关系边、无字段引用")}

idx_html = index.read_text(encoding="utf-8")
if (want := len(preproc["documents"])) != (got := len(re.findall(r"<tr data-doc=", idx_html))):
    problems.append(f"index.html 文献行数 {got} 与预处理清单 {want} 篇不一致")
for doc in PROCESSED:
    if f"html/{doc}.html" not in idx_html:
        problems.append(f"index.html 缺少 {doc} 详情页链接")
if "处理失败" not in idx_html or "部分处理" not in idx_html:
    problems.append("index.html 未展示全部四种处理状态类别")

# ---- site-wide link integrity (in-page anchors + relative files)
BROWSER_EVIDENCE = REPORTS / "u12e_browser_verification.json"
all_pages = {"index.html": index}
for doc in PROCESSED:
    all_pages[f"html/{doc}.html"] = HTML_DIR / f"{doc}.html"
all_pages["reports/科学质量评价报告.html"] = quality_html_path
all_pages["reports/知识覆盖与补充抽取报告.html"] = coverage_html_path
# 审计页也在闸门里：否则 §10 步骤 14 的产物可以带着死链或过期浏览器证据通过总检查
for doc in PROCESSED:
    audit_page = S026 / "audit_html" / f"{doc}.html"
    if audit_page.exists():
        all_pages[f"audit_html/{doc}.html"] = audit_page
id_re = re.compile(r"""\sid=["']([^"']+)["']""")
href_re = re.compile(r"""href=["']([^"']+)["']""")


def dead_frags(html: str) -> list[str]:
    """In-page anchors whose target id does not exist (quote-agnostic)."""
    ids = set(id_re.findall(html))
    return sorted(h for h in href_re.findall(html) if h.startswith("#") and h[1:] not in ids)


# 阳性对照：闸门本身必须能抓到死链，同时不把有效锚点误报为死链
assert dead_frags('<p id="ok"></p><a href="#ok">a</a><a href=\'#nope\'>b</a>') == ["#nope"], "锚点检查失效"
assert dead_frags('<p id=\'q\'></p><a href="#q">a</a>') == [], "锚点检查误报"

HSCROLL_MINI_RE = re.compile(r"""<div class=["']hscroll["']><table\s+class=["']mini["']""")


def unwrapped_mini(html: str) -> int:
    """未被 .hscroll 包裹的 mini 表数量（这类表在窄视口下会把表头压成一字一行）。"""
    return len(MINI_TBL_RE.findall(html)) - len(HSCROLL_MINI_RE.findall(html))


assert unwrapped_mini('<table class="mini"><tr><td>a</td></tr></table>') == 1, "小表滚动容器检查失效"
assert unwrapped_mini('<table class=\'mini\'><tr><td>a</td></tr></table>') == 1, "小表滚动容器检查只认单引号"
assert unwrapped_mini('<div class="hscroll"><table class="mini"><tr><td>a</td></tr></table></div>') == 0, "小表滚动容器检查误报"

link_stats = {}
for rel, path in all_pages.items():
    html = path.read_text(encoding="utf-8")
    ids = set(id_re.findall(html))
    frag_bad, file_bad = dead_frags(html), []
    for h in set(href_re.findall(html)):
        if h.startswith("#") or h.startswith(("http", "mailto")):
            continue
        target = (path.parent / h.split("#")[0]).resolve()
        if not target.exists():
            file_bad.append(h)
    if frag_bad:
        problems.append(f"{rel} 有失效的页内锚点：{sorted(frag_bad)[:6]}")
    if file_bad:
        problems.append(f"{rel} 有失效的文件链接：{sorted(file_bad)[:6]}")
    if len(html) < 6000:
        problems.append(f"{rel} 页面过小（{len(html)} 字节），疑似空白页")
    n_mini, n_unwrapped = len(MINI_TBL_RE.findall(html)), unwrapped_mini(html)
    if n_unwrapped:
        problems.append(f"{rel} 有 {n_unwrapped}/{n_mini} 个 mini 表缺少 .hscroll 横向滚动容器")
    link_stats[rel] = {"bytes": len(html.encode("utf-8")), "ids": len(ids),
                       "links": len(set(href_re.findall(html))),
                       "mini_tables": n_mini, "mini_unwrapped": n_unwrapped}


def stale_pages(records, on_disk: dict) -> dict:
    """把浏览器证据里记录的 sha256 与当前磁盘页面逐一对账。

    返回 {问题类型: [文件名]}：missing=证据没测过这个页面或哈希不同（证据过期/页面已重生成），
    extra=证据测过的页面这次没生成。
    """
    measured = {str(r.get("file")): str(r.get("sha256")) for r in records or () if isinstance(r, dict)}
    mismatched = sorted(k for k in on_disk if measured.get(k) != on_disk[k])
    orphaned = sorted(k for k in measured if k not in on_disk)
    return {"missing_or_stale": mismatched, "extra": orphaned}


# 阳性对照：哈希不一致、页面缺失都必须被抓到；阴性对照：一致时不得误报。
assert stale_pages([{"file": "a", "sha256": "1"}, {"file": "b", "sha256": "2"}],
                   {"a": "1", "b": "2"}) == {"missing_or_stale": [], "extra": []}, "证据对账误报"
assert stale_pages([{"file": "a", "sha256": "1"}], {"a": "9"})["missing_or_stale"] == ["a"], "证据过期未被抓到"
assert stale_pages([], {"a": "1"})["missing_or_stale"] == ["a"], "无记录页面未被抓到"
assert stale_pages([{"file": "a", "sha256": "1"}], {})["extra"] == ["a"], "多余页面未被抓到"

browser_evidence_state: dict = {"path": str(BROWSER_EVIDENCE), "exists": BROWSER_EVIDENCE.exists()}
if not BROWSER_EVIDENCE.exists():
    problems.append(f"缺少浏览器实测证据文件（PI 要求真实浏览器检查，不只 DOM）：{BROWSER_EVIDENCE}")
else:
    try:
        ev_pages = json.loads(BROWSER_EVIDENCE.read_text(encoding="utf-8")).get("pages")
    except Exception as exc:  # noqa: BLE001  证据损坏必须响亮
        ev_pages = None
        problems.append(f"浏览器证据文件无法解析：{type(exc).__name__}: {exc}")
    if ev_pages is not None:
        on_disk = {rel: sha(p) for rel, p in all_pages.items()}
        bind = stale_pages(ev_pages, on_disk)
        browser_evidence_state.update({"pages_recorded": len(ev_pages), **bind})
        if bind["missing_or_stale"]:
            problems.append(f"浏览器证据与当前页面字节不一致（证据属于别批次或页面已重生成）："
                            f"{bind['missing_or_stale']}")
        if bind["extra"]:
            problems.append(f"浏览器证据记录了本次未生成的页面：{bind['extra']}")

        # 证据不只在场：实测数字要参与判决。缺字段＝没测过，不能当成"测过且为 0"。
        MEASURED = ("crushedCells", "pageOverflow", "deadAnchors", "tables", "tablesWrapped",
                    "consoleMessages", "measuredCells")
        no_field = sorted(f"{p.get('file')}:{k}" for p in ev_pages for k in MEASURED if k not in p)
        if no_field:
            problems.append(f"浏览器证据缺少实测字段（该页未测，不得按 0 放行）：{no_field[:6]}")
        totals = {
            "crushed_cells_total": sum(p.get("crushedCells") or 0 for p in ev_pages),
            "page_overflow_pages": sum(1 for p in ev_pages if p.get("pageOverflow")),
            "dead_in_page_anchors_total": sum(p.get("deadAnchors") or 0 for p in ev_pages),
            "tables_unwrapped_total": sum((p.get("tables") or 0) - (p.get("tablesWrapped") or 0)
                                          for p in ev_pages),
            "console_messages_total": sum(p.get("consoleMessages") or 0 for p in ev_pages),
            "measured_cells_total": sum(p.get("measuredCells") or 0 for p in ev_pages),
        }
        browser_evidence_state["recomputed_from_evidence"] = totals
        for key, label in (("crushed_cells_total", "表头/单元格一字一行挤压"),
                           ("page_overflow_pages", "页面横向溢出"),
                           ("dead_in_page_anchors_total", "页内死锚点"),
                           ("tables_unwrapped_total", "未套横向滚动容器的表格"),
                           ("console_messages_total", "浏览器控制台消息")):
            if not no_field and totals[key]:
                problems.append(f"浏览器实测显示{label}不为零：{totals[key]}")

if problems:
    print(json.dumps({"gate": "FAIL", "problems": problems}, ensure_ascii=False, indent=1))
    raise SystemExit(1)

N_EVIDENCE = len(evidence)
NOSPACE_EXCERPT = sum(1 for e in evidence
                      if (e.get("element_text_excerpt") or "").strip()
                      and " " not in (e.get("element_text_excerpt") or ""))
IR_COVER = (f"{sum(v['ir_verbatim_cards'] for v in page_stats.values())}"
            f"/{sum(v['evidence_cards'] for v in page_stats.values())}")
NO_CARD_IDS = sorted({i for d in PROCESSED for i in no_card_ids(d)})

html_manifest = {
    "unit": f"{BATCH_LABEL}-U12e 科研可读 HTML",
    "created_at": datetime.now(timezone.utc).isoformat(),
    "single_source_of_truth": str(EX),
    "source_sha256": {"manifest.json": final_manifest_sha,
                     "records.jsonl": sha(EX / "records.jsonl"),
                     "relations.jsonl": sha(EX / "relations.jsonl"),
                     "evidence.jsonl": sha(EX / "evidence.jsonl"),
                     "unresolved.jsonl": sha(EX / "unresolved.jsonl"),
                     "xlsx": sha(xlsx)},
    "state_rules": STATE_RULE,
    "index": {"path": str(index), "sha256": sha(index)},
    "reports": {"科学质量评价报告": {"path": str(quality_html_path), "sha256": sha(quality_html_path)},
                "知识覆盖与补充抽取报告": {"path": str(coverage_html_path), "sha256": sha(coverage_html_path)}},
    "link_stats": link_stats,
    "browser_verification": {
        "path": str(BROWSER_EVIDENCE),
        "sha256": sha(BROWSER_EVIDENCE) if BROWSER_EVIDENCE.exists() else None,
        "bound_to_pages_on_disk": {k: v for k, v in browser_evidence_state.items() if k != "path"},
        "note": "布局测量（列宽、换行数、横向溢出、证据链接点击、控制台）由真实浏览器得到，"
                "无法从 final_knowledge 出口数据重算，故单独留证；"
                "闸门不只查文件在场，还逐页比对证据记录的 sha256 与磁盘页面，"
                "证据过期或页面重生成都会 FAIL；"
                "可重算的部分（mini 表是否全部套 .hscroll）在 link_stats.mini_unwrapped。",
    },
    "documents": {d: {"path": v["path"], "sha256": v["sha256"], **per_doc_page[d], **page_stats[d]}
                  for d, v in built.items()},
    "sections_per_doc_page": [{"n": n, "zh": t, "en": re.sub("&amp;", "&", e)} for n, t, e in SECTIONS],
    "documents_derived_from_exit": list(PROCESSED),
    "doc_order_preference": os.environ.get("P5_HTML_DOC_ORDER") or None,
    "cross_checks": {"台账与页面行数一致": not problems, "重算结果": recount,
                     "页面统计": page_stats,
                     "index列出全部文献": _index_row_check(index, tables["A"][1]),
                     "index状态徽章与台账一致": _index_state_check(index, tables["A"][1])},
    "index_html": str(index), "index_sha256": sha(index),
    "ir_inputs": {d: {"path": IR_FILE[d], "sha256": IR_SHA[d]} for d in sorted(IR_FILE)},
    "ir_missing": IR_MISSING,
    "u12b_inputs": u12b_copies,
    "findings": [
        {"id": "FIND-U12e-001", "severity": "MAJOR", "layer": "上游证据生成（非本收口）",
         "finding": f"出口 evidence.jsonl 的 element_text_excerpt 与各表「原文证据/原文表述」列存储的是"
                    f"锚点匹配用归一化串（去空白 + 小写），{NOSPACE_EXCERPT}/{N_EVIDENCE} 行均无空格，"
                    f"直接阅读不可用。",
         "handling": f"第 11 节按同一 element_id 精确回显 IR 逐字原文"
                     f"（{IR_COVER}，逐文件见 page_stats.ir_verbatim_cards），"
                     f"归一化存储串折叠保留；不改写出口数据、不做模糊匹配。"
                     f"表格单元格保持出口原样：按同一 element_id 精确匹配只能覆盖部分引文"
                     f"（其余跨元素拼接或被上游截断），逐格部分恢复会让同一列出现两种文本形态，"
                     f"因此统一由第 11 节卡片提供逐字原文。",
         "recovery_probe": str(PILOT / "tools" / "pilot_evidence_quote_probe.py"),
         "decision_needed": "是否在上游把逐字原文写入 excerpt / 原文证据列（需重跑证据定位，PI 裁定）。"},
        {"id": "FIND-U12e-002", "severity": "MINOR", "layer": "出口覆盖",
         "finding": f"标题与 DOI 等文献元信息的 IR 元素被 A 表引用，但出口中没有对应证据行"
                    f"（共 {len(NO_CARD_IDS)} 个：{', '.join(NO_CARD_IDS[:4])} 等），"
                    f"因为本轮没有为元信息生成抽取记录。",
         "handling": "这些标识符以纯文本显示并标注原因，不生成死链；数量在第 11 节说明中给出。",
         "decision_needed": "是否需要把文献元信息纳入抽取记录（涉及 Schema 语义，PI 裁定）。"},
        {"id": "FIND-U12e-003", "severity": "MINOR", "layer": "本收口显示层（HTML/CSS）",
         "finding": "（S02.6 批次发现史）真实浏览器实测（非 DOM 检查）发现多列表格在窄视口下被压成一字一行，共三轮："
                    "① mini 表头挤压（DOC009「运行与数据口径」5 个表头 30-35px/4-8 行、FU003「专家知识绑定」"
                    "「绑定行数」40px/4 行、"
                    "FU001-SI1「运行与数据口径」3 个、科学质量评价报告 §2/§6 各 1 个、知识覆盖与补充抽取报告 §5 2 个）；"
                    "② 表头修复后挤压转移到分块 ID 列（36px，DOC009/…/002 一字一行，截图可见）；"
                    "③ 非 mono 的短标识单元格（科学质量评价报告 §2「S02.6出口」42px/3 行）。",
         "handling": "① table.mini th 改 white-space:nowrap、去掉 max-width:100%，并由生成端 wrap_mini_tables() "
                     "统一把 mini 表包进 .hscroll（overflow-x:auto）；②③ table.mini td 改 overflow-wrap:normal、"
                     "word-break:normal，列宽由内容决定、超出交给横向滚动。闸门新增 unwrapped_mini() 结构检查并配"
                     "双引号/单引号阳性对照与已包裹阴性对照。",
         "verification": f"本批浏览器证据复测（数值由 {BROWSER_EVIDENCE.name} 逐页重算，非手写）："
                         f"{browser_evidence_state['pages_recorded']} 页、共量测单元格 "
                         f"{totals['measured_cells_total']}，crushed_cells={totals['crushed_cells_total']}、"
                         f"横向溢出页面 {totals['page_overflow_pages']}、页内死锚点 {totals['dead_in_page_anchors_total']}、"
                         f"未套滚动容器表格 {totals['tables_unwrapped_total']}、控制台消息 "
                         f"{totals['console_messages_total']}。",
         "decision_needed": "无（显示层缺陷已关闭）。"},
    ],
}
(S026 / "html_manifest.json").write_text(json.dumps(html_manifest, ensure_ascii=False, indent=1),
                                         encoding="utf-8")
print(json.dumps({"gate": "PASS",
                  "index": str(index),
                  "pages": {d: str(v["path"]) for d, v in built.items()},
                  "pages_stats": page_stats,
                  "html_manifest": str(S026 / "html_manifest.json")}, ensure_ascii=False, indent=1))
