"""P5-S02.6 FINAL T08 — 单篇科研专家审计 HTML（离线，0 次 LLM 调用）

每篇文献一份 HTML，作为专家审计 T07 结构化结果的辅助交付物：只搬运、只排版，不改判、
不新增抽取、不减少字段。数据基只有一个——T07 落盘的 JSONL 行，因此 CSV / XLSX / HTML
三者共享同一份行数据；页面里每个数字都从这些行重算，并与 T07 manifest 对账。

九个审计区块对应 §9.1–§9.8；原文一律用 IR 逐字文本渲染（保留空白、大小写、化学式、
单位），归一化文本只出现在明确标注「上游归一化，非逐字」的位置。
不覆盖历史 html/ 目录（自检里有专门一条）。
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import html
import json
import os
import pathlib
import re
import sys
import time
from datetime import datetime, timezone

TOOLS = pathlib.Path(__file__).resolve().parent
PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or TOOLS.parents[0])
sys.path.insert(0, str(TOOLS))

import pilot_epistemic_knowledge as epi  # noqa: E402  章节归属与七类清单沿用 T05 口径

S026 = pathlib.Path(os.environ.get("P5_CHAIN_DIR") or PILOT / "output_s026")
# 批次标签从批根目录派生：审计页写死上一批编号会让本批交付自称历史批次。
_m = re.fullmatch(r"output_s(\d{3})", S026.name.lower())
BATCH_ID = "S" + _m.group(1) if _m else "S026"
BATCH_LABEL = f"P5-S{BATCH_ID[1:3]}.{BATCH_ID[3]}"
SD = pathlib.Path(os.environ.get("P5_T07_OUT_DIR") or (S026 / "single_doc"))
OUT = pathlib.Path(os.environ.get("P5_T08_OUT_DIR") or (S026 / "audit_html"))
COV_PATH = (pathlib.Path(os.environ.get("P5_FINAL_KNOWLEDGE_DIR") or S026 / "final_knowledge")
            / "coverage_final.json")
FRV_PATH = S026 / "fact_revalidation" / "fact_verdicts.jsonl"
# 路由/预处理台账是上游输入，跟着入口传的批根走（交付内两处内容逐字节相同）
PREP_ROOT = pathlib.Path(os.environ.get("P5_PREPROCESSED_DIR") or os.environ.get("P5_IR_ROOT") or S026)
RPM_PATH = PREP_ROOT / "route_plan_manifest.json"
CFG_PATH = PILOT / "pilot_config.yaml"
LEGACY_HTML = S026 / "html"
LLM_CALLS = 0

TABLES = ("A_元数据与标签", "B_统一实体", "B2_原始记录映射", "C_实验事实知识",
          "D_认知型知识", "D2_七类覆盖", "E_关系", "F_证据与专家绑定", "F2_覆盖与未解决")
SECTIONS = (("9.1", "文献元数据及标签审计"), ("9.2", "科学实体审计"),
            ("9.3", "实验事实型知识审计"), ("9.4", "科研认知型知识审计"),
            ("9.5", "专家知识增强审计"), ("9.6", "原文覆盖度审计"),
            ("9.7", "原始记录及融合审计"), ("9.8", "原文证据可读性"))
# §9.6 要求的八类状态（一个原文单元可同时命中多类，逐列展示，不互相排斥）
UNIT_STATES = ("S1 原文内容", "S2 已抽取科学知识", "S3 已建立科学关系", "S4 专家知识触发任务",
               "S5 已发现证据但尚未抽取", "S6 尚未解决的科学知识", "S7 当前未发现的信息",
               "S8 Schema 无法表达的信息")
SCHEMA_BLOCKED = {"RELATION_ENDPOINT_TYPE_NOT_ALLOWED", "ENDPOINT_TYPE_MISMATCH_DEMOTED"}
UNRESOLVED_STATES = {"EXPLICIT_UNRESOLVED_WITH_REASON", "SENT_BUT_NOT_ADDRESSED",
                     "SENT_BUT_CHUNK_OUTPUT_EMPTY"}
TASK_STATE_RANK = ("COVERED_IN_CHUNK_EVIDENCE", "COVERED_BY_OFF_CHUNK_EVIDENCE",
                   "SENT_BUT_NOT_ADDRESSED", "SENT_BUT_CHUNK_OUTPUT_EMPTY",
                   "EXPLICIT_UNRESOLVED_WITH_REASON", "NOT_SENT_TO_REQUEST")
VIEW_EXIT = "U12c出口"
TRUNC_RE = re.compile(r"…（截断，全长 (\d+) 字符）$")


# ---------------------------------------------------------------- 基础工具

def digest(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path: pathlib.Path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def read_jsonl(path: pathlib.Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def aslist(value) -> list:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return [value]
        return parsed if isinstance(parsed, list) else [parsed]
    return [value]


def norm(value) -> str:
    """只用于匹配与分组的折叠键；任何渲染出来的原文都不得使用它。"""
    return re.sub(r"\s+", "", str(value or "")).casefold()


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=False)


def attr(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def sid(value) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(value or ""))


def plain(value) -> str:
    if isinstance(value, (dict, list)):
        return esc(json.dumps(value, ensure_ascii=False))
    if value is None or value == "":
        return '<span class="nil">—</span>'
    return esc(value)


# ---------------------------------------------------------------- 载入（全部只读）

def discover_docs() -> tuple[list[str], dict]:
    manifest = read_json(SD / "single_doc_manifest.json", {}) or {}
    ordered = list(manifest.get("documents") or (manifest.get("counts") or {}).get("per_document") or {})
    on_disk = [p.name for p in SD.iterdir()
               if p.is_dir() and (p / "B_统一实体.jsonl").exists()] if SD.exists() else []
    docs = [d for d in ordered if d in on_disk] + sorted(set(on_disk) - set(ordered))
    return docs, manifest


def load_tables(doc: str) -> dict[str, list[dict]]:
    return {t: read_jsonl(SD / doc / f"{t}.jsonl") for t in TABLES}


def ir_root() -> pathlib.Path:
    return PILOT / str((read_json(PREP_ROOT / "preprocessing_manifest.json", {}) or {})
                       .get("ir_root") or "output/document_ir")


def load_elements(docs: list[str]) -> dict[str, dict[str, dict]]:
    """element_id → {text, element_type, page, locator}：原文与定位都取自 IR 本身。"""
    out: dict[str, dict[str, dict]] = {}
    for doc in docs:
        path = PILOT / "output" / "document_ir" / f"{doc}_document_ir.json"
        if not path.exists():
            path = ir_root() / f"{doc}_document_ir.json"
        if not path.exists():
            out[doc] = {}
            continue
        ir = json.loads(path.read_text(encoding="utf-8"))
        out[doc] = {str(e.get("element_id")): {
            "text": str(e.get("text") or ""),
            "element_type": str(e.get("element_type") or ""),
            "page": e.get("page"),
            "locator": str((e.get("source_anchor") or {}).get("locator") or ""),
            "image": bool(e.get("image_metadata")),
        } for e in (ir.get("elements") or []) if e.get("element_id")}
    return out


def route_plan_paths() -> dict[str, str]:
    manifest = read_json(RPM_PATH, {}) or {}
    return {p.get("document_id"): p.get("route_plan_path") for p in (manifest.get("plans") or [])
            if p.get("document_id") and p.get("route_plan_path")}


def registry_path() -> pathlib.Path | None:
    text = CFG_PATH.read_text(encoding="utf-8") if CFG_PATH.exists() else ""
    hit = re.search(r"^\s*registry_terms:\s*(\S+)", text, re.M)
    if not hit:
        return None
    path = (PILOT / hit.group(1)).resolve()
    return path if path.exists() else None


def load_registry(term_keys: set[tuple[str, str]]) -> dict[str, dict]:
    path = registry_path()
    if not path:
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        key = (str(row.get("registry_id")), str(row.get("term_id")))
        if key in term_keys:
            out[f"{key[0]}:{key[1]}"] = row
    return out


# ---------------------------------------------------------------- 计数与覆盖（全部从盘上行重算）

def doc_metrics(rows: dict[str, list[dict]]) -> dict:
    b, b2, c, d = rows["B_统一实体"], rows["B2_原始记录映射"], rows["C_实验事实知识"], rows["D_认知型知识"]
    e, f, f2, a = rows["E_关系"], rows["F_证据与专家绑定"], rows["F2_覆盖与未解决"], rows["A_元数据与标签"]
    knowledge = [x for x in d if x.get("条目类型") == "认知型知识"]
    support = [x for x in d if x.get("条目类型") == "支撑记录"]
    return {
        "原始记录数": len(b2),
        "已映射记录数": sum(1 for x in b2 if x.get("是否映射到统一实体") == "是"),
        "未映射记录数": sum(1 for x in b2 if x.get("是否映射到统一实体") != "是"),
        "统一实体数": len(b),
        "具体实验样品数": sum(1 for x in b if x.get("是否具体实验样品") == "是"),
        "独立科学事实数": len(c),
        "认知层事实条目数": sum(1 for x in c if str(x.get("事实层")) == "EPISTEMIC"),
        "认知型知识数": len(knowledge),
        "认知支撑记录数": len(support),
        "关系数": len(e),
        "证据行数": len(f),
        "未解决条目数": sum(1 for x in f2 if x.get("类型") == "未解决条目"),
        "重复候选待裁定数": sum(1 for x in f2 if x.get("类型") == "重复候选待裁定"),
        "元数据与标签行数": len(a),
        "分类标签行数": sum(1 for x in a if x.get("条目类型") == "分类标签"),
        "有专家概念绑定的标签数": sum(1 for x in a if x.get("条目类型") == "分类标签" and x.get("专家概念ID")),
        "表行数": {t: len(rows[t]) for t in TABLES},
    }


def doc_coverage(doc: str, cov: dict) -> dict:
    chunks = [x for x in (cov.get("chunks") or []) if x.get("document_id") == doc]
    state_totals = collections.Counter()
    not_sent = collections.Counter()
    filed = collections.Counter()
    best: dict[str, dict] = {}
    source_units = cited_units = 0
    uncited: list[str] = []
    for ch in chunks:
        state_totals.update(ch.get("counts") or {})
        not_sent.update(ch.get("not_sent_reasons") or {})
        filed.update(ch.get("filed_reasons") or {})
        uc = ch.get("unit_coverage") or {}
        source_units += int(uc.get("source_units") or 0)
        cited_units += int(uc.get("cited_units") or 0)
        uncited += list(uc.get("uncited_units") or [])
        for task in ch.get("tasks") or []:
            tid = str(task.get("task_id"))
            cur = best.get(tid)
            if cur is None or TASK_STATE_RANK.index(task.get("state")) < TASK_STATE_RANK.index(cur["state"]):
                best[tid] = task
    per_state = collections.Counter(t["state"] for t in best.values())
    covered = per_state["COVERED_IN_CHUNK_EVIDENCE"] + per_state["COVERED_BY_OFF_CHUNK_EVIDENCE"]
    return {
        "chunks": len(chunks),
        "planned_task_chunk_pairs": sum(int(ch.get("planned_tasks") or 0) for ch in chunks),
        "directives_sent": sum(int(ch.get("sent_directives") or 0) for ch in chunks),
        "state_totals": dict(state_totals),
        "unique_tasks": len(best),
        "unique_task_states": dict(per_state),
        "unique_task_coverage": round(covered / len(best), 4) if best else None,
        "source_units": source_units,
        "cited_units": cited_units,
        "uncited_units": sorted(set(uncited)),
        "cited_ratio": round(cited_units / source_units, 4) if source_units else None,
        "not_sent_reasons": dict(not_sent),
        "filed_reasons": dict(filed),
        "tasks": best,
        "chunk_rows": chunks,
    }


def doc_recall(doc: str, verdicts: list[dict]) -> dict:
    rows = [v for v in verdicts if v.get("document_id") == doc and v.get("view") == VIEW_EXIT]
    raw = collections.Counter(str(v.get("raw")) for v in rows)
    strict = collections.Counter(str(v.get("strict")) for v in rows)
    evaluable = sum(1 for v in rows if str(v.get("raw")) != "UNEVALUABLE")
    return {
        "参考事实数": len(rows),
        "可评事实数": evaluable,
        "不可评事实数": raw.get("UNEVALUABLE", 0),
        "原始口径分布": dict(raw),
        "严格口径分布": dict(strict),
        "原始口径HIT数": raw.get("HIT", 0),
        "严格口径HIT数": strict.get("HIT", 0),
        "原始口径召回率": round(raw.get("HIT", 0) / evaluable, 4) if evaluable else None,
        "严格口径召回率": round(strict.get("HIT", 0) / evaluable, 4) if evaluable else None,
        "逐条": [{"fact_id": v.get("fact_id"), "raw": v.get("raw"), "strict": v.get("strict"),
                  "category": v.get("category"), "reference_sample": v.get("reference_sample"),
                  "reference_fact": v.get("reference_fact")} for v in rows],
    }


def unit_states(doc: str, rows: dict, elems: dict[str, dict], cov: dict, plan: dict) -> dict:
    """八类状态逐单元打标（可多标）。S1 是清单本身，S7 是「除清单外没有任何命中」。"""
    states: dict[str, set] = {eid: {"S1 原文内容"} for eid in elems}

    def add(eid, state):
        if eid in states:
            states[eid].add(state)

    knowledge_ids = {"record", "epistemic", "entity", "fact"}
    for row in rows["F_证据与专家绑定"]:
        eid = str(row.get("element_id") or "")
        if str(row.get("承载对象类型")) == "relation":
            add(eid, "S3 已建立科学关系")
        else:
            add(eid, "S2 已抽取科学知识")
    for table, state in (("B_统一实体", "S2"), ("B2_原始记录映射", "S2"),
                         ("C_实验事实知识", "S2"), ("D_认知型知识", "S2")):
        for row in rows[table]:
            for eid in id_tokens(row.get("证据element_id")):
                add(str(eid), "S2 已抽取科学知识")
    for row in rows["E_关系"]:
        for eid in id_tokens(row.get("证据element_id")):
            add(str(eid), "S3 已建立科学关系")

    for task in cov["tasks"].values():
        state = str(task.get("state"))
        for eid in list(aslist(task.get("located_element_ids"))) + list(aslist(task.get("off_chunk_element_ids"))):
            if state.startswith("COVERED"):
                add(str(eid), "S2 已抽取科学知识")
            elif state in UNRESOLVED_STATES or state == "NOT_SENT_TO_REQUEST":
                add(str(eid), "S5 已发现证据但尚未抽取")
        if str(task.get("task_kind")) == "EXPERT_CATALOG_RELATION" or task.get("task_id"):
            for eid in aslist(task.get("located_element_ids")):
                add(str(eid), "S4 专家知识触发任务")
    for route in plan.get("routes") or []:
        for mention in route.get("mentions") or []:
            add(str(((mention.get("source_anchor") or {}).get("element_id"))), "S4 专家知识触发任务")
    for task in plan.get("extraction_task_plan", {}).get("extraction_tasks") or []:
        for cand in task.get("subject_candidates") or []:
            for anchor in cand.get("source_anchors") or []:
                add(str(anchor.get("element_id") if isinstance(anchor, dict) else anchor),
                    "S4 专家知识触发任务")

    # S6：落到该单元的知识对象本身带未解决/未裁定/未回盘标记
    for row in rows["C_实验事实知识"] + rows["D_认知型知识"] + rows["E_关系"]:
        verdict = str(row.get("T06严格判决") or "")
        if any(k in verdict for k in ("PARTIAL", "REJECTED", "CONFLICT", "NO_MATCH")):
            for eid in id_tokens(row.get("证据element_id")):
                add(str(eid), "S6 尚未解决的科学知识")
    for row in rows["B_统一实体"]:
        if str(row.get("重复候选待裁定")) == "是":
            for eid in id_tokens(row.get("证据element_id")):
                add(str(eid), "S6 尚未解决的科学知识")
    for row in rows["E_关系"]:
        if str(row.get("投射状态")) != "PROJECTED" or str(row.get("端点记录在出口存在")) == "否":
            for eid in id_tokens(row.get("证据element_id")):
                add(str(eid), "S6 尚未解决的科学知识")
    for row in rows["D_认知型知识"]:
        if str(row.get("逐字回盘状态")) != "GROUNDED":
            add(str(row.get("证据element_id")), "S6 尚未解决的科学知识")
    unresolved_tasks = {str(x.get("对象")) for x in rows["F2_覆盖与未解决"] if x.get("类型") == "未解决条目"}
    for tid in unresolved_tasks:
        task = cov["tasks"].get(tid) or {}
        for eid in aslist(task.get("located_element_ids")):
            add(str(eid), "S6 尚未解决的科学知识")

    # S8：Schema 类型契约挡住 Planned 关系（不是文献没写，而是当前 Schema 表达不了）
    for row in rows["F2_覆盖与未解决"]:
        if row.get("类型") == "未解决条目" and str(row.get("终态")) in SCHEMA_BLOCKED:
            task = cov["tasks"].get(str(row.get("对象"))) or {}
            for eid in aslist(task.get("located_element_ids")):
                add(str(eid), "S8 Schema 无法表达的信息")
    for row in rows["D_认知型知识"]:
        if str(row.get("语义缺口") or "").strip():
            add(str(row.get("证据element_id")), "S8 Schema 无法表达的信息")

    for eid, st in states.items():
        if st == {"S1 原文内容"}:
            st.add("S7 当前未发现的信息")
    return states


# ---------------------------------------------------------------- 渲染件

def verb(text: str, eid: str) -> str:
    """唯一的「IR 逐字原文」呈现类：进入 §9.8 审计判据（必须按原样回盘）。"""
    return f'<div class="verb" data-e="{attr(eid)}">{html.escape(text)}</div>'


def normed(text: str, eid: str) -> str:
    """上游归一化摘录：显式标注为非原文，永不使用 verb 类，避免被当成逐字原文。"""
    if not str(text or "").strip():
        return '<span class="nil">（无）</span>'
    return (f'<div class="normed" data-e="{attr(eid)}"><span class="qlab">上游归一化文本 · 非原文</span>'
            f'{html.escape(str(text))}</div>')


ID_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9.\-_]{3,}")


def id_tokens(values) -> list[str]:
    """从「证据 element_id」类单元格取 element id。

    上游把列表单元格按长度截断过（尾部形如 `"…（截断，全长 288 字符）`），
    直接当字符串用会产生死链；这里按 element id 形状抽取可解析的前缀项，
    并把截断本身计数，不让它伪装成完整清单。
    """
    if values is None:
        return []
    if isinstance(values, (list, tuple)):
        out: list[str] = []
        for v in values:
            out += id_tokens(v)
        return out
    s = TRUNC_RE.sub("", str(values).strip())
    if not s or s in ("[]", "—", "-"):
        return []
    if not s.startswith("["):
        return [s] if ID_TOKEN_RE.fullmatch(s) else []
    return [t for t in ID_TOKEN_RE.findall(s) if ID_TOKEN_RE.fullmatch(t)]


class Doc:
    def __init__(self, ident: str, rows: dict, elems: dict, cov: dict, recall: dict,
                 plan: dict, registry: dict, sections: dict, manifest: dict):
        self.id = ident
        self.rows = rows
        self.elems = elems
        self.cov = cov
        self.recall = recall
        self.plan = plan
        self.registry = registry
        self.sections = sections
        self.manifest = manifest
        self.metrics = doc_metrics(rows)
        self.states = unit_states(self.id, rows, elems, cov, plan)
        self.rendered: dict[str, int] = {}     # tid → 期望数据行数
        self.cards: dict[str, int] = {}        # 卡片式区块：期望卡片数
        self.zeros: dict[str, str] = {}        # tid → 显式零的登记口径
        self.verb_blocks = 0            # 逐字块（IR 原样命中）
        self.normonly_blocks = 0        # 上游引句只能去空白匹配 → 不得当原文
        self.unlocatable_blocks = 0     # 上游引句在本篇 IR 定位不到
        self.grounded_claim_break = 0   # 上游声称 GROUNDED 但逐字回不了盘
        self.foreign: dict[str, int] = {}   # 不在本篇 IR 的 element_id → 引用次数
        self.part = ""

    # ---- 表格
    def table(self, tid: str, headers: list[str], body_rows: list[list[str]], note: str = "") -> str:
        self.rendered[tid] = len(body_rows)
        if not body_rows:
            self.zeros[tid] = note or "本节该表在本次数据基下确实 0 行"
            return (f'<div class="zero" data-zero="{attr(tid)}"><b>0 行（显式零）</b>'
                    f'<span class="znote">登记口径：{esc(note or tid)}</span></div>')
        head = "".join(f"<th>{esc(h)}</th>" for h in headers)
        body = "".join('<tr data-row="{0}">{1}</tr>'.format(attr(tid),
                                                            "".join(f"<td>{c}</td>" for c in r))
                       for r in body_rows)
        cap = f'<caption>{esc(note)}</caption>' if note else ""
        # 宽度交给内容，超出的部分由 .tscroll 横向滚动，避免 500px 容器把多列表压成一字一行
        return (f'<div class="tscroll"><table class="dt" id="{attr(tid)}">{cap}'
                f'<thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>')

    # ---- 卡片式区块的显式零（占位用 data-zero：data-card 会被 CTL-04 当成一张真实卡片）
    def card_zero(self, tid: str, note: str) -> str:
        self.cards[tid] = 0
        self.zeros[tid] = note
        return (f'<div class="zero" data-zero="{attr(tid)}"><b>0 张卡片（显式零）</b>'
                f'<span class="znote">登记口径：{esc(note)}</span></div>')

    # ---- 定位与跳转（只有本篇 IR 里存在的 element 才能生成页内锚点）
    def anchor(self, eid: str, label: str = "") -> str:
        eid = str(eid or "")
        if not eid:
            return '<span class="nil">（无 element_id）</span>'
        if eid not in self.elems:
            self.foreign[eid] = self.foreign.get(eid, 0) + 1
            return (f'<span class="anc anc-x" title="该 element_id 不在本篇 IR，无法跳转">'
                    f'{esc(label or eid)}<span class="xtag">✗不在本篇IR</span></span>')
        return f'<a class="anc" href="#E-{sid(eid)}">{esc(label or eid)}</a>'

    def anchors(self, values) -> str:
        ids = list(dict.fromkeys(id_tokens(values)))
        if not ids:
            return '<span class="nil">（无）</span>'
        return " ".join(self.anchor(x) for x in ids)

    def hit_eid(self, cell: str) -> str:
        """单元格内可能有多个（或被截断的）element id：返回第一个落在本篇 IR 里的。"""
        toks = id_tokens(cell)
        for t in toks:
            if t in self.elems:
                return t
        return toks[0] if toks else str(cell or "")

    def ir_text(self, cell: str):
        eid = self.hit_eid(cell)
        el = self.elems.get(eid)
        return None if el is None else str(el.get("text") or "")

    def qblock(self, text: str, eid_cell: str) -> str:
        raw = self.ir_text(eid_cell)
        s = TRUNC_RE.sub("", str(text or ""))
        if not s.strip():
            return '<span class="nil">（上游无引句字段）</span>'
        if raw is None:
            self.unlocatable_blocks += 1
            return (f'<div class="uquote uq-foreign"><span class="qlab">上游引句字段 · '
                    f'引用的 element_id 不在本篇 IR（跨件/失效定位，见 FINDING-T08-004）</span>'
                    f'<code>{esc(str(eid_cell)[:120])}</code><br>{html.escape(s)}</div>')
        eid = self.hit_eid(eid_cell)
        if s in raw:
            self.verb_blocks += 1
            return verb(s, eid)
        if norm(s) in norm(raw):
            self.normonly_blocks += 1
            return (f'<div class="uquote uq-norm" data-e="{attr(eid)}">'
                    f'<span class="qlab">上游引句字段 · 非逐字（本篇 IR 中去空白后才能匹配）</span>'
                    f'{html.escape(s)}　<a class="anc" href="#E-{sid(eid)}">看 IR 逐字原文 ↗</a></div>')
        self.unlocatable_blocks += 1
        return (f'<div class="uquote uq-unbound" data-e="{attr(eid)}">'
                f'<span class="qlab">上游引句字段 · 在本篇 IR 中定位不到（连去空白匹配也不成立）</span>'
                f'{html.escape(s)}　<a class="anc" href="#E-{sid(eid)}">该单元 IR 原文 ↗</a></div>')

    # ---- 9.1
    def s91(self) -> str:
        rows = self.rows["A_元数据与标签"]
        meta = [r for r in rows if r.get("条目类型") == "元数据字段"]
        tags = [r for r in rows if r.get("条目类型") == "分类标签"]
        stats = [r for r in rows if r.get("条目类型") == "元数据统计"]
        m1 = self.table("T91-meta", ["字段", "值（原文写法）", "判定依据/推导", "证据 element_id", "页",
                                    "原文证据（逐字回盘 / 上游引句已标注）"],
                        [[plain(r.get("维度或字段")), plain(r.get("原始写法")), plain(r.get("判定依据")),
                          self.anchors(r.get("证据element_id")), plain(r.get("页")),
                          self.qblock(str(r.get("原文引句") or ""), str(r.get("证据element_id") or ""))]
                         for r in meta], "文献基本信息：值与逐字原文并列，逐字原文按 element_id 回盘 IR")
        m1 += self.table("T91-stats", ["统计项", "值", "出处"],
                         [[plain(r.get("维度或字段")), plain(r.get("原始写法")), plain(r.get("判定依据"))]
                          for r in stats], "元数据统计（T02 出口字段）")
        by_dim = collections.Counter(str(r.get("维度或字段")) for r in tags)
        m1 += self.table("T91-dim", ["标签维度", "标签行数"],
                         [[esc(k), str(v)] for k, v in sorted(by_dim.items(), key=lambda x: (-x[1], x[0]))],
                         "分类标签按维度分布")
        m1 += self.table("T91-tag",
                         ["维度", "原始写法", "受控标签", "规范标签", "专家概念ID", "映射状态",
                          "分类依据", "标签来源", "出现次数", "证据", "逐字原文", "缺失原因/备注"],
                         [[plain(r.get("维度或字段")), plain(r.get("原始写法")), plain(r.get("受控标签")),
                           plain(r.get("规范标签")), plain(r.get("专家概念ID")), plain(r.get("映射状态")),
                           plain(r.get("判定依据")), plain(r.get("备注")), plain(r.get("出现次数")),
                           self.anchors(r.get("证据element_id")),
                           self.qblock(str(r.get("原文引句") or ""), str(r.get("证据element_id") or "")),
                           plain(r.get("缺失原因"))]
                          for r in tags],
                         "全部分类标签（含专业标签的专家概念绑定；UNMAPPED_CANDIDATE 表示只到候选、未并进注册表）")
        missing = [r for r in rows if str(r.get("缺失原因") or "").strip()]
        m1 += self.table("T91-missing", ["维度", "缺失原因", "备注"],
                         [[plain(r.get("维度或字段")), plain(r.get("缺失原因")), plain(r.get("备注"))]
                          for r in missing],
                         "显式缺失登记（没有值就写没有值的原因，不留空假装有）")
        mapped = sum(1 for r in tags if r.get("映射状态") == "MAPPED_TO_EXISTING_TERM")
        unmapped = sum(1 for r in tags if r.get("映射状态") == "UNMAPPED_CANDIDATE")
        na = sum(1 for r in tags if r.get("映射状态") == "NOT_APPLICABLE")
        head = (f'<p class="sum">标签行 <b>{len(tags)}</b> 条：已并入注册表 <b>{mapped}</b>、'
                f'候选未并入 <b>{unmapped}</b>、判定不适用 <b>{na}</b>；'
                f'有专家概念 ID 绑定 <b>{self.metrics["有专家概念绑定的标签数"]}</b> 条。'
                f'元数据字段 <b>{len(meta)}</b> 条、元数据统计 <b>{len(stats)}</b> 条。</p>')
        return head + m1

    # ---- 9.2
    def s92(self) -> str:
        ents = self.rows["B_统一实体"]
        b2 = self.rows["B2_原始记录映射"]
        by_entity = collections.defaultdict(list)
        for r in b2:
            for eid in aslist(r.get("映射实体ID")):
                by_entity[str(eid)].append(r)
        out = []
        fold = collections.defaultdict(list)
        for r in ents:
            fold[norm(r.get("统一写法"))].append(r)
        collisions = {k: v for k, v in fold.items() if len(v) > 1}
        raw_share = collections.defaultdict(set)
        for r in ents:
            for w in aslist(r.get("原始写法列表")):
                raw_share[norm(w)].add(str(r.get("实体ID")))
        dup_raw = {k: sorted(v) for k, v in raw_share.items() if len(v) > 1}
        out.append(self.table("T92-sum", ["指标", "数值", "口径"], [
            ["统一实体数", str(len(ents)), "B_统一实体 行数"],
            ["其中判定为具体实验样品", str(self.metrics["具体实验样品数"]), "「是否具体实验样品」=是"],
            ["原始记录数", str(len(b2)), "B2 行数：记录 ≠ 实体 ≠ 样品"],
            ["记录已映射到统一实体", f'{self.metrics["已映射记录数"]} / {len(b2)}', "B2「是否映射到统一实体」"],
            ["统一写法折叠后仍重名的实体组", str(len(collisions)), "同一归一化写法对应多个实体 ID"],
            ["原始写法跨实体出现", str(len(dup_raw)), "同一表面写法出现在多个实体（需专家判是否同一物）"],
            ["重复候选待专家裁定", str(self.metrics["重复候选待裁定数"]), "F2 类型=重复候选待专家裁定"],
        ], "实体规模与身份判定汇总"))
        out.append(self.table("T92-collide", ["归一化写法", "实体ID", "统一写法", "实体层", "具体性", "原始记录数", "证据"],
                              [[esc(k), plain(r.get("实体ID")), plain(r.get("统一写法")), plain(r.get("实体层")),
                                plain(r.get("具体性")), plain(r.get("原始记录数")), self.anchors(r.get("证据element_id"))]
                               for k, v in sorted(collisions.items()) for r in v],
                              "同一实体是否重复出现：折叠写法下有多个实体 ID 的情况"))
        out.append(self.table("T92-dupcand", ["候选对", "阶段", "终态", "判定证据", "说明"],
                              [[plain(r.get("对象")), plain(r.get("阶段")), plain(r.get("终态")),
                                plain(r.get("诊断")), plain(r.get("说明或证据"))]
                               for r in self.rows["F2_覆盖与未解决"] if r.get("类型") == "重复候选待专家裁定"],
                              "是否错误合并不同样品：融合层不敢自动合并的候选，逐条列出让专家对照原文裁定"))
        samples = [r for r in ents if str(r.get("是否具体实验样品")) == "是"]
        rows = [[plain(r.get("实体ID")), plain(r.get("统一写法")), plain(r.get("样品状态")),
                 plain(r.get("来源类别")), self.anchors(r.get("证据element_id")),
                 str(len(by_entity.get(str(r.get("实体ID")), []))),
                 plain([x.get("知识来源类别") for x in by_entity.get(str(r.get("实体ID")), [])]),
                 plain(sorted({str(x.get("profile")) + "/" + str(x.get("chunk"))
                               for x in by_entity.get(str(r.get("实体ID")), [])}))]
                for r in samples]
        out.append(self.table("T92-sample", ["实体ID", "样品写法", "样品状态", "来源类别", "证据",
                                             "映射记录数", "各记录知识来源类别", "各记录分块"],
                              rows,
                              "样品身份核查：同一标签但来源类别/分块/记录不同，不得视为同一样品"))
        cards = []
        for r in ents:
            eid = str(r.get("实体ID"))
            recs = by_entity.get(eid, [])
            rec_rows = self.table("T92R-" + sid(eid),
                                  ["记录ID", "记录类型", "原始写法（逐字）", "是否具体样品", "映射状态",
                                   "知识来源类别", "来源判定依据", "角色修正前→后", "分块", "血缘", "证据"],
                                  [[plain(x.get("记录ID")), plain(x.get("记录类型")),
                                    plain(x.get("原始写法")), plain(x.get("是否具体实验样品")),
                                    plain(x.get("记录映射状态")), plain(x.get("知识来源类别")),
                                    plain(x.get("来源判定依据")), plain(x.get("角色修正前→后")),
                                    plain(f'{x.get("profile")}/{x.get("chunk")}'),
                                    plain(aslist(x.get("血缘"))), self.anchors(x.get("证据element_id"))]
                                   for x in recs], f"实体 {eid} 的原始记录映射")
            body = (
                f'<div class="card" data-card="T92-cards" id="O-{sid(eid)}">'
                f'<div class="chd"><b>{esc(r.get("统一写法"))}</b> '
                f'<span class="tag">{esc(r.get("实体层"))}/{esc(r.get("具体性"))}</span> '
                f'<span class="tag">具体样品：{esc(r.get("是否具体实验样品"))}</span> '
                f'<span class="tag">来源：{esc(r.get("来源类别"))}</span> '
                f'<span class="tag">记录 {esc(r.get("原始记录数"))}</span></div>'
                f'<ul class="kv">'
                f'<li>实体ID：<code>{esc(r.get("实体ID"))}</code>　归一化写法：<code>{esc(r.get("归一化写法"))}</code></li>'
                f'<li>角色类别：{plain(r.get("角色类别"))}　映射状态：{plain(r.get("映射状态"))}</li>'
                f'<li>原始写法列表：{plain(aslist(r.get("原始写法列表")))}</li>'
                f'<li>合并依据：{plain(r.get("合并依据"))}</li>'
                f'<li>分开原因或说明：{plain(r.get("分开原因或说明"))}</li>'
                f'<li>原始记录ID：{plain(aslist(r.get("原始记录ID")))}</li>'
                f'<li>抽取轮次：{plain(aslist(r.get("抽取轮次")))}　证据 element 数：{plain(r.get("证据element数"))}</li>'
                f'<li>证据：{self.anchors(r.get("证据element_id"))}</li>'
                f'<li>重复候选待裁定：{plain(r.get("重复候选待裁定"))}；判定建议：{plain(r.get("重复候选判定建议"))}</li>'
                f'</ul>'
                f'<details><summary>该实体下的原始记录（{len(recs)} 行）</summary>{rec_rows}</details>'
                f'</div>')
            cards.append(body)
        self.cards["T92-cards"] = len(ents)
        nested = "".join(cards) if ents else self.card_zero(
            "T92-cards", "B_统一实体 数据基在本篇为 0 行，故无实体卡片可渲染")
        out.append(f'<h4>统一实体卡片（{len(ents)} 个实体，每实体含其映射记录明细）</h4>'
                   f'<div class="cards">{nested}</div>')
        return "".join(out)

    # ---- 9.3
    def s93(self) -> str:
        facts = self.rows["C_实验事实知识"]
        ents = {str(r.get("实体ID")): r for r in self.rows["B_统一实体"]}
        by_ent = collections.defaultdict(list)
        for r in facts:
            by_ent[str(r.get("归属实体ID") or "")].append(r)
        linked = sum(1 for r in facts if str(r.get("归属实体是否具体样品")) == "是")
        out = [self.table("T93-sum", ["指标", "数值", "口径"], [
            ["独立科学事实数", str(len(facts)), "C_实验事实知识 行数"],
            ["已关联具体实验样品的事实", f"{linked} / {len(facts)}", "归属实体「是否具体实验样品」=是"],
            ["归属实体缺失的事实", str(len(by_ent.get("", []))), "归属实体ID 为空"],
            ["事实分到的实体数", str(len([k for k in by_ent if k])), "按归属实体ID 去重"],
            ["T06 严格判决分布", json.dumps(dict(collections.Counter(
                str(r.get("T06严格判决")).split(":")[-1] for r in facts)), ensure_ascii=False),
             "只统计绑定到本表行的判决（连接不自判）"],
        ], "实验事实与样品/条件/结果的关联完整性")]
        rows = []
        for r in facts:
            ent_id = str(r.get("归属实体ID") or "").strip()
            label_cell = plain(r.get("归属实体写法"))
            if ent_id and ent_id in ents:
                first = f'<a href="#O-{sid(ent_id)}">{label_cell}</a>'
            elif ent_id:
                first = f'<span class="nil">{label_cell}（实体 {esc(ent_id)} 无卡片）</span>'
            else:
                first = f'<span class="nil">{label_cell or "（无归属实体）"}</span>'
            rows.append([
                first,
                plain(r.get("事实ID")), plain(r.get("事实层")), plain(r.get("目标表(T04)")),
                plain(r.get("目标栏(T04)")), plain(r.get("属性键")),
                plain(aslist(r.get("原始数值与单位写法"))), plain(aslist(r.get("单位写法种类"))),
                plain(aslist(r.get("标准化表达"))), plain(r.get("数值签名")), plain(r.get("条件签名")),
                plain(r.get("去重状态")), plain(r.get("成员记录数")),
                plain(aslist(r.get("成员记录ID"))), plain(aslist(r.get("抽取轮次"))),
                plain(r.get("锚定状态")), plain(r.get("锚定方法")),
                self.anchors(r.get("证据element_id")), plain(r.get("证据页")),
                plain(r.get("T06严格判决")), plain(r.get("T06判决依据"))])
        out.append(self.table("T93-all",
                              ["归属实体（跳转）", "事实ID", "事实层", "目标表", "目标栏", "属性键",
                               "原始数值与单位写法", "单位写法种类", "标准化表达", "数值签名", "条件签名",
                               "去重状态", "成员记录数", "成员记录ID", "抽取轮次", "锚定状态", "锚定方法",
                               "证据 element_id", "证据页", "T06严格判决", "T06判决依据"],
                              rows, "全部实验事实（一行不删，按统一实体组织，见下分组）"))
        groups = []
        for ent_id in sorted(by_ent, key=lambda k: (k == "", k)):
            ent = ents.get(ent_id)
            label = ent.get("统一写法") if ent else ("未归属实体" if not ent_id else ent_id)
            g = by_ent[ent_id]
            gids = {str(x.get("事实ID")) for x in g}
            grel = [r for r in self.rows["E_关系"]
                    if str(r.get("主体ID")) in gids or str(r.get("客体ID")) in gids]
            body = self.table("T93G-" + sid(ent_id or "NONE"),
                              ["事实ID", "事实层", "属性键", "原始数值与单位写法", "标准化表达", "条件签名",
                               "成员记录", "抽取轮次", "锚定", "证据", "T06严格判决"],
                              [[plain(x.get("事实ID")), plain(x.get("事实层")), plain(x.get("属性键")),
                                plain(aslist(x.get("原始数值与单位写法"))), plain(aslist(x.get("标准化表达"))),
                                plain(x.get("条件签名")), plain(aslist(x.get("成员记录ID"))),
                                plain(aslist(x.get("抽取轮次"))), plain(x.get("锚定状态")),
                                self.anchors(x.get("证据element_id")), plain(x.get("T06严格判决"))] for x in g],
                              f"实体 {ent_id or '（未归属）'} 的实验事实")
            rel = self.table("T93GR-" + sid(ent_id or "NONE"),
                             ["关系ID", "谓词", "主体", "客体", "投射状态", "证据", "T06严格判决"],
                             [[plain(x.get("关系ID")), plain(x.get("谓词")), plain(x.get("主体写法")),
                               plain(x.get("客体写法")), plain(x.get("投射状态")),
                               self.anchors(x.get("证据element_id")), plain(x.get("T06严格判决"))] for x in grel],
                             f"实体 {ent_id or '（未归属）'} 相关的科学关系")
            groups.append(
                f'<div class="card" data-card="T93-groups"><div class="chd"><b>{esc(label)}</b>'
                f'<span class="tag">事实 {len(g)}</span><span class="tag">关系 {len(grel)}</span>'
                f'<span class="tag">具体样品：{esc((ent or {}).get("是否具体实验样品", "—"))}</span></div>'
                f'<details open><summary>事实表（{len(g)} 行）</summary>{body}</details>'
                f'<details><summary>相关关系（{len(grel)} 行）</summary>{rel}</details></div>')
        self.cards["T93-groups"] = len([k for k in by_ent])
        out.append(f'<h4>按统一科学实体及实验对象组织（{len(by_ent)} 组）</h4>' + "".join(groups))
        return "".join(out)

    # ---- 9.4
    def s94(self) -> str:
        rows = self.rows["D_认知型知识"]
        know = [r for r in rows if r.get("条目类型") == "认知型知识"]
        sup = [r for r in rows if r.get("条目类型") == "支撑记录"]
        d2 = self.rows["D2_七类覆盖"]
        by_cat = collections.Counter(str(r.get("类别")) for r in know)
        out = [self.table("T94-sum", ["指标", "数值", "口径"], [
            ["认知型知识条目数", str(len(know)), "D 表 条目类型=认知型知识"],
            ["认知支撑记录数", str(len(sup)), "D 表 条目类型=支撑记录"],
            ["逐字回盘 GROUNDED", str(sum(1 for r in rows if r.get("逐字回盘状态") == "GROUNDED")),
             "陈述/引句能在 IR 原文按子串回盘"],
            ["回盘 PARTIAL 或未回盘", str(sum(1 for r in rows if r.get("逐字回盘状态") != "GROUNDED")),
             "未回盘即标未回盘，不冒充已核"],
            ["有专家定义绑定", str(sum(1 for r in know if aslist(r.get("专家定义绑定")))), "D 表「专家定义绑定」非空"],
            ["语义缺口登记", str(sum(1 for r in know if str(r.get("语义缺口") or "").strip())),
             "Schema 表达不了时保留原文并登记缺口"],
        ], "认知型知识汇总")]
        out.append(self.table("T94-cover", ["类别", "实例数", "逐字GROUNDED", "范围UNRESOLVED",
                                           "有专家定义绑定", "知识ID清单", "零实例说明"],
                              [[plain(r.get("认知知识类别")), plain(r.get("实例数")),
                                plain(r.get("逐字GROUNDED")), plain(r.get("范围UNRESOLVED")),
                                plain(r.get("有专家定义绑定")), plain(aslist(r.get("知识ID清单"))),
                                plain(r.get("零实例说明"))] for r in d2],
                             "七类覆盖（含显式零：某类没有实例也要说明为什么没有）"))
        cards = []
        for r in know:
            kid = str(r.get("知识ID"))
            statement = str(r.get("陈述原文（逐字）") or "")
            eid = str(r.get("证据element_id") or "")
            quote = str(r.get("证据引句（逐字）") or "")
            grounded = str(r.get("逐字回盘状态")) == "GROUNDED"
            st_block = self.qblock(statement, eid)
            q_block = self.qblock(quote, eid)
            if grounded:
                raw_txt = self.ir_text(eid)
                for txt in (statement, quote):
                    t = TRUNC_RE.sub("", txt)
                    if t.strip() and (raw_txt is None or t not in raw_txt):
                        self.grounded_claim_break += 1
            cards.append(
                f'<div class="card" data-card="T94-cards" id="O-{sid(kid)}">'
                f'<div class="chd"><b>{esc(r.get("类别"))}</b> <code>{esc(kid)}</code> '
                f'<span class="tag">确定性：{esc(r.get("作者确定性"))}</span> '
                f'<span class="tag">回盘：{esc(r.get("逐字回盘状态"))}</span> '
                f'<span class="tag">来源：{esc(r.get("来源类别"))}</span></div>'
                f'<div class="lbl">陈述原文（逐字，来自 IR）</div>{st_block}'
                f'<ul class="kv">'
                f'<li>主体：{plain(r.get("主体"))}　主体判定依据：{plain(r.get("主体判定依据"))}</li>'
                f'<li>类别判定依据：{plain(r.get("类别判定依据"))}</li>'
                f'<li>适用范围或条件：{plain(r.get("适用范围或条件"))}（{plain(r.get("范围判定依据"))}）</li>'
                f'<li>来源章节：{plain(r.get("来源章节"))}（{plain(r.get("章节判定依据"))}）</li>'
                f'<li>作者确定性依据：{plain(r.get("确定性依据"))}　置信度：{plain(r.get("置信度"))}</li>'
                f'<li>知识来源：{plain(r.get("知识来源"))}（{plain(r.get("来源判定依据"))}）</li>'
                f'<li>绑定实体：{esc(", ".join(f"{x}" for x in aslist(r.get("绑定实体")))) or "—"}</li>'
                f'<li>绑定事实：{esc(", ".join(f"{x}" for x in aslist(r.get("绑定事实")))) or "—"}</li>'
                f'<li>对应 EPISTEMIC 事实层条目：{plain(aslist(r.get("对应EPISTEMIC事实层条目")))}</li>'
                f'<li>专家定义绑定：{plain(r.get("专家定义绑定"))}</li>'
                f'<li>语义缺口（Schema 表达不了时保留原文并登记）：{plain(r.get("语义缺口"))}</li>'
                f'<li>证据：{self.anchor(eid)}　页 {plain(r.get("证据页"))}　抽取 run_id：{plain(r.get("抽取run_id"))}</li>'
                f'<li>T06 严格判决：{plain(r.get("T06严格判决"))}；{plain(r.get("T06判决依据"))}</li>'
                f'</ul><div class="lbl">证据引句（逐字）</div>{q_block}</div>')
        self.cards["T94-cards"] = len(know)
        out.append(f'<h4>认知型知识条目（{len(know)} 条：观点/结论/机理/假设/创新/局限/空白/未来方向，'
                   f'逐条给出与实体、事实、原文证据的关联）</h4>'
                   + ("".join(cards) if know else
                      self.card_zero("T94-cards", "D 表 条目类型=认知型知识 的行数为 0（与 T94-sum「认知型知识条目数」"
                                                  "同口径），故无卡片可渲染；七类实例数与零实例说明见 T94-cover")))
        sup_rows = self.table("T94-sup", ["知识ID", "记录类型", "主体", "原文证据（逐字回盘 / 已标注归一化）",
                                          "记录来源", "证据", "上游回盘状态"],
                              [[plain(r.get("知识ID")), plain(r.get("记录类型")), plain(r.get("主体")),
                                self.qblock(str(r.get("陈述原文（逐字）") or ""),
                                            str(r.get("证据element_id") or "")),
                                plain(r.get("记录类型")), self.anchor(str(r.get("证据element_id"))),
                                plain(r.get("逐字回盘状态"))] for r in sup],
                              "认知支撑记录（D 表第二类条目：支撑上面的认知型知识，本身不计作知识条目）")
        out.append(sup_rows)
        return "".join(out)

    def term_def(self, key: str) -> str:
        row = self.registry.get(key) or {}
        label = row.get("canonical_label")
        if isinstance(label, dict):
            names = " / ".join(str(v) for v in label.values() if v)
        else:
            names = str(label or "")
        alias_n = len(row.get("aliases") or [])
        src = f'{row.get("source_file") or "?"}:{row.get("source_line") or "?"}'
        status = row.get("registry_status") or row.get("lifecycle_status") or ""
        if not row:
            return f'{key}（注册表行未命中：词条不在本次 registry_terms 文件内）'
        return f'{key}（{names}；别名 {alias_n} 条；出处 {src}；状态 {status}）'

    # ---- 9.5
    def s95(self) -> str:
        plan = self.plan or {}
        routes = plan.get("routes") or []
        tasks = (plan.get("extraction_task_plan") or {}).get("extraction_tasks") or []
        recs = self.rows["B2_原始记录映射"]
        by_surface = collections.defaultdict(list)
        for r in recs:
            by_surface[norm(r.get("原始写法"))].append(r)
        rel_by_task = collections.defaultdict(list)
        for r in self.rows["E_关系"]:
            m = re.search(r"ET\d+", str(r.get("关系ID") or ""))
            if m:
                rel_by_task[str(m.group(0))].append(r)
        directed = [r for r in recs if any("directed" in str(x) for x in aslist(r.get("血缘")))]
        out = [self.table("T95-sum", ["环节", "数量", "口径"], [
            ["专家词条命中路由任务", str(len(routes)), "route_plan.routes 行数（候选检索信号，不是文献事实）"],
            ["专家知识驱动的抽取任务", str(len(tasks)), "route_plan.extraction_task_plan.extraction_tasks"],
            ["其中 prompt 可用", str(sum(1 for t in tasks if t.get("prompt_eligible"))), "prompt_eligible=true"],
            ["任务跳过登记", str(len((plan.get("extraction_task_plan") or {}).get("extraction_task_skips") or [])),
             "extraction_task_skips：不能进 prompt 的任务要写明原因"],
            ["候选被注册表抑制", str(len(plan.get("candidate_suppressions_by_registry") or [])),
             "candidate_suppressions_by_registry"],
            ["知识驱动规则", str(len(plan.get("knowledge_driven_rules") or [])), "knowledge_driven_rules"],
            ["首轮抽取记录数", str(sum(1 for r in recs if any("first_pass" in str(x) for x in aslist(r.get("血缘"))))),
             "B2 血缘含 first_pass"],
            ["定向补充抽取记录数", str(len(directed)), "B2 血缘含 directed_R1/directed_R2"],
            ["自动恢复记录数", str(sum(1 for r in recs if any("repair" in str(x) for x in aslist(r.get("血缘"))))),
             "B2 血缘含 repair"],
            ["带任务编号的最终关系", str(len(rel_by_task)), "关系ID 内嵌 ET 编号（唯一可直接回链任务的通道）"],
        ], "专家知识增强链路汇总")]
        rows = []
        for t in tasks:
            tid = str(t.get("task_id"))
            refs = [str((c.get("route_task_id"))) for c in t.get("subject_candidates") or []]
            route_map = {str(r.get("route_task_id")): r for r in routes}
            term_ids = []
            for rt in refs:
                r = route_map.get(rt) or {}
                v = r.get("vocabulary_ref") or {}
                if v:
                    term_ids.append(f'{v.get("registry_id")}:{v.get("term_id")}')
            defn = "; ".join(self.term_def(k) for k in dict.fromkeys(term_ids)) or "（该任务无词条引用）"
            eids = []
            for rt in refs:
                for m in (route_map.get(rt) or {}).get("mentions") or []:
                    eid = str(((m.get("source_anchor") or {}).get("element_id")))
                    if eid:
                        eids.append(eid)
            for c in t.get("subject_candidates") or []:
                for a in c.get("source_anchors") or []:
                    eid = str(a.get("element_id") if isinstance(a, dict) else a)
                    if eid:
                        eids.append(eid)
            surfaces = {norm((route_map.get(rt) or {}).get("mentions", [{}])[0].get("surface_form"))
                        for rt in refs if (route_map.get(rt) or {}).get("mentions")}
            first_hits = [x for rt in refs for x in
                          ((route_map.get(rt) or {}).get("mentions") or [])]
            matched = []
            for m in first_hits:
                matched += by_surface.get(norm(m.get("surface_form")), [])
            matched_ids = sorted({str(x.get("记录ID")) for x in matched})
            directed_ids = sorted({str(x.get("记录ID")) for x in matched
                                   if any("directed" in str(y) for y in aslist(x.get("血缘")))})
            cov_task = self.cov["tasks"].get(tid) or {}
            final_rel = [x.get("关系ID") for x in self.rows["E_关系"] if tid in str(x.get("关系ID"))]
            rows.append([
                plain(defn), plain(t.get("profile_id")), f'<code>{esc(tid)}</code>',
                plain(t.get("canonical_predicate") or t.get("source_relation_id")),
                plain(t.get("task_status")), plain(t.get("mapping_status")),
                plain("是" if t.get("prompt_eligible") else "否（见跳过登记）"),
                " ".join(self.anchor(x) for x in dict.fromkeys(eids)) or '<span class="nil">（无）</span>',
                str(len(matched_ids)) + ("：" + ", ".join(matched_ids[:8]) if matched_ids else ""),
                str(len(directed_ids)) + ("：" + ", ".join(directed_ids[:8]) if directed_ids else ""),
                plain(final_rel) if final_rel else '<span class="nil">无（该任务未产出可回链关系）</span>',
                plain(cov_task.get("state") or "任务未进入覆盖检查台账"),
                plain(cov_task.get("filed_reason")),
            ])
        out.append(self.table("T95-chain",
                              ["专家知识定义（词条）", "Profile", "关联任务", "谓词", "任务状态", "词汇映射",
                               "是否进 prompt", "原文证据（element_id 跳转）", "初始抽取命中记录",
                               "补充抽取记录", "最终科学知识（关系行）", "覆盖终态", "未落原因"],
                              rows,
                              "链路：专家知识定义 → 关联任务 → 原文证据 → 初始抽取 → 补充抽取 → 最终科学知识"))
        notes = plan.get("notes") or []
        out.append(self.table("T95-layer", ["层", "内容", "本审计中的含义"], [
            ["专家知识本身（注册表）", f'词条索引 {((plan.get("knowledge_load_ledger") or {}).get("registry_terms_indexed"))} 条；'
             f'层级边 {((plan.get("knowledge_load_ledger") or {}).get("hierarchy_edges"))} 条',
             "外部专家词表与层级，属于提问模板，不是本文献报告的结论"],
            ["文献实际报告的知识", f'原始记录 {len(recs)} 行、统一实体 {len(self.rows["B_统一实体"])} 个、'
             f'科学事实 {len(self.rows["C_实验事实知识"])} 条',
             "带逐字证据、来源类别与判定依据，才算文献报告的知识"],
        ], "区分专家知识本身与文献实际报告的知识"))
        out.append('<div class="note"><b>原文声明：</b>' + esc(" / ".join(str(n) for n in notes)) + "</div>")
        out.append('<div class="gap"><b>FINDING-T08-001（链路回链能力缺口）：</b>'
                   '最终记录行与实体行均未写入 extraction task id，因此「任务 → 记录/实体」只能按表面写法与分块推断；'
                   f'只有关系行中内嵌 ET 编号的 <b>{len(rel_by_task)}</b> 条能机械回链到任务。'
                   '本工具不改上游 Schema，故如实标注为推断，不当作已确证的回链。</div>')
        return "".join(out)

    # ---- 9.6
    def s96(self) -> str:
        cov, rec = self.cov, self.recall
        st_count = collections.Counter()
        for st in self.states.values():
            for s in st:
                st_count[s] += 1
        units = sorted(self.elems, key=lambda e: epi.element_order(str(e)))
        rows = [[self.anchor(eid), plain(self.elems[eid].get("element_type")),
                 plain(self.elems[eid].get("page")), plain(self.elems[eid].get("locator")),
                 plain(self.sections.get(eid, "未定位")),
                 str(len(self.elems[eid].get("text") or "")),
                 *(("✓" if s in self.states[eid] else "") for s in UNIT_STATES[1:])]
                for eid in units]
        out = [self.table("T96-metric", ["指标", "数值", "分母与口径", "本工具怎么算的"], [
            ["源单元覆盖率", f'{cov["cited_units"]} / {cov["source_units"]} = '
             f'{cov["cited_ratio"] if cov["cited_ratio"] is not None else "—"}',
             "分母＝本文献进入覆盖检查的原文单元数",
             "coverage_final.chunks 中本文档各 chunk 的 unit_coverage 相加（chunk 窗口互不重叠）"],
            ["任务覆盖率", f'{sum(1 for t in cov["tasks"].values() if str(t["state"]).startswith("COVERED"))} / '
             f'{cov["unique_tasks"]} = {cov["unique_task_coverage"] if cov["unique_task_coverage"] is not None else "—"}',
             "分母＝本文档去重后的计划任务数（同一任务在多 chunk 取最好状态）",
             "coverage_final.chunks[].tasks[] 按 task_id 去重后统计"],
            ["独立参考事实召回率（原始口径）",
             f'{rec["原始口径HIT数"]} / {rec["可评事实数"]} = '
             f'{rec["原始口径召回率"] if rec["原始口径召回率"] is not None else "—"}',
             "分母＝可评参考事实数（剔除 UNEVALUABLE）；参考事实由 U12a 独立编撰，不来自模型输出",
             "fact_verdicts.jsonl 中 view=U12c出口 且属于本文档的行"],
            ["独立参考事实召回率（严格口径）",
             f'{rec["严格口径HIT数"]} / {rec["可评事实数"]} = '
             f'{rec["严格口径召回率"] if rec["严格口径召回率"] is not None else "—"}',
             "同上分母；严格口径要求七维全通过，判决由 T06 产出，本工具只连接不重判",
             "同上按 strict 列统计"],
            ["交叉口径：本页按引用列打标的 S2 单元数",
             f'{st_count.get("S2 已抽取科学知识", 0)} vs 覆盖台账 cited_units={cov["cited_units"]}',
             "前者从 F/B/B2/C/D 各表的证据 element_id 列重算，后者来自 coverage_final 台账",
             "两条独立数据路径；数值不同就照常并列写出，不合并成一个覆盖率"],
        ], "三项覆盖率分别报告（分母不同、口径不同，禁止合并成一个「覆盖率」）")]
        out.append(self.table("T96-state", ["状态类别", "命中的原文单元数", "说明"], [
            [esc(s), str(st_count.get(s, 0)), t] for s, t in (
                ("S1 原文内容", "IR 里存在的原文单元清单（本页 §9.8 给全文）"),
                ("S2 已抽取科学知识", "被记录/实体/事实/认知知识当作证据引用的单元"),
                ("S3 已建立科学关系", "被关系行当作证据引用的单元"),
                ("S4 专家知识触发任务", "被专家词条命中或任务候选定位到的单元"),
                ("S5 已发现证据但尚未抽取", "覆盖台账里定位到证据、但任务终态不是 COVERED 的单元"),
                ("S6 尚未解决的科学知识", "引用该单元的知识对象带未解决/未裁定/未回盘标记"),
                ("S7 当前未发现的信息", "除「存在」之外没有任何知识对象、任务、证据命中的单元"),
                ("S8 Schema 无法表达的信息", "因端点类型契约被 Schema 挡住（RELATION_ENDPOINT_TYPE_NOT_ALLOWED / "
                 "ENDPOINT_TYPE_MISMATCH_DEMOTED），或认知知识登记了语义缺口"),
            )], "八类状态按原文单元打标（一个单元可同时命中多类，故列和大于单元数）"))
        out.append(self.table("T96-units", ["element_id", "元素类型", "页", "locator", "章节", "字符数",
                                           *(s.split(" ", 1)[1] for s in UNIT_STATES[1:])],
                              rows, "全部原文单元 × 八类状态（点击 element_id 跳到 §9.8 看逐字原文）"))
        # 任务级六态
        task_rows = [[f'<code>{esc(t)}</code>', plain(v.get("state")), plain(v.get("predicate")),
                      plain(v.get("task_kind")), plain(v.get("evidence_status")),
                      str(len(id_tokens(v.get("located_element_ids")))),
                      self.anchors(v.get("located_element_ids")), plain(v.get("filed_reason"))]
                     for t, v in sorted(cov["tasks"].items())]
        out.append(self.table("T96-tasks", ["任务ID", "终态", "谓词", "任务种类", "证据状态",
                                           "定位到的原文单元数", "定位单元（跳转）", "登记原因"],
                              task_rows, "任务覆盖率明细：每个计划任务的去重终态"))
        out.append(self.table("T96-chunk", ["chunk", "阶段", "终态", "计划任务", "已发送指令", "六态分布",
                                           "未发送原因", "登记原因", "源单元/已引用", "诊断"],
                              [[plain(ch.get("chunk")), plain(ch.get("stage")), plain(ch.get("status")),
                                plain(ch.get("planned_tasks")), plain(ch.get("sent_directives")),
                                plain(ch.get("counts")), plain(ch.get("not_sent_reasons")),
                                plain(ch.get("filed_reasons")),
                                f'{(ch.get("unit_coverage") or {}).get("source_units")} / '
                                f'{(ch.get("unit_coverage") or {}).get("cited_units")}',
                                plain(ch.get("diagnostics"))] for ch in cov["chunk_rows"]],
                              "分块级覆盖（覆盖率数字的来路，可逐块复核）"))
        out.append(self.table("T96-uncited", ["element_id", "章节", "页", "该单元未被任何知识引用的证据"],
                              [[self.anchor(eid), plain(self.sections.get(eid, "未定位")),
                                plain(self.elems[eid].get("page")),
                                "在 F 表/各表证据列与覆盖台账的引用集合中都未出现"]
                               for eid in cov["uncited_units"] if eid in self.elems],
                              "未被引用单元清单（S7 的单元级明细）"))
        out.append(self.table("T96-recall", ["参考事实ID", "类别", "参考样品", "参考事实（独立编撰）",
                                            "原始口径", "严格口径"],
                              [[f'<code>{esc(x["fact_id"])}</code>', plain(x.get("category")),
                                plain(x.get("reference_sample")), plain(x.get("reference_fact")),
                                plain(x.get("raw")), plain(x.get("strict"))] for x in rec["逐条"]],
                              "独立参考事实逐条判决（召回率的分子分母都能指到行；判决来自 T06，本工具只搬运）"))
        # 双向核查
        know_rows = ([("record", r.get("承载对象ID"), r.get("element_id")) for r in self.rows["F_证据与专家绑定"]]
                     + [("fact", r.get("事实ID"), r.get("证据element_id")) for r in self.rows["C_实验事实知识"]]
                     + [("relation", r.get("关系ID"), r.get("证据element_id")) for r in self.rows["E_关系"]]
                     + [("entity", r.get("实体ID"), r.get("证据element_id")) for r in self.rows["B_统一实体"]])
        total = dangling = 0
        for kind, oid, eids in know_rows:
            for eid in aslist(eids):
                total += 1
                if str(eid) not in self.elems:
                    dangling += 1
        out.append(self.table("T96-bidi", ["方向", "对象数", "锚点数", "IR 可回盘", "悬空", "口径"], [
            ["知识 → 原文（每条知识带 element_id 定位）", str(len(know_rows)), str(total),
             str(total - dangling), str(dangling),
             "B/C/E/F 各表证据 element_id 列的并集"],
            ["原文 → 知识（每个单元列出引用它的知识对象）", str(len(self.elems)),
             str(sum(1 for s in self.states.values() if "S2 已抽取科学知识" in s or "S3 已建立科学关系" in s)),
             "见 §9.8 每个单元的「被引用于」清单", "—", "T08 现场由 F 表与各表证据列建立倒排"],
        ], "双向核查：两个方向都要能走通，且悬空锚点必须为 0"))
        return "".join(out)

    # ---- 9.7
    def s97(self) -> str:
        b2 = self.rows["B2_原始记录映射"]
        cols = list(b2[0].keys()) if b2 else []
        rows = [[plain(r.get(c)) for c in cols] for r in b2]
        lineage = collections.Counter()
        for r in b2:
            for x in aslist(r.get("血缘")):
                lineage[str(x)] += 1
        runs = sorted({str(r.get("抽取run_id")) for r in self.rows["D_认知型知识"] if r.get("抽取run_id")})
        out = [self.table("T97-sum", ["指标", "数值", "口径"], [
            ["原始记录行", str(len(b2)), "B2 行数（全部保留，含未映射）"],
            ["未映射到统一实体", str(self.metrics["未映射记录数"]), "「是否映射到统一实体」≠是"],
            ["关系行", str(len(self.rows["E_关系"])), "E 表行数"],
            ["证据与专家绑定行", str(len(self.rows["F_证据与专家绑定"])), "F 表行数"],
            ["血缘轮次分布", json.dumps(dict(lineage), ensure_ascii=False), "B2 血缘列展开"],
            ["认知知识抽取 run_id", ", ".join(runs) or "—", "D 表抽取run_id 去重（运行来源）"],
            ["上游台账 sha256", ", ".join(f'{pathlib.Path(k).name}:{v[:12]}' for k, v in (self.manifest.get("inputs") or {}).items()) or "—",
             "T07 manifest 登记的上游输入摘要（本工具只读，未写上游）"],
        ], "原始记录与融合来源：从融合后的实体/事实可回溯到原始抽取记录")]
        out.append(self.table("T97-records", cols, rows, "全部原始记录（B2 全列，一列不减）"))
        rel_rows = self.table("T97-relations", list(self.rows["E_关系"][0].keys()) if self.rows["E_关系"] else [],
                              [[plain(r.get(c)) for c in (self.rows["E_关系"][0].keys() if self.rows["E_关系"] else [])]
                               for r in self.rows["E_关系"]], "全部科学关系（E 表全列）")
        out.append(rel_rows)
        ev = self.rows["F_证据与专家绑定"]
        out.append(self.table("T97-evidence",
                              ["承载对象类型", "承载对象ID", "element_id", "页/locator", "IR在场",
                               "在 chunk 可引用集合内", "逐字回盘结果", "原文摘录（逐字，来自 IR）",
                               "上游摘录（归一化，非逐字）", "记录角色(样品)", "组件角色", "知识来源类别"],
                              [[plain(r.get("承载对象类型")), f'<code>{esc(r.get("承载对象ID"))}</code>',
                                self.anchor(str(r.get("element_id"))),
                                plain(f'{r.get("页")}/{r.get("locator")}'), plain(r.get("IR在场")),
                                plain(r.get("在该chunk可引用集合内")), plain(r.get("逐字回盘结果")),
                                self.qblock(str(r.get("原文摘录（逐字，来自IR）") or ""),
                                            str(r.get("element_id") or "")),
                                normed(str(r.get("上游摘录（归一化，非逐字）") or ""),
                                       str(r.get("element_id") or "")),
                                plain(r.get("记录角色(样品)")), plain(r.get("组件角色")),
                                plain(r.get("知识来源类别"))] for r in ev],
                              "全部证据与专家绑定行（F 表）：逐字列与归一化列并排，归一化列不得当作原文"))
        out.append('<div class="note">回溯方式：§9.2 实体卡片内嵌该实体的原始记录；§9.3 事实分组内嵌成员记录ID；'
                   '本节给出记录全列与血缘轮次，三者可互相按 <code>记录ID / row_uid / 实体ID</code> 对齐。</div>')
        return "".join(out)

    # ---- 9.8
    def s98(self) -> str:
        cited_by = collections.defaultdict(list)
        for r in self.rows["F_证据与专家绑定"]:
            cited_by[str(r.get("element_id"))].append(
                f'{r.get("承载对象类型")}:{r.get("承载对象ID")}')
        for r in self.rows["B2_原始记录映射"]:
            for eid in id_tokens(r.get("证据element_id")):
                cited_by[str(eid)].append(f'record:{r.get("记录ID")}')
        for r in self.rows["C_实验事实知识"]:
            for eid in id_tokens(r.get("证据element_id")):
                cited_by[str(eid)].append(f'fact:{r.get("事实ID")}')
        for r in self.rows["E_关系"]:
            for eid in id_tokens(r.get("证据element_id")):
                cited_by[str(eid)].append(f'relation:{r.get("关系ID")}')
        for r in self.rows["B_统一实体"]:
            for eid in id_tokens(r.get("证据element_id")):
                cited_by[str(eid)].append(f'entity:{r.get("实体ID")}')
        blocks = []
        for eid in sorted(self.elems, key=lambda e: epi.element_order(str(e))):
            el = self.elems[eid]
            text = el.get("text") or ""
            lst = sorted(set(cited_by.get(eid, [])))
            shown = collections.Counter()
            for x in lst:
                shown[x.split(":", 1)[0]] += 1
            tag = " ".join(f'{k}×{v}' for k, v in sorted(shown.items())) or "未被任何知识对象引用"
            body = (verb(text, eid) if text.strip()
                    else ('<div class="noimg">（该单元在 IR 中无正文文本；'
                          f'元素类型 {esc(el.get("element_type"))}，'
                          f'图片元数据 {"有" if el.get("image") else "无"}。'
                          '图像/图表内的曲线数值本流程未做 OCR，见 limitations）</div>'))
            if text.strip():
                self.verb_blocks += 1
            blocks.append(
                f'<div class="unit" data-card="T98-units" id="E-{sid(eid)}">'
                f'<div class="uhead"><code>{esc(eid)}</code> '
                f'<span class="tag">{esc(el.get("element_type"))}</span> '
                f'<span class="tag">page {esc(el.get("page"))} · {esc(el.get("locator"))}</span> '
                f'<span class="tag">{esc(self.sections.get(eid, "未定位"))}</span> '
                f'<span class="tag2">{esc(tag)}</span></div>{body}'
                + (f'<details><summary>被引用于（{len(lst)} 个对象）</summary>'
                   f'<div class="kids">{esc(" ; ".join(lst[:200]))}</div></details>' if lst else "")
                + "</div>")
        self.cards["T98-units"] = len(self.elems)
        head = ('<div class="note">本节按 IR 元素顺序给出全部原文单元：空白、大小写、化学式下标、单位与换行原样保留，'
                '不使用去空格或小写的归一化文本替代原文。每条带 <code>element_id</code>、页与 locator，'
                '可直接与原始 PDF 对照。图片单元不做 OCR 解读（预处理 limitation），已显式标注而不是留空。</div>')
        return head + f'<h4>原文单元清单（{len(self.elems)} 个单元）</h4>' + "".join(blocks)

    def disclosure(self) -> str:
        foreign = ", ".join(f"{k}×{v}" for k, v in sorted(self.foreign.items())) or "无"
        return ('<div class="gap"><b>FINDING-T08-004（跨件 element_id / 附件身份）：</b>'
                f'本篇被引用但不在本篇 IR 的 element_id 有 <b>{len(self.foreign)}</b> 个、共 '
                f'{sum(self.foreign.values())} 次引用，页面只标注不生成跳转：{esc(foreign)}。'
                'FU001-SI1 是补充材料，其元数据证据里混有母件编号，说明「附件身份」在上游未分离；'
                '本工具不改上游数据，只把这一点显式登记。</div>'
                '<div class="gap"><b>FINDING-T08-005（上游引句字段不是逐字原文）：</b>'
                f'逐字命中 IR 而按原文渲染 <b>{self.verb_blocks}</b> 块；'
                f'需去空白后才能匹配 <b>{self.normonly_blocks}</b> 块；'
                f'在本篇 IR 完全定位不到 <b>{self.unlocatable_blocks}</b> 块。'
                '后两类用「上游引句字段 · 非逐字」样式呈现，并给出该单元 IR 逐字原文的跳转，'
                '不拿归一化文本替代原文（§9.8 判据 CTL-05/CTL-06 逐块复验）。</div>'
                '<div class="gap"><b>FINDING-T08-006（上游 GROUNDED 声明与逐字回盘不一致）：</b>'
                f'D 表标注「逐字回盘状态=GROUNDED」，但本工具按 IR 逐字回盘失败的字段有 '
                f'<b>{self.grounded_claim_break}</b> 处。判决仍按上游记录，本工具只登记差异供专家复核。</div>')

    # ---- 组装
    def render(self) -> str:
        nav = "".join(f'<a class="nav" href="#s{sid(k)}">{k} {esc(t)}</a>' for k, t in SECTIONS)
        m = self.metrics
        parts = []
        for key, title in SECTIONS:
            fn = getattr(self, "s" + key.replace(".", ""))
            parts.append(f'<section class="sec" id="s{sid(key)}"><h3>{key} {esc(title)}</h3>' + fn() + "</section>")
        self.part = "\n".join(parts)
        summary = (
            f'<div class="mgrid">'
            + "".join(f'<div class="m"><b>{esc(k)}</b><span>{esc(v)}</span></div>' for k, v in [
                ("原始记录数", m["原始记录数"]), ("统一实体数", m["统一实体数"]),
                ("具体实验样品数", m["具体实验样品数"]), ("独立科学事实数", m["独立科学事实数"]),
                ("认知型知识数", m["认知型知识数"]), ("关系数", m["关系数"]),
                ("证据行数", m["证据行数"]), ("未解决条目数", m["未解决条目数"]),
                ("重复候选待裁定数", m["重复候选待裁定数"]),
                ("源单元覆盖率", self.cov["cited_ratio"]),
                ("任务覆盖率", self.cov["unique_task_coverage"]),
                ("参考事实召回（严格）", self.recall["严格口径召回率"]),
                ("逐字块 / 归一化 / 定位不到 / 跨件ID",
                 f'{self.verb_blocks} / {self.normonly_blocks} / '
                 f'{self.unlocatable_blocks} / {len(self.foreign)}'),
            ]) + "</div>")
        metrics_blob = {
            "document_id": self.id,
            "counts": {k: v for k, v in m.items() if k != "表行数"},
            "table_rows": m["表行数"],
            "coverage": {k: v for k, v in self.cov.items() if k not in ("tasks", "chunk_rows", "uncited_units")},
            "uncited_units": self.cov["uncited_units"],
            "task_ids": sorted(self.cov["tasks"]),
            "recall": {k: v for k, v in self.recall.items() if k != "逐条"},
            "unit_state_counts": {s: sum(1 for st in self.states.values() if s in st) for s in UNIT_STATES},
            "source_units_in_ir": len(self.elems),
            "rendered_rows": self.rendered,
            "rendered_cards": self.cards,
            "explicit_zero_tables": self.zeros,
            "verb_blocks": self.verb_blocks,
            "normonly_blocks": self.normonly_blocks,
            "unlocatable_blocks": self.unlocatable_blocks,
            "grounded_claim_break": self.grounded_claim_break,
            "foreign_element_ids": dict(sorted(self.foreign.items())),
        }
        return (PAGE_HEAD % {"doc": esc(self.id), "batch": BATCH_LABEL, "nav": nav, "summary": summary,
                             "body": self.part + self.disclosure(),
                             "metrics": json.dumps(metrics_blob, ensure_ascii=False)}
                + "</body></html>")


PAGE_HEAD = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>%(batch)s T08 单篇科研专家审计 — %(doc)s</title>
<style>
body{font-family:"Segoe UI","Microsoft YaHei",Arial,sans-serif;margin:0;padding:0 0 40px;color:#1a1a1a;background:#fafafa}
header{background:#12355b;color:#fff;padding:16px 24px}
header h1{margin:0 0 6px;font-size:20px}
header .sub{font-size:12px;opacity:.85}
nav{position:sticky;top:0;background:#fff;border-bottom:1px solid #d8dde6;padding:8px 24px;z-index:5}
a.nav{margin-right:14px;font-size:13px;color:#12355b;text-decoration:none}
section.sec{background:#fff;margin:18px 24px;padding:14px 18px;border:1px solid #e0e4ea;border-radius:6px}
h3{margin:2px 0 12px;font-size:17px;color:#12355b;border-left:4px solid #12355b;padding-left:8px}
h4{margin:18px 0 8px;font-size:14px;color:#333}
.tscroll{overflow-x:auto;max-width:100%%}
table.dt{border-collapse:collapse;width:max-content;max-width:none;font-size:12px;margin:6px 0 14px}
table.dt caption{text-align:left;font-size:12px;color:#555;padding:2px 0 6px}
table.dt th{background:#eef2f8;border:1px solid #ccd4e0;padding:4px 6px;text-align:left;vertical-align:top;white-space:nowrap}
table.dt td{border:1px solid #dde2ea;padding:4px 6px;vertical-align:top;max-width:460px;
word-break:normal;overflow-wrap:normal}
tr:nth-child(even) td{background:#fbfcfe}
code{background:#f1f3f7;padding:0 3px;border-radius:3px;font-size:11px;overflow-wrap:anywhere}
.verb{white-space:pre-wrap;word-break:break-word;font-family:Consolas,"Courier New",monospace;font-size:12px;
background:#fffdf5;border-left:3px solid #d8b25a;padding:6px 8px;margin:4px 0;max-height:320px;overflow:auto}
.normed{white-space:pre-wrap;word-break:break-all;font-family:Consolas,monospace;font-size:11px;color:#8a3b3b;
background:#fdf3f3;border-left:3px solid #d98f8f;padding:4px 6px;margin:2px 0;max-height:160px;overflow:auto}
.uquote{white-space:pre-wrap;word-break:break-word;font-size:12px;background:#f4f7fb;
border-left:3px solid #7f9bc4;padding:6px 8px 6px 8px;margin:4px 0;max-height:200px;overflow:auto}
.uq-norm{border-left-color:#d8863b;background:#fdf7ef}
.uq-unbound,.uq-foreign{border-left-color:#c0392b;background:#fbeaea}
.qlab{display:block;font-size:11px;color:#7a5a00;font-weight:600;margin-bottom:3px}
.uq-unbound .qlab,.uq-foreign .qlab{color:#a03030}
.anc-x{text-decoration:none;color:#a03030;border-bottom:1px dotted #c0392b}
.xtag{font-size:10px;margin-left:3px;color:#a03030}
.zero{background:#fff8e1;border:1px dashed #d8b25a;padding:8px 10px;font-size:12px;margin:6px 0}
.zero .znote{color:#666;margin-left:8px}
.nil{color:#999}
.tag{background:#eef2f8;border:1px solid #ccd4e0;border-radius:3px;padding:0 5px;font-size:11px;margin-left:4px}
.tag2{background:#f3eefc;border:1px solid #d8ccef;border-radius:3px;padding:0 5px;font-size:11px;margin-left:4px}
.card{border:1px solid #e0e4ea;border-radius:5px;padding:8px 12px;margin:8px 0;background:#fff}
.cards .card{background:#fdfdff}
.chd{font-size:13px;margin-bottom:6px}
ul.kv{margin:4px 0 8px 18px;padding:0;font-size:12px}
ul.kv li{margin:2px 0}
.lbl{font-size:11px;color:#666;margin-top:6px}
.unit{border:1px solid #e0e4ea;border-radius:5px;padding:8px 10px;margin:8px 0;background:#fff}
.uhead{font-size:12px;margin-bottom:4px;color:#333}
.note{font-size:12px;background:#eef6ff;border:1px solid #cfe3f7;padding:8px 10px;margin:8px 0}
.gap{font-size:12px;background:#fdf3f3;border:1px solid #f0cfcf;padding:8px 10px;margin:8px 0}
.kids{font-size:11px;color:#444;word-break:break-all}
.noimg{font-size:12px;color:#777;background:#f7f7f7;border-left:3px solid #bbb;padding:6px 8px}
.mgrid{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0}
.m{background:#eef2f8;border:1px solid #ccd4e0;border-radius:5px;padding:6px 10px;min-width:120px}
.m b{display:block;font-size:11px;color:#12355b;font-weight:600}
.m span{font-size:15px}
a.anc{color:#1a5fb4;font-size:11px;text-decoration:none;border-bottom:1px dotted #1a5fb4}
details{margin:4px 0}
summary{cursor:pointer;font-size:12px;color:#12355b}
</style></head><body>
<header><h1>单篇科研专家审计 — %(doc)s</h1>
<div class="sub">%(batch)s FINAL T08 ｜ 辅助交付物，不改判、不新增抽取 ｜ 数据基＝T07 单篇结构化数据出口（JSONL）｜
原文一律为 IR 逐字文本 ｜ LLM 调用 0 次</div></header>
<nav>%(nav)s</nav>
<section class="sec"><h3>汇总计数（记录 ≠ 样品 ≠ 事实）</h3>%(summary)s
<div class="note">三个覆盖率口径不同，分别列示于 9.6，不做加权合并。</div></section>
%(body)s
<script type="application/json" id="t08-metrics">%(metrics)s</script>
"""


# ---------------------------------------------------------------- 自检

def add(items, cid, name, actual, expect, kind):
    items.append({"id": cid, "name": name, "actual": str(actual)[:200],
                  "expect": str(expect)[:200], "pass": actual == expect, "kind": kind})


TSCROLL_DT_RE = re.compile(r'<div class="tscroll"><table class="dt"')


def unwrapped_dt(text: str) -> int:
    """未套 .tscroll 的审计表数量：这类表在窄列容器里会被压成一字一行。"""
    return text.count('<table class="dt"') - len(TSCROLL_DT_RE.findall(text))


# 阳性/阴性对照：闸门必须能抓到漏套，也不把已套的误报为漏套
assert unwrapped_dt('<div class="tscroll"><table class="dt" id="a"></table></div>') == 0, "已包裹被误报"
assert unwrapped_dt('<table class="dt" id="a"></table>') == 1, "漏套未被抓到"
assert unwrapped_dt('<div class="tscroll"><table class="dt" id="a"></table>'
                    '<table class="dt" id="b"></table></div>') == 1, "同容器内漏套未被抓到"


def audit_text(doc: str, text: str, ctx: Doc, elems: dict) -> list[str]:
    """对一段 HTML 文本做审计；内存渲染与绕盘重读复用同一套判据。"""
    bad = []
    # 1) 区块齐全
    for key, _ in SECTIONS:
        if f'id="s{sid(key)}"' not in text:
            bad.append(f"缺区块 {key}")
    # 1b) 每张审计表都要有自己的横向滚动容器（否则窄视口下表头被压成一字一行）
    if n_unwrapped := unwrapped_dt(text):
        bad.append(f"有 {n_unwrapped} 张审计表缺少 .tscroll 横向滚动容器")
    # 2) 每张表的行数与渲染登记一致（表格按 tr 计，卡片按 data-card 计）
    for tid, want in ctx.rendered.items():
        got = text.count(f'<tr data-row="{attr(tid)}"')
        if got != want:
            bad.append(f"{tid}: HTML 内 {got} 行 ≠ 数据基 {want} 行")
    for tid, want in ctx.cards.items():
        got = text.count(f'data-card="{attr(tid)}"')
        if got != want:
            bad.append(f"{tid}: HTML 内 {got} 个卡片 ≠ 数据基 {want} 个对象")
    for tid in ctx.zeros:
        if f'data-zero="{attr(tid)}"' not in text:
            bad.append(f"{tid}: 空表未显式呈现（静默消失）")
    # 3) 逐字块必须能在 IR 里按原样回盘（大小写与空白敏感）
    for m in re.finditer(r'<div class="verb" data-e="([^"]*)">(.*?)</div>', text, re.S):
        eid, body = html.unescape(m.group(1)), html.unescape(m.group(2))
        raw = (elems.get(eid) or {}).get("text")
        if raw is None:
            bad.append(f"逐字块 element_id 不在 IR：{eid}")
            continue
        t = TRUNC_RE.sub("", body)
        if t and t not in raw:
            bad.append(f"逐字块与 IR 不符：{eid}")
    # 4) 归一化替代检测：原样匹配不上、但去掉空白并小写后能匹配 → 判为「用归一化文本冒充原文」
    for m in re.finditer(r'<div class="verb" data-e="([^"]*)">(.*?)</div>', text, re.S):
        eid, body = html.unescape(m.group(1)), html.unescape(m.group(2))
        raw = (elems.get(eid) or {}).get("text") or ""
        t = TRUNC_RE.sub("", body)
        if t and t not in raw and norm(t) and norm(t) in norm(raw):
            bad.append(f"归一化文本被当作逐字原文渲染：{eid}")
    # 4b) 逐字性标注必须与 IR 复验一致（标注不自证：审计时重新按 IR 判级）
    for m in re.finditer(r'<div class="uquote ([a-z\-]+)"(?: data-e="([^"]*)")?>(.*?)</div>', text, re.S):
        kind, eid, body = m.group(1), html.unescape(m.group(2) or ""), html.unescape(m.group(3))
        if kind == "uq-foreign":
            if eid:
                bad.append("uq-foreign 块不应带 data-e")
            continue
        if not eid:
            bad.append("上游引句块缺少 data-e，无法复验逐字性")
            continue
        raw = (elems.get(eid) or {}).get("text")
        if raw is None:
            bad.append(f"上游引句块 element_id 不在 IR：{eid}")
            continue
        t = re.sub(r'<span class="qlab">.*?</span>', "", body, flags=re.S)
        t = re.sub(r'<a class="anc"[^>]*>.*?</a>', "", t, flags=re.S)
        t = re.sub(r"<br\s*/?>", "", t)
        t = TRUNC_RE.sub("", html.unescape(re.sub(r"<[^>]+>", "", t))).strip()
        if not t:
            continue
        want = "verb" if t in raw else ("uq-norm" if norm(t) in norm(raw) else "uq-unbound")
        if want != kind:
            bad.append(f"逐字性标注与 IR 复验不符：{eid} 标注 {kind}，复验应为 {want}")
    # 5) 锚点闭环
    ids = set(re.findall(r'id="([^"]+)"', text))
    for href in set(re.findall(r'href="#([^"]+)"', text)):
        if href not in ids:
            bad.append(f"死链 #{href}")
    # 6) 关键数字必须与数据基一致（从 HTML 内嵌 JSON 重读）
    m = re.search(r'<script type="application/json" id="t08-metrics">(.*?)</script>', text, re.S)
    if not m:
        bad.append("缺内嵌 metrics JSON（页面数字无法复算）")
    else:
        blob = json.loads(m.group(1))
        fresh = doc_metrics(ctx.rows)
        for k, v in fresh.items():
            if k == "表行数":
                if blob.get("table_rows") != v:
                    bad.append(f"table_rows 与重算不一致：{blob.get('table_rows')} ≠ {v}")
            elif blob.get("counts", {}).get(k) != v:
                bad.append(f"{doc}/{k} 页面写 {blob.get('counts', {}).get(k)}，重算 {v}")
    return bad


def recount_qblocks(ctx: Doc) -> dict:
    """独立复算逐字性：只读 T07 行与本篇 IR，不使用渲染期间累加的任何计数器。"""
    elems = ctx.elems
    verb_n = norm_n = unloc_n = 0

    def grade(text, cell):
        nonlocal verb_n, norm_n, unloc_n
        s = TRUNC_RE.sub("", str(text or ""))
        if not s.strip():
            return
        toks = id_tokens(cell)
        hit = next((t for t in toks if t in elems), toks[0] if toks else str(cell or ""))
        raw = (elems.get(hit) or {}).get("text")
        if raw is None:
            unloc_n += 1
        elif s in raw:
            verb_n += 1
        elif norm(s) in norm(raw):
            norm_n += 1
        else:
            unloc_n += 1

    for r in ctx.rows["A_元数据与标签"]:
        if str(r.get("条目类型")) in ("元数据字段", "分类标签"):
            grade(r.get("原文引句"), r.get("证据element_id"))
    for r in ctx.rows["D_认知型知识"]:
        grade(r.get("陈述原文（逐字）"), r.get("证据element_id"))
        if str(r.get("条目类型")) == "认知型知识":
            grade(r.get("证据引句（逐字）"), r.get("证据element_id"))
    for r in ctx.rows["F_证据与专家绑定"]:
        grade(r.get("原文摘录（逐字，来自IR）"), r.get("element_id"))

    foreign = set()
    for tbl, col in (("A_元数据与标签", "证据element_id"), ("B_统一实体", "证据element_id"),
                     ("B2_原始记录映射", "证据element_id"), ("C_实验事实知识", "证据element_id"),
                     ("D_认知型知识", "证据element_id"), ("E_关系", "证据element_id"),
                     ("F_证据与专家绑定", "element_id")):
        for r in ctx.rows[tbl]:
            foreign |= {t for t in id_tokens(r.get(col)) if t not in elems}
    return {"verb": verb_n, "normonly": norm_n, "unlocatable": unloc_n, "foreign": sorted(foreign)}


def checks(docs: dict[str, Doc], texts: dict[str, str], inputs_before: dict, ctx_by_doc_elems) -> dict:
    items = []
    # 01 输出目录与历史 html/ 不重叠（不覆盖 U12e）
    add(items, "CTL-01", "输出目录不得是历史 html/ 或 index.html 所在目录（U12e 交付物不得被覆盖）",
        str(OUT.resolve()).lower() == str(LEGACY_HTML.resolve()).lower(), False, "negative")
    # 02 九张 T07 表的内容都必须在页面里出现（每表取其代表表 id / 卡片 id）
    tbl_probe = {"A_元数据与标签": "T91-tag", "B2_原始记录映射": "T97-records",
                 "C_实验事实知识": "T93-all", "D2_七类覆盖": "T94-cover",
                 "E_关系": "T97-relations", "F_证据与专家绑定": "T97-evidence",
                 "F2_覆盖与未解决": "T92-dupcand"}
    card_probe = {"B_统一实体": "T92-cards", "D_认知型知识": "T94-cards"}

    def missing_blocks(snips: dict[str, str]) -> list[str]:
        return ([f"{d}: {tbl} 未渲染（既无表格也无显式零登记 {tid}）"
                 for d, html_text in snips.items() for tbl, tid in tbl_probe.items()
                 if f'id="{tid}"' not in html_text and f'data-zero="{tid}"' not in html_text]
                + [f"{d}: {tbl} 未渲染（既无卡片也无显式零登记 {tid}）"
                   for d, html_text in snips.items() for tbl, tid in card_probe.items()
                   if f'data-card="{tid}"' not in html_text and f'data-zero="{tid}"' not in html_text])

    add(items, "CTL-02", "每篇 HTML 必须覆盖 T07 的九张表（A/B/B2/C/D/D2/E/F/F2 各有对应区块；"
                         "卡片区块须有真实卡片或显式零登记）",
        missing_blocks(texts), [], "positive")
    # 变异对照：真实渲染过卡片的页面，把卡片与显式零标记一起抹掉，判据必须报红——
    # 证明"显式零也算通过"不是把 CTL-02 变成恒绿。
    tgt = next((d for d, t in texts.items() if 'data-card="T94-cards"' in t), None)
    if tgt:
        scrub = {tgt: texts[tgt].replace('data-card="T94-cards"', 'data-x="T94-cards"')
                            .replace('data-zero="T94-cards"', 'data-x="T94-cards"')}
        add(items, "CTL-02m", "变异对照：抹掉认知型知识卡片区块（卡片与显式零同抹），CTL-02 必须报红",
            bool(missing_blocks(scrub)), True, "negative")
    else:
        add(items, "CTL-02m", "变异对照无法构造（无一篇渲染过 T94-cards 卡片）→ 视为不合格，不静默放行",
            "no-mutant", True, "negative")
    # 03/04 审计判据（区块齐全、行数、逐字、锚点、数字）
    flat = {d: audit_text(d, t, docs[d], ctx_by_doc_elems[d]) for d, t in texts.items()}
    add(items, "CTL-03", "§9.1–§9.8 八个审计区块每篇都必须齐备",
        {d: [x for x in v if x.startswith("缺区块")] for d, v in flat.items() if any(x.startswith("缺区块") for x in v)},
        {}, "positive")
    add(items, "CTL-04", "HTML 内每张表/每个卡片区块的渲染数量必须等于数据基数量（不截断、不省略、不静默消失）",
        {d: [x for x in v if "≠" in x or "静默消失" in x] for d, v in flat.items()
         if any("≠" in x or "静默消失" in x for x in v)}, {}, "positive")
    add(items, "CTL-05", "每个逐字块都必须能在 IR 原文里按原样回盘（空白与大小写敏感）",
        {d: [x for x in v if "逐字块" in x] for d, v in flat.items() if any("逐字块" in x for x in v)},
        {}, "positive")
    add(items, "CTL-06", "归一化（去空格/小写）文本不得被当作原文渲染",
        {d: [x for x in v if "归一化文本" in x] for d, v in flat.items() if any("归一化文本" in x for x in v)},
        {}, "negative")
    add(items, "CTL-07", "页内跳转锚点必须闭环（无死链）",
        {d: [x for x in v if x.startswith("死链")] for d, v in flat.items() if any(x.startswith("死链") for x in v)},
        {}, "positive")
    add(items, "CTL-08", "页面内嵌计数必须等于从 T07 JSONL 重算的计数",
        {d: [x for x in v if "重算" in x or "table_rows" in x] for d, v in flat.items()
         if any("重算" in x or "table_rows" in x for x in v)}, {}, "positive")
    # 09 与 T07 manifest 对账（同一数据基）
    t07 = read_json(SD / "single_doc_manifest.json", {}) or {}
    alias = {"证据数": "证据行数"}
    keys = ("原始记录数", "统一实体数", "具体实验样品数", "独立科学事实数", "认知型知识数", "关系数", "证据数")
    mismatch = []
    for d, ctx in docs.items():
        per = ((t07.get("counts") or {}).get("per_document") or {}).get(d) or {}
        if not per:
            mismatch.append(f"{d}: T07 manifest 无该篇计数")
        for k in keys:
            if k in per and per[k] != ctx.metrics.get(alias.get(k, k)):
                mismatch.append(f"{d}/{k}: T07={per[k]} T08={ctx.metrics.get(alias.get(k, k))}")
    add(items, "CTL-09", "HTML 的数据基与 T07 出口逐篇对账（同一份行，不许第二套数）", mismatch, [], "positive")
    # 10 三个覆盖率分别报告且互不合并
    tri = []
    for d, ctx in docs.items():
        labels = ("源单元覆盖率", "任务覆盖率", "独立参考事实召回率")
        if not all(x in texts[d] for x in labels):
            tri.append(f"{d}: 三项覆盖率标签缺失")
        if ctx.cov["cited_ratio"] == ctx.cov["unique_task_coverage"] == ctx.recall["严格口径召回率"]:
            tri.append(f"{d}: 三个数字完全相同，疑似同一个数被复制成三项")
    add(items, "CTL-10", "源单元覆盖率、任务覆盖率、独立参考事实召回率必须分别出现（§9.6）", tri, [], "positive")
    # 11 八类状态都要有列（包括计数为 0 的显式零）
    st_bad = []
    for d, ctx in docs.items():
        for s in UNIT_STATES:
            if f'>{esc(s)}<' not in texts[d] and s not in ("S1 原文内容",):
                if s.split(" ", 1)[1] not in texts[d]:
                    st_bad.append(f"{d}: 状态列缺失 {s}")
    add(items, "CTL-11", "§9.6 八类状态逐列呈现，零也要显式写零", st_bad, [], "positive")
    # 12 §9.2 重复候选与 §9.4 七类覆盖必须逐条在场
    miss = []
    for d, ctx in docs.items():
        for r in ctx.rows["F2_覆盖与未解决"]:
            if r.get("类型") == "重复候选待专家裁定" and esc(r.get("对象")) not in texts[d]:
                miss.append(f"{d}: 重复候选 {r.get('对象')} 未渲染")
        for r in ctx.rows["D2_七类覆盖"]:
            if esc(r.get("认知知识类别")) not in texts[d]:
                miss.append(f"{d}: 七类覆盖 {r.get('认知知识类别')} 未渲染")
    add(items, "CTL-12", "重复候选待裁定与七类覆盖（含显式零）必须逐条出现在 HTML", miss, [], "positive")
    # 13 §9.5 链路每行都有定义/任务/证据三段，缺的必须标 UNAVAILABLE 而不是留空
    empty_cell = []
    for d, ctx in docs.items():
        seg = re.search(r'<table class="dt" id="T95-chain">.*?</table>', texts[d], re.S)
        if not seg:
            empty_cell.append(f"{d}: 缺 9.5 链路表")
            continue
        for row in re.findall(r'<tr data-row="T95-chain">(.*?)</tr>', seg.group(0), re.S):
            cells = re.findall(r"<td>(.*?)</td>", row, re.S)
            if len(cells) != 13:
                empty_cell.append(f"{d}: 链路表列数 {len(cells)} ≠ 13")
                break
            for i, c in enumerate(cells):
                if c.strip() == "":
                    empty_cell.append(f"{d}: 链路表第 {i} 列空白（应标注为无，不留空）")
                    break
    add(items, "CTL-13", "§9.5 链路表每格非空：缺环节要写「无」并说明，不许空白格", empty_cell, [], "positive")
    # 14 上游只读
    add(items, "CTL-14", "所有输入台账在本工具运行前后 sha256 未变（本工具绝不写上游）",
        all(digest(pathlib.Path(p)) == h for p, h in inputs_before.items()), True, "positive")
    add(items, "CTL-14b", "本工具 LLM 调用次数为 0（纯排版与重算，不产生新抽取）", LLM_CALLS, 0, "negative")
    # 15 变异对照 A：把一条逐字块换成归一化文本，CTL-05 同款判据必须报红
    mutant = None
    for d, t in texts.items():
        m = re.search(r'<div class="verb" data-e="[^"]*">([^<]{20,})</div>', t)
        if m:
            mutant = (d, t.replace(m.group(0), m.group(0).replace(m.group(1), norm(m.group(1)))))
            break
    caught = False
    if mutant:
        d, mt = mutant
        got = [x for x in audit_text(d, mt, docs[d], ctx_by_doc_elems[d]) if "逐字块" in x or "归一化文本" in x]
        caught = bool(got)
    add(items, "CTL-15m", "变异对照：把逐字块替换成去空格小写文本，判据必须报红（证明 CTL-05/06 是活的）",
        caught, True, "negative")
    # 16 变异对照 B：注入假计数
    fake = json.dumps({**json.loads(re.search(r'id="t08-metrics">(.*?)</script>', next(iter(texts.values())), re.S).group(1)),
                       "counts": {**json.loads(re.search(r'id="t08-metrics">(.*?)</script>', next(iter(texts.values())), re.S).group(1))["counts"],
                                  "统一实体数": -999}})
    d0 = next(iter(texts))
    mutated = texts[d0].replace(re.search(r'id="t08-metrics">(.*?)</script>', texts[d0], re.S).group(1), fake)
    add(items, "CTL-16m", "变异对照：把统一实体数改成假值，页面与数据基的对账必须报不一致",
        bool([x for x in audit_text(d0, mutated, docs[d0], ctx_by_doc_elems[d0]) if "重算" in x]), True, "negative")
    # 17 变异对照 C：删掉一行原始记录，行数判据必须报红
    if '<tr data-row="T97-records"' in texts[d0]:
        head = texts[d0]
        start = head.index('<tr data-row="T97-records"')
        end = head.index("</tr>", start) + len("</tr>")
        cut = head[:start] + head[end:]
        add(items, "CTL-17m", "变异对照：删掉一行原始记录，渲染行数对账必须报红（证明 CTL-04 是活的）",
            bool([x for x in audit_text(d0, cut, docs[d0], ctx_by_doc_elems[d0]) if "≠" in x]), True, "negative")
    else:
        add(items, "CTL-17m", "变异对照无法构造（没有可删的行）→ 视为不合格，不静默放行", "no-mutant", True, "negative")
    # 18 逐字性标注必须与 IR 复验一致（audit_text 4b 单列成闸门）
    add(items, "CTL-18", "上游引句块的逐字性标注必须与 IR 独立复验一致（标注不自证）",
        {d: [x for x in v if x.startswith("逐字性标注") or x.startswith("上游引句块")] for d, v in flat.items()
         if any(x.startswith("逐字性标注") or x.startswith("上游引句块") for x in v)}, {}, "positive")
    # 19/20 披露文案与独立复算对账
    qbad = []
    for d, ctx in docs.items():
        blob = json.loads(re.search(r'id="t08-metrics">(.*?)</script>', texts[d], re.S).group(1))
        for key in ("verb_blocks", "normonly_blocks", "unlocatable_blocks", "grounded_claim_break"):
            if f'<b>{blob[key]}</b>' not in texts[d]:
                qbad.append(f"{d}: 披露文案未写出 {key}={blob[key]}（页面数字与文案脱钩）")
        rc = recount_qblocks(ctx)
        for k, kk in (("normonly", "normonly_blocks"), ("unlocatable", "unlocatable_blocks")):
            if blob.get(kk) != rc[k]:
                qbad.append(f"{d}: 页面 {kk}={blob.get(kk)} ≠ 独立复算 {rc[k]}")
        disclosed = set(blob.get("foreign_element_ids") or {})
        hidden = set(rc["foreign"]) - disclosed
        if hidden:
            qbad.append(f"{d}: 数据里有跨件 element_id 未被页面披露 {sorted(hidden)[:5]}")
        for x in sorted(disclosed):
            if esc(x) not in texts[d]:
                qbad.append(f"{d}: 跨件 element_id {x} 登记了却没出现在页面上")
    add(items, "CTL-19", "跨件/非逐字的披露数字必须同时出现在页面文案与内嵌 metrics，且等于独立复算",
        qbad, [], "positive")
    c20 = []
    for d, ctx in docs.items():
        fr = recount_qblocks(ctx)["foreign"]
        for x in fr:
            if f'href="#E-{sid(x)}"' in texts[d]:
                c20.append(f"{d}: 跨件 id {x} 仍生成了页内跳转（应为标注而非链接）")
        if fr and 'class="anc anc-x"' not in texts[d] and "✗不在本篇IR" not in texts[d]:
            c20.append(f"{d}: 有 {len(fr)} 个跨件 id 但页面无任何标注样式")
    add(items, "CTL-20", "跨件 element_id 必须渲染为显式标注而非可点击锚点（FU001-SI1 附件身份缺口）",
        c20, [], "positive")
    # 21 变异对照 D：把一个非逐字块的「非逐字」标注摘掉冒充原文
    mm = None
    for d, t in texts.items():
        m = re.search(r'<div class="uquote uq-norm" (data-e="[^"]*")>', t)
        if m:
            mm = (d, t.replace(m.group(0), f'<div class="verb" {m.group(1)}>'))
            break
    if mm:
        d, mt = mm
        hit = [x for x in audit_text(d, mt, docs[d], ctx_by_doc_elems[d])
               if "逐字块" in x or "归一化文本" in x]
        add(items, "CTL-21m", "变异对照：把「非逐字」标注摘掉冒充原文，判据必须报红（证明 CTL-05/06/18 是活的）",
            bool(hit), True, "negative")
    else:
        add(items, "CTL-21m", "变异对照无法构造（页面没有非逐字块可冒充）→ 视为不合格，不静默放行",
            "no-mutant", True, "negative")
    return {"items": items, "failed": [c["id"] for c in items if not c["pass"]], "total": len(items),
            "positive": sum(1 for c in items if c["kind"] == "positive"),
            "negative": sum(1 for c in items if c["kind"] == "negative"),
            "per_document_audit": {d: v for d, v in flat.items() if v}}


def disk_recheck(docs: dict[str, Doc], elems: dict) -> dict:
    """绕盘复验：只信盘上的 HTML 与台账，不用内存里说过的话。"""
    bad, items = [], []
    for d, ctx in docs.items():
        path = OUT / f"{d}.html"
        text = path.read_text(encoding="utf-8")
        issues = audit_text(d, text, ctx, elems[d])
        items.append({"document_id": d, "bytes": path.stat().st_size, "issues": issues})
        bad += [f"{d}: {x}" for x in issues]
    # 历史交付物未被覆盖
    legacy = []
    if LEGACY_HTML.exists():
        for p in sorted(LEGACY_HTML.glob("*.html")):
            legacy.append(f'{p.name}:{digest(p)[:12]}')
    return {"items": items, "failed": bad, "legacy_html_untouched": legacy}


# ---------------------------------------------------------------- 汇总与主流程

def build_summary(docs, ctl, recheck, wall, inputs_unmodified) -> str:
    L = ["# T08 单篇科研专家审计 HTML", ""]
    L.append(f"- 生成时间 {datetime.now(timezone.utc).isoformat()}；wall {wall:.2f} s；LLM 调用 0 次")
    L.append(f"- 数据基：T07 单篇结构化数据出口 JSONL（`{SD}`）；输出目录 `{OUT}`")
    L.append(f"- 上游输入 sha256 运行前后未变 = {inputs_unmodified}")
    L.append("")
    L.append("| 文献 | 记录 | 实体 | 样品 | 事实 | 认知知识 | 关系 | 证据行 | 源单元覆盖率 | 任务覆盖率 | 参考事实召回(严格) | HTML 字节 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for d, ctx in docs.items():
        m = ctx.metrics
        L.append(f"| {d} | {m['原始记录数']} | {m['统一实体数']} | {m['具体实验样品数']} | "
                 f"{m['独立科学事实数']} | {m['认知型知识数']} | {m['关系数']} | {m['证据行数']} | "
                 f"{ctx.cov['cited_ratio']} | {ctx.cov['unique_task_coverage']} | "
                 f"{ctx.recall['严格口径召回率']} | {(OUT / (d + '.html')).stat().st_size} |")
    L.append("")
    L.append("## 三个覆盖率各自的口径（禁止合并成一个数）")
    for d, ctx in docs.items():
        L.append(f"- **{d}** 源单元 {ctx.cov['cited_units']}/{ctx.cov['source_units']}＝{ctx.cov['cited_ratio']}；"
                 f"任务 {sum(1 for t in ctx.cov['tasks'].values() if str(t['state']).startswith('COVERED'))}"
                 f"/{ctx.cov['unique_tasks']}＝{ctx.cov['unique_task_coverage']}；"
                 f"参考事实（原始）{ctx.recall['原始口径HIT数']}/{ctx.recall['可评事实数']}＝{ctx.recall['原始口径召回率']}，"
                 f"（严格）{ctx.recall['严格口径HIT数']}/{ctx.recall['可评事实数']}＝{ctx.recall['严格口径召回率']}")
    L.append("")
    L.append("## 八类状态命中的原文单元数")
    L.append("| 文献 | " + " | ".join(UNIT_STATES) + " | IR 单元总数 |")
    L.append("|---|" + "---|" * (len(UNIT_STATES) + 1))
    for d, ctx in docs.items():
        cnt = {s: sum(1 for st in ctx.states.values() if s in st) for s in UNIT_STATES}
        L.append(f"| {d} | " + " | ".join(str(cnt[s]) for s in UNIT_STATES) + f" | {len(ctx.elems)} |")
    L.append("")
    L.append("## 空表与显式零（必须逐条登记，不许静默消失）")
    for d, ctx in docs.items():
        L.append(f"- {d}: {json.dumps(sorted(ctx.zeros), ensure_ascii=False)}")
    L.append("")
    L.append("## 自检")
    L.append(f"- 控制项 {ctl['total']} 条（正面 {ctl['positive']}、负面/变异 {ctl['negative']}），失败 {ctl['failed']}")
    L.append(f"- 绕盘复验失败 {len(recheck['failed'])} 条：{recheck['failed'][:6]}")
    L.append(f"- 历史 html/ 未被写入：{len(recheck['legacy_html_untouched'])} 个文件 sha 已登记")
    L.append("")
    L.append("## 已知限制（如实报告）")
    L.append("- FINDING-T08-001：记录/实体行没有 extraction task id，任务→记录回链只能按表面写法与分块推断；"
             "仅关系行中内嵌 ET 编号的部分可机械回链。")
    L.append("- FINDING-T08-002：图片/图表单元在 IR 中无正文文本，预处理不做 OCR 解读，"
             "§9.8 对此显式标注而非留空。")
    L.append("- FINDING-T08-003：HTML 是审计辅助物，不承载判决；T06 严格口径的 HIT/CONFLICT 全部按原样连接展示。")
    L.append("")
    L.append("## 原文可核查性实测（独立复算，不引用渲染期计数）")
    L.append("| 文献 | 逐字命中的引句块 | 需去空白才匹配 | 本篇 IR 定位不到 | 跨件 element_id |")
    L.append("|---|---|---|---|---|")
    for d, ctx in docs.items():
        q = recount_qblocks(ctx)
        L.append(f"| {d} | {q['verb']} | {q['normonly']} | {q['unlocatable']} | "
                 f"{len(q['foreign'])}{'：' + ', '.join(q['foreign'][:5]) if q['foreign'] else ''} |")
    L.append("")
    L.append("- FINDING-T08-004：附件（FU001-SI1）的元数据证据里混有母件 element_id，"
             "本页只标注不跳转，说明上游未分离「附件身份」。")
    L.append("- FINDING-T08-005：上游引句字段多数不是 IR 逐字（去空白后才能匹配），"
             "本页用「非逐字」样式呈现并给出该单元 IR 原文跳转，不以归一化文本替代原文。")
    L.append("- FINDING-T08-006：D 表标注 GROUNDED 但按 IR 逐字回盘失败的字段处数为 "
             + "、".join(f"{d} {ctx.grounded_claim_break}" for d, ctx in docs.items())
             + "；判决按上游原样连接，本页只登记差异。")
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--document-id", action="append", default=None)
    args = ap.parse_args(argv)
    started = time.time()
    OUT.mkdir(parents=True, exist_ok=True)

    docs_found, t07_manifest = discover_docs()
    if args.document_id:
        docs_found = [d for d in docs_found if d in set(args.document_id)]

    inputs = [SD / d / f"{t}.jsonl" for d in docs_found for t in TABLES]
    inputs += [p for p in (COV_PATH, FRV_PATH, RPM_PATH, SD / "single_doc_manifest.json",
                           CFG_PATH, registry_path()) if p]
    inputs_before = {str(p): digest(pathlib.Path(p)) for p in inputs if pathlib.Path(p).exists()}

    elems_all = load_elements(docs_found)
    cov = read_json(COV_PATH, {"chunks": []}) or {"chunks": []}
    verdicts = read_jsonl(FRV_PATH)
    plans = route_plan_paths()
    term_keys = set()
    raw_plans = {}
    for d in docs_found:
        rel = plans.get(d)
        plan = read_json(PILOT / str(rel), {}) if rel else {}
        raw_plans[d] = plan
        for r in plan.get("routes") or []:
            v = r.get("vocabulary_ref") or {}
            if v.get("registry_id"):
                term_keys.add((str(v.get("registry_id")), str(v.get("term_id"))))
    registry = load_registry(term_keys)

    docs: dict[str, Doc] = {}
    texts: dict[str, str] = {}
    for d in docs_found:
        rows = load_tables(d)
        sec_map, _ = epi.section_index(d)
        ctx = Doc(d, rows, elems_all.get(d, {}), doc_coverage(d, cov), doc_recall(d, verdicts),
                  raw_plans.get(d, {}), registry, sec_map, t07_manifest)
        texts[d] = ctx.render()
        (OUT / f"{d}.html").write_text(texts[d], encoding="utf-8")
        docs[d] = ctx

    ctl = checks(docs, texts, inputs_before, elems_all)
    recheck = disk_recheck(docs, elems_all)
    wall = time.time() - started
    qstats = {d: recount_qblocks(ctx) for d, ctx in docs.items()}

    manifest = {
        "unit": f"{BATCH_LABEL} FINAL T08 单篇科研专家审计 HTML",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "wall_seconds": round(wall, 2),
        "llm_calls": LLM_CALLS,
        "data_basis": {"single_doc_dir": str(SD), "coverage": str(COV_PATH),
                       "fact_verdicts": str(FRV_PATH), "route_plan_manifest": str(RPM_PATH),
                       "registry_terms": str(registry_path()), "ir": str(PILOT / "output/document_ir")},
        "output_dir": str(OUT),
        "documents": {d: {"metrics": ctx.metrics, "coverage": {k: v for k, v in ctx.cov.items()
                                                               if k not in ("tasks", "chunk_rows")},
                          "coverage_task_states": {k: v.get("state") for k, v in ctx.cov["tasks"].items()},
                          "recall": {k: v for k, v in ctx.recall.items() if k != "逐条"},
                          "unit_state_counts": {s: sum(1 for st in ctx.states.values() if s in st)
                                                for s in UNIT_STATES},
                          "ir_units": len(ctx.elems),
                          "explicit_zero_tables": sorted(ctx.zeros),
                          "rendered_rows": ctx.rendered,
                          "verbatim_audit": {**qstats[d], "foreign": qstats[d]["foreign"]},
                          "html": str(OUT / f"{d}.html"),
                          "html_sha256": digest(OUT / f"{d}.html")}
                      for d, ctx in docs.items()},
        "known_limitations": ["FINDING-T08-001 任务级回链缺口",
                              "FINDING-T08-002 图片单元无 OCR 文本",
                              "FINDING-T08-003 HTML 不承载判决",
                              "FINDING-T08-004 跨件 element_id（附件身份未分离）："
                              + "; ".join(f"{d}:{len(v['foreign'])}" for d, v in qstats.items()),
                              "FINDING-T08-005 上游引句字段非逐字："
                              + "; ".join(f"{d} 非逐字 {v['normonly']}/定位不到 {v['unlocatable']}"
                                          for d, v in qstats.items()),
                              "FINDING-T08-006 上游 GROUNDED 声明与 IR 逐字回盘不一致："
                              + "; ".join(f"{d}:{ctx.grounded_claim_break}" for d, ctx in docs.items())],
        "self_checks": ctl,
        "disk_recheck": recheck,
        "inputs_sha256_before": inputs_before,
        "inputs_sha256_after": {p: digest(pathlib.Path(p)) for p in inputs_before},
        "legacy_html_untouched": recheck["legacy_html_untouched"],
    }
    manifest["inputs_unmodified"] = (manifest["inputs_sha256_before"] == manifest["inputs_sha256_after"])
    manifest["result"] = ("PASS" if not ctl["failed"] and not recheck["failed"]
                          and manifest["inputs_unmodified"] and docs else "FAIL")
    (OUT / "audit_html_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    (OUT / "T08_SUMMARY.md").write_text(
        build_summary(docs, ctl, recheck, wall, manifest["inputs_unmodified"]), encoding="utf-8")
    print(json.dumps({"result": manifest["result"], "documents": list(docs),
                      "failed_checks": ctl["failed"], "recheck_failed": recheck["failed"],
                      "wall_seconds": manifest["wall_seconds"], "llm_calls": LLM_CALLS,
                      "output_dir": str(OUT)}, ensure_ascii=False))
    return 0 if manifest["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
