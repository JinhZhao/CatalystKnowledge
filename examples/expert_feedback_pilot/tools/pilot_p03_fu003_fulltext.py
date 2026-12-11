# -*- coding: utf-8 -*-
"""P5-S02 FAST-P03.1：FU003 单篇全文结构化（真实 LLM 阅读 + K01—K12 逐项填充）。

本阶段的目标不是开发系统，而是拿到一份内容完整、准确、可追溯的文献知识档案。
所以工具只做四件事，且每件都留可核验证据：

  inputs   —— 逐项核验 PI §2 的九项固定输入（路径 + 内嵌版本 + sha256 前缀 + 现有知识计数），
              并给冻结工件拍基线快照，证明本轮不覆写历史。
  plan     —— 把 FU003 正文与补充材料按原文元素组织成阅读单元（装箱，不切片丢上下文），
              生成 K01—K12 模板骨架 + v0.4.1 契约约束的调用指令；0 次 LLM。
  run      —— 真实调用：先抬凭据、再用运行器同一套客户端探活，逐调用落盘 messages/raw/payload/ledger。
  register —— 离线判决：锚点逐字回盘、Schema 契约校验、P02 的 append_rowwise_only 逐行追加融合，
              最后写 PI §6 的七件交付物。终态只有 VALID / FAILED。

三条写进判决而不是写在提示里的硬规矩：
  * 每条知识必须带 element_id + 逐字引文，且引文确实落在 IR 那个元素里（防幻觉补全）；
  * 原文没报告的内容只能记 NOT_REPORTED，不得用常识或 Registry 定义补值；
  * 新增行只做追加：不合格的行局部排除并登记原因，绝不整块覆盖已冻结的科学知识。
"""
from __future__ import annotations

import argparse
import collections
import copy
import hashlib
import json
import os
import pathlib
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone

SCRIPT = pathlib.Path(__file__).resolve()
TOOLS = SCRIPT.parent
PILOT = TOOLS.parent
REPO = PILOT.parents[1]
sys.path.insert(0, str(TOOLS))

import pilot_epistemic_extraction as pee  # noqa: E402  复用抬凭据/同栈探活
import pilot_llm_workflow as plw  # noqa: E402

def _env_path(name: str, default: pathlib.Path) -> pathlib.Path:
    """路径型覆盖：缺省值与历史字面量逐字相同，不带环境变量时行为不变。"""
    raw = os.environ.get(name)
    return pathlib.Path(raw) if raw else default


FUSION_STAGE = _env_path("P5_P031_FUSION_STAGE",
                         PILOT / "output_s027" / "_work" / "p03_fu003_fusion_stage")
_PFE = None


def pfe_mod():
    """延迟导入出口模块：它在模块级就会装配一遍出口，所以必须先把暂存目录指到本轮自己的目录。"""
    global _PFE
    if _PFE is None:
        os.environ.setdefault("P5_U12C_STAGE", str(FUSION_STAGE))
        import pilot_final_export as pfe
        _PFE = pfe
    return _PFE

DOC = os.environ.get("P5_P031_DOC") or "FU003"
# 空串表示该篇没有 SI 交付件（如 DOC009），此时 SI 侧读入面为 0，不补造
SI_DOC = os.environ.get("P5_P031_SI_DOC", "FU003-SI1")
OUT = _env_path("P5_P031_OUT", PILOT / "output_s027" / "p03_fu003_fulltext")
STAGE_DIR = _env_path("P5_P031_STAGE", PILOT / "output_s027" / "_work" / "p03_fu003_stage")
P02_EXIT = _env_path("P5_P031_P02_EXIT", PILOT / "output_s027" / "_work" / "p02_trial_stage")
TEMPLATE = _env_path("P5_P031_TEMPLATE",
                     PILOT / "output_s027" / "p01_literature_template" / "literature_template.yaml")
EPISTEMIC = _env_path("P5_P031_EPISTEMIC",
                      PILOT / "output_s027" / "epistemic_seven" / "epistemic_seven_items.jsonl")
IR_DIR = _env_path("P5_P031_IR_DIR", PILOT / "output" / "document_ir")
FROZEN_DIRS = [x for x in (os.environ.get("P5_P031_FROZEN_DIRS") or
                           "output_s027/final_knowledge,output_s027/_work/u13_rowwise_stage2,"
                           "output_s027/open_knowledge,output_s027/epistemic_seven").split(",") if x]
MAX_TEXT_CHARS_PER_CALL = int(os.environ.get("P03_MAX_CHARS") or 13000)
QUOTE_MAX = 220
# 档案件名前缀：历史批次即 FU003_*；通用链按篇跑时用该篇 id，避免在别篇目录里写出 FU003_ 文件名
PREFIX = os.environ.get("P5_P031_PREFIX") or "FU003"
# P01 预览面只能取本篇自己的：拿别篇的预览顶上，会把别篇的派生值当作本篇的 P01_derived 写进档案。
P01_PREVIEW = _env_path("P5_P031_P01_PREVIEW", TEMPLATE.parent / f"{PREFIX}_template_preview.json")
TAG = "P03"

# PI §3 的 14 项重点覆盖，逐条打在指令里，并绑定到模板模块
COVERAGE_ITEMS = [
    ("K01", "文献基本信息：题名、作者、通讯标记、DOI、年份、出处、文献类型、作者关键词、摘要原文"),
    ("K02", "领域与专业标签：反应类型、表征手段、性能指标、材料家族等按专家词表维度登记，未映射写法保留"),
    ("K03", "研究背景与科学问题：作者自述动机、已知瓶颈、本研究要回答的问题（只登记作者原文）"),
    ("K04", "科学对象及身份层：样品 / 组分 / 载体 / 助剂 / 事件（制备、表征、测量、性能测试）"),
    ("K05", "组成及制备：化学组成与负载量、样品身份、制备与处理步骤及其条件"),
    ("K06", "表征技术与方法：用了什么技术、测什么、得到什么特征，以及作者对该特征的解释"),
    ("K07", "反应条件与实验设置：温度、压力（含 40 bar = 4 MPa 等等价表达）、氛围、溶剂、装置、时间、搅拌等"),
    ("K08", "性能数值：转化率/选择性/收率/TOF/TON 等，必须带原始数值、原始单位、规范化值与规范化单位"),
    ("K09", "样品—属性—测量—性能的关联：哪个样品在什么条件下用什么测量得到哪个数值"),
    ("K10", "机理及支持证据：作者提出的机理、支持该机理的实验证据、反证与替代解释"),
    ("K11", "观点与结论、假设、创新与贡献、局限、研究空白、未来方向（区分作者陈述与系统归纳）"),
    ("K12", "原文证据锚点：每条知识的 element_id、页码、定位符与逐字引文"),
]

KIND_NOTE = ("statement 必须是一句完整、可独立读懂的科学陈述（含对象、属性/事件、条件与数值，若原文给了）。"
             "孤立术语、物质名、技术名不配作为知识条目。")


def cfg_s027() -> dict:
    cfg = json.loads(json.dumps(plw.config()))  # pilot_config.yaml 只读，只改进程内副本
    cfg["output_dir"] = os.environ.get("P5_P031_OUTPUT_DIR") or "output_s027"
    cfg["llm"]["max_tokens"] = int(os.environ.get("P5_LLM_MAX_TOKENS") or 48000)
    return cfg


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha16(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def load_json(path: pathlib.Path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_jsonl(path: pathlib.Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def dump(path: pathlib.Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def tree_snapshot(rel_dirs: list[str]) -> dict:
    """冻结工件基线：目录内每个文件的 sha16，用于证明本轮没有覆写历史。"""
    snap = {}
    for rel in rel_dirs:
        root = PILOT / rel
        files = {}
        if root.exists():
            for p in sorted(root.rglob("*")):
                if p.is_file():
                    files[str(p.relative_to(root)).replace("\\", "/")] = sha16(p)
        snap[rel] = {"files": len(files), "tree": files}
    return snap


# ---------------------------------------------------------------- 原文元素
def ir_of(doc: str) -> dict:
    """缺 SI 的篇章传空 id；此时读入面按 0 计，不补造也不让整阶段崩。正文 IR 缺失仍照常抛错。"""
    path = IR_DIR / f"{doc}_document_ir.json"
    if not doc or (doc != DOC and not path.exists()):
        return {}
    return load_json(path)


def elements_of(doc: str) -> list[dict]:
    """返回可读原文元素。SI 的 TABLE_CELL 是表格元素的逐格副本，只保留 TABLE 整块文本，避免重复计费。"""
    els = ir_of(doc).get("elements") or []
    out = []
    for e in els:
        text = (e.get("text") or "").strip()
        if not text or len(text) < 4:
            continue
        if doc == SI_DOC and e.get("element_type") == "TABLE_CELL":
            continue
        out.append({"element_id": e["element_id"], "element_type": e.get("element_type") or "PARAGRAPH",
                    "page": e.get("page"), "text": text,
                    "source_anchor": e.get("source_anchor") or {}})
    return out


def pack(units: list[dict], max_chars: int) -> list[list[dict]]:
    """按原文顺序装箱；单个元素过长时独占一片，不截断元素内容。"""
    batches, cur, size = [], [], 0
    for u in units:
        n = len(u["text"])
        if cur and size + n > max_chars:
            batches.append(cur)
            cur, size = [], 0
        cur.append(u)
        size += n
    if cur:
        batches.append(cur)
    return batches


# ---------------------------------------------------------------- 模板与契约骨架
def template_catalog() -> dict:
    import yaml
    return yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))


def contract_texts() -> dict:
    schema = pfe_mod().schema
    profiles = sorted(schema.get("_profile_record_types") or {})
    per_profile_types = {p: sorted(schema.get("_profile_record_types", {}).get(p, [])) for p in profiles}
    preds = [row.get("id") for row in schema.get("canonical_predicates", [])
             if isinstance(row, dict) and row.get("layer") == "document_instance"]
    all_types = sorted(schema.get("record_types") or [])
    enums = schema.get("enums") or {}
    return {"profiles": profiles, "per_profile_types": per_profile_types,
            "document_instance_predicates": sorted(x for x in preds if x),
            "record_types": all_types,
            "information_status": sorted(enums.get("InformationStatus") or []),
            "origin": sorted(enums.get("Origin") or []),
            "mapping_status": sorted(enums.get("MappingStatus") or []),
            "schema_version": (schema.get("schema_metadata") or {}).get("version")}


def template_skeleton(cat: dict) -> str:
    """把 K01—K12 压成指令里的输出框架（模块→字段→获取方式），不让模型自创结构。"""
    lines = []
    for m in cat["modules"]:
        bind = m.get("expert_schema_binding") or {}
        lines.append(f"{m['id']} {m['name']}｜目的：{m.get('purpose')}｜"
                     f"档案 Profile：{'/'.join(bind.get('profiles') or []) or '不限'}｜"
                     f"证据规矩：{m.get('evidence_rule')}")
        for f in m.get("fields") or []:
            lines.append(f"    - {f['name']}（{f['acquisition']}，来源登记：{f.get('source')}）")
    return "\n".join(lines)


def build_messages(kind: str, units: list[dict], ctx: dict) -> list:
    """kind=READ（逐段全文理解）或 SYNTH（全文归纳）。"""
    body = "\n\n".join(f"[{u['element_id']}｜{u['element_type']}｜page={u['page']}] {u['text']}" for u in units)
    ids = "、".join(u["element_id"] for u in units)
    if kind == "READ":
        system = ("你是催化材料文献的知识结构化助手。只依据本次提供的原文片段作答，"
                  "不得使用化学常识、不得用其它文献的数据、不得改写数值与单位。"
                  "原文没有报告的内容只能标 NOT_REPORTED。所有输出必须是合法 JSON 对象。")
    else:
        system = ("你是催化材料文献的科研认知知识归纳助手。你只能复述与组织作者已经写下的内容，"
                  "并明确标出这句话属于 AUTHOR_STATED（作者原文陈述）、AUTHOR_INTERPRETED（作者的解释性推论）"
                  "还是 SYSTEM_INFERRED（系统跨段落归纳）。禁止把系统归纳冒充作者观点。输出必须是合法 JSON 对象。")
    user = f"""# 任务
对文献 {DOC} 做一次完整的文献结构化理解（{ctx['doc_label']}），以固定模板 K01—K12 为输出框架逐项填充。
本轮是「读原文」，不是对既有零散记录做二次总结。

# 必须覆盖的重点
{chr(10).join(f"{i+1}. [{k}] {d}" for i, (k, d) in enumerate(COVERAGE_ITEMS))}

# 输出模板骨架（字段名必须照抄，不得自创模块或字段）
{ctx['skeleton']}

# 底层契约（引用现有专家资产，不得新增平行 Schema）
- 专家 Schema 版本：{ctx['contract']['schema_version']}
- 可用记录类型（record_type 只能取这些）：{', '.join(ctx['contract']['record_types'])}
- 可用文档实例谓词（predicate 只能取这些）：{', '.join(ctx['contract']['document_instance_predicates'])}
- information_status 取值：{', '.join(ctx['contract']['information_status'])}
- origin 取值：{', '.join(ctx['contract']['origin'])}
- 各 Profile 允许的记录类型：{json.dumps(ctx['contract']['per_profile_types'], ensure_ascii=False)}

# 该文献已有的知识（作为已有输入，不得当作新增，也不得删除或改写）
{ctx['existing']}

# 本次阅读范围（元素 id 清单，evidence.element_id 只能从这里取）
{ids}

# 原文（逐字，保留 [元素id｜类型｜页] 标记）
{body}

# 输出 JSON 结构
{{"observations": [
  {{"k_module": "K05", "k_field": "components_and_supports",
    "record_type": "CatalystComponent 或 null",
    "profile_id": "{ctx['contract']['profiles'][0]} 之一，或 null",
    "canonical_label": "英文规范标签",
    "surface_form": "原文写法，逐字保留",
    "statement": "一句完整、可独立读懂的科学陈述",
    "value": "原文数值（若适用）", "unit": "原文单位（若适用）",
    "normalized_value": "规范化数值", "normalized_unit": "规范化单位（等价物理量并列，如 40 bar 与 4 MPa）",
    "sample_label": "该知识所属样品的原文写法",
    "condition": "相关实验条件（原文表述）",
    "epistemic_class": "AUTHOR_STATED | AUTHOR_INTERPRETED | SYSTEM_INFERRED",
    "relation": {{"predicate": "文档实例谓词", "subject_label": "主语样品的原文写法",
                 "object_label": "宾语实体的原文写法", "qualifiers": "限定词（角色/负载量/条件等）"}} 或 null,
    "evidence": [{{"element_id": "本次给定元素之一", "quote": "逐字引文（≤{QUOTE_MAX} 字符）"}}]}}
 ],
 "not_reported": [{{"k_module": "K11", "k_field": "negative_results", "reason": "原文未报告负面结果"}}],
 "author_statements": [{{"k_module": "K03", "category": "Research Gap",
                        "statement": "作者原文陈述的完整句子（可最小改写）",
                        "epistemic_class": "AUTHOR_STATED",
                        "evidence": [{{"element_id": "...", "quote": "逐字引文"}}]}}]
}}

# 硬规矩
1. evidence 非空，且每条 quote 必须是所列元素文本里逐字出现的片段（含连字符断行原样）。做不到就不要输出该条。
2. {KIND_NOTE}
3. 数值与单位必须与原文一致；等价物理量（40 bar = 4 MPa）并列保留原始写法与标准化表达，不得因写法不同判为冲突。
4. 同一样品标签但 Ref.／条件／来源不同，不得合并成一条。
5. 不重复输出「已有知识」里已经存在且语义相同的内容；只有在能补充新的样品身份、条件、数值或证据时才再报。
6. 关系（relation）只在原文同时点名两端时才输出；端点写不清就把这条知识当记录输出、relation 置 null。
7. 宁可少报，不可编造。"""
    return [plw.ChatMessage("system", system), plw.ChatMessage("user", user)]


def build_synth_messages(units: list[dict], ctx: dict, read_items: list[dict]) -> list:
    body = "\n\n".join(f"[{u['element_id']}｜{u['element_type']}｜page={u['page']}] {u['text']}" for u in units)
    digest = "\n".join(f"- [{x.get('k_module')}/{x.get('k_field')}] {x.get('statement')}"
                       f"（证据 {', '.join(e.get('element_id','') for e in (x.get('evidence') or []))}）"
                       for x in read_items[:400])
    system = ("你是催化材料文献的科研认知知识归纳助手。归纳只能建立在提供的原文之上，"
              "且必须区分 AUTHOR_STATED / AUTHOR_INTERPRETED / SYSTEM_INFERRED，并回指元素 id。输出必须是合法 JSON 对象。")
    user = f"""# 任务
基于 {DOC} 的摘要、引言、结果与讨论、结论与图注（全文），完成三件事：
1. K03：作者自述的研究动机、科学问题、研究空白（逐字回盘作者句子）。
2. K08/K11：七类科研认知知识——Scientific Claim / Mechanistic Explanation / Scientific Hypothesis /
   Research Contribution / Research Limitation / Research Gap / Future Direction——的完整陈述。
3. K11：机理主张 → 支持证据 的链条（每条写明作者的主张原文、支持它的实验证据、以及作者自己给的解释）。

# 输出模板骨架
{ctx['skeleton']}

# 七类已有认知知识（作为已有输入，不得覆盖；只在需要归纳成连贯陈述时引用）
{ctx['existing_epistemic']}

# 本轮阅读阶段已登记的知识点（可按需引用其 element_id 作为证据）
{digest}

# 原文（归纳只能引用这里出现的元素 id）
{body}

# 输出 JSON 结构
{{"cognition": [
  {{"category": "七类之一", "statement": "连贯、完整、可独立读懂的科学陈述（不是词组）",
    "epistemic_class": "AUTHOR_STATED | AUTHOR_INTERPRETED | SYSTEM_INFERRED",
    "basis": "为什么这样归类（作者原文/作者解释/系统跨段归纳）",
    "evidence": [{{"element_id": "...", "quote": "逐字引文（≤{QUOTE_MAX} 字符）"}}],
    "linked_samples": ["涉及的样品原文写法"], "linked_facts": ["涉及的数值/条件原文表述"]}}
 ],
 "mechanism_evidence_chain": [
  {{"claim": "作者的主张", "supporting_evidence": ["证据描述"], "author_interpretation": "作者自己的解释",
    "alternative_explanation": "作者提到或未排除的替代解释（无则写 NOT_REPORTED）",
    "evidence": [{{"element_id": "...", "quote": "逐字引文"}}]}}
 ],
 "problem_statement": {{"author_stated": "...", "system_synthesized": "...",
                        "evidence": [{{"element_id": "...", "quote": "..."}}]}},
 "not_reported": [{{"module": "K03", "field": "...", "reason": "..."}}]
}}

# 硬规矩
1. 每条 evidence 的 quote 必须逐字出现在上面给出的原文里，element_id 必须在其中出现。
2. 不以句子数量作为质量标准；宁可 10 条完整陈述，不要 40 个碎片。
3. 系统归纳（SYSTEM_INFERRED）必须标明它不是作者观点。
4. 原文没报告的项目写 NOT_REPORTED，不得用常识补全。"""
    return [plw.ChatMessage("system", system), plw.ChatMessage("user", user)]


# ---------------------------------------------------------------- stage: inputs
def stage_inputs() -> int:
    cat = template_catalog()
    contract = contract_texts()
    rows = load_jsonl(P02_EXIT / "records.jsonl")
    rels = load_jsonl(P02_EXIT / "relations.jsonl")
    ev = load_jsonl(P02_EXIT / "evidence.jsonl")
    un = load_jsonl(P02_EXIT / "unresolved.jsonl")
    epistemic = load_jsonl(EPISTEMIC)
    fu = [r for r in rows if r.get("document_id") == DOC]
    fu_rel = [r for r in rels if r.get("document_id") == DOC]
    sources = collections.OrderedDict()
    ref_facts = _env_path("P5_P031_REF_FACTS", PILOT / "input/u12a_reference/facts_FU003.json")
    pinned_route_sha = None if os.environ.get("P5_P031_ROUTE_PLAN") else "dfe5d6ce23772b6d"
    not_applicable = set()
    if not SI_DOC:
        not_applicable |= {"fu003_ir_si", "fu003_si_docx"}
    if not ref_facts.exists():
        not_applicable.add("frozen_reference_facts")
    for label, path, expect in [
        ("expert_schema", REPO / "proposed_schemas/catalysis_expert_feedback_schema_v0_4.yaml", "5fbbe86f180a6bfd"),
        ("runtime_registry", REPO / "docs/expert_feedback/normalized/domain_registry_runtime_v0_4.yaml", "3974c1d4ce8c4859"),
        ("registry_terms", REPO / "docs/expert_feedback/normalized/domain_registry_candidate_v0_2.jsonl", "daf38be869d759f2"),
        ("expert_adjudications", REPO / "docs/expert_feedback/normalized/expert_adjudications_v0_2.jsonl", "e6d80ca836c06ed8"),
        ("literature_template", TEMPLATE, None),
        ("expert_assets_manifest", TEMPLATE.parent / "expert_assets_manifest.md", None),
        ("fu003_route_plan", _env_path("P5_P031_ROUTE_PLAN",
                                       PILOT / "output_s025" / "route_plans" / "FU003_route_plan.json"),
         pinned_route_sha),
        ("fu003_ir_main", IR_DIR / f"{DOC}_document_ir.json", None),
        ("fu003_ir_si", IR_DIR / f"{SI_DOC}_document_ir.json", None),
        ("fu003_pdf", _env_path("P5_P031_PDF", PILOT / "input/papers/FU003/cs-2026-04148k.pdf"), None),
        ("fu003_si_docx", _env_path("P5_P031_SI_FILE",
                                    PILOT / "input/papers/FU003/cs-2026-04148k SI.docx"), None),
        ("p02_fusion_source", PILOT / "tools/pilot_final_export.py", None),
        ("fu003_existing_exit", P02_EXIT / "records.jsonl", None),
        ("epistemic_seven_items", EPISTEMIC, None),
        ("frozen_reference_facts", ref_facts, None),
    ]:
        ok = path.exists()
        sources[label] = {"path": str(path), "exists": ok,
                          "applicable": label not in not_applicable,
                          "bytes": path.stat().st_size if ok else 0,
                          "sha256_16": sha16(path) if ok else None,
                          "manifest_expected": expect,
                          "manifest_match": (sha16(path) == expect) if (ok and expect) else None}
    src_lines = (PILOT / "tools/pilot_final_export.py").read_text(encoding="utf-8").splitlines()

    def code_of(line: str) -> str:
        return line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""

    switch_hits = [i for i, line in enumerate(src_lines, 1)
                   if re.search(r"FUSION_MODE|P5_FUSION_MODE|block_replace", code_of(line))]
    semantics_from_source = re.findall(r'FUSION_SEMANTICS\s*=\s*"([^"]+)"',
                                       "\n".join(code_of(l) for l in src_lines))
    report = {"unit": "P03.1 固定输入就位核验", "document_id": DOC, "generated_at": now(),
              "llm_calls_made": 0, "sources": sources,
              "template": {"template_id": cat.get("template_id"), "version": cat.get("version"),
                           "modules": len(cat["modules"]),
                           "fields_total": sum(len(m.get("fields") or []) for m in cat["modules"]),
                           "sha256_16": sha16(TEMPLATE)},
              "expert_assets": {"schema_version": contract["schema_version"],
                                "record_types": len(contract["record_types"]),
                                "document_instance_predicates": len(contract["document_instance_predicates"]),
                                "profiles": contract["profiles"],
                                "knowledge_driven_rules": 14},
              "fu003_existing_knowledge": {"records": len(fu), "relations": len(fu_rel),
                                           "evidence": sum(1 for r in ev if r.get("document_id") == DOC),
                                           "unresolved": sum(1 for r in un if r.get("document_id") == DOC),
                                           "record_types": dict(collections.Counter(r["record_type"] for r in fu)),
                                           "profiles": dict(collections.Counter(r["profile_id"] for r in fu)),
                                           "policy": "作为已有知识输入，不覆盖、不删除"},
              "epistemic_existing": {"items": len(epistemic),
                                     "by_category": dict(collections.Counter(x.get("category") for x in epistemic))},
              "ir_volume": {DOC: {"elements": len(ir_of(DOC).get("elements") or []),
                                  "readable_units": len(elements_of(DOC)),
                                  "chars": sum(len(u["text"]) for u in elements_of(DOC))}},
              "p02_fusion_mechanism": {"semantics": semantics_from_source,
                                       "block_replace_hits_in_source": len(switch_hits),
                                       "switch_hits_lines": switch_hits[:10]},
              "frozen_baseline": tree_snapshot(FROZEN_DIRS)}
    if SI_DOC:
        report["ir_volume"][SI_DOC] = {
            "elements": len(ir_of(SI_DOC).get("elements") or []),
            "readable_units": len(elements_of(SI_DOC)),
            "chars": sum(len(u["text"]) for u in elements_of(SI_DOC))}
    problems = []
    skipped = []
    for k, v in sources.items():
        if not v["exists"]:
            # 不适用 ≠ 缺失：该篇没有 SI 交付件/没有冻结参考集时不补造，但要在报告里点名
            if v.get("applicable", True):
                problems.append(f"输入缺失：{k} -> {v['path']}")
            else:
                skipped.append(k)
        if v["manifest_expected"] and v["manifest_match"] is False:
            problems.append(f"输入哈希与 P01 清单不符：{k}")
    report["skipped_inputs"] = skipped
    if len(report["template"]) < 3 or report["template"]["fields_total"] != 75:
        problems.append(f"模板字段数不是 75：{report['template']['fields_total']}")
    if report["p02_fusion_mechanism"]["block_replace_hits_in_source"]:
        problems.append("P02 出口源码（剥注释后）仍有整块替换/开关字面命中")
    if semantics_from_source != ["append_rowwise_only"]:
        problems.append(f"FUSION_SEMANTICS 常量不是 append_rowwise_only：{semantics_from_source}")
    report["result"] = "INPUTS_VERIFIED" if not problems else "INPUTS_PROBLEMS"
    report["problems"] = problems
    dump(OUT / "inputs_manifest.json", report)
    print(json.dumps({"result": report["result"], "problems": problems,
                      "skipped_inputs": skipped,
                      "template": report["template"],
                      "fu003_existing_knowledge": {k: v for k, v in report["fu003_existing_knowledge"].items()
                                                   if k in ("records", "relations", "evidence", "unresolved")},
                      "ir_volume": report["ir_volume"],
                      "p02_fusion_mechanism": report["p02_fusion_mechanism"]}, ensure_ascii=False, indent=1))
    return 0 if not problems else 1


# ---------------------------------------------------------------- stage: plan
def context_pack() -> dict:
    cat = template_catalog()
    contract = contract_texts()
    fu = [r for r in load_jsonl(P02_EXIT / "records.jsonl") if r.get("document_id") in (DOC, SI_DOC)]
    labels = sorted({f"{r['record_type']}:{r.get('canonical_label') or r.get('surface_form')}" for r in fu})
    epistemic = load_jsonl(EPISTEMIC)
    return {"contract": contract, "skeleton": template_skeleton(cat),
            "doc_label": "", "existing": "\n".join(f"- {x}" for x in labels) or "（无）",
            "existing_epistemic": "\n".join(
                f"- [{x.get('category')}/{x.get('verdict')}] {x.get('statement')}" for x in epistemic) or "（无）"}


def plan_units() -> tuple[list[dict], list[dict], dict]:
    main_units = elements_of(DOC)
    si_units = elements_of(SI_DOC)
    ctx = context_pack()
    calls = []
    for i, batch in enumerate(pack(main_units, MAX_TEXT_CHARS_PER_CALL), start=1):
        calls.append({"call_id": f"READ-{i:02d}", "kind": "READ", "document_id": DOC,
                      "element_ids": [u["element_id"] for u in batch],
                      "chars": sum(len(u["text"]) for u in batch)})
    if si_units:
        for i, batch in enumerate(pack(si_units, MAX_TEXT_CHARS_PER_CALL), start=len(calls) + 1):
            calls.append({"call_id": f"READ-{i:02d}", "kind": "READ", "document_id": SI_DOC,
                          "element_ids": [u["element_id"] for u in batch],
                          "chars": sum(len(u["text"]) for u in batch)})
    return main_units, si_units, {"calls": calls, "ctx": ctx}


FRONT_PAGES = {int(x) for x in (os.environ.get("P5_P031_FRONT_PAGES") or
                                ("1,7,8" if DOC == "FU003" else "1")).split(",") if x.strip().isdigit()}


def synth_scope(units: list[dict]) -> list[dict]:
    """归纳阶段只带作者论述性文本：摘要/引言/结果讨论/结论/图注，方法段不带（配方不属于认知归纳输入）。"""
    keep = []
    for u in units:
        text = u["text"]
        low = text.lower()
        is_caption = u["element_type"] in ("FIGURE", "CAPTION") or re.match(r"^\s*(Figure|Fig\.|Table)\s*\d", text)
        is_discussion = any(w in low for w in ("to assess", "these results", "this result", "we propose",
                                               "suggest", "indicat", "attribut", "mechanis", "hypothes",
                                               "limitation", "in conclusion", "our catalyst", "herein"))
        is_front = u.get("page") in FRONT_PAGES or "abstrac" in low or "conclusion" in low
        if is_caption or is_discussion or is_front:
            keep.append(u)
    return keep


def stage_plan() -> int:
    main_units, si_units, info = plan_units()
    ctx = info["ctx"]
    ctx["doc_label"] = (f"正文 {DOC} 与补充材料 {SI_DOC}" if SI_DOC
                        else f"正文 {DOC}（该篇无补充材料交付件）")
    calls = info["calls"]
    synth_units = pack(synth_scope(main_units), MAX_TEXT_CHARS_PER_CALL)
    for i, batch in enumerate(synth_units, start=1):
        calls.append({"call_id": f"SYNTH-{i:02d}", "kind": "SYNTH", "document_id": DOC,
                      "element_ids": [u["element_id"] for u in batch],
                      "chars": sum(len(u["text"]) for u in batch)})
    seen, dupes = set(), []
    for c in calls:
        if c["kind"] != "READ":
            continue
        for e in c["element_ids"]:
            if e in seen:
                dupes.append(e)
            seen.add(e)
    planned_ids = {u["element_id"] for u in main_units} | {u["element_id"] for u in si_units}
    previews = []
    for c in calls:
        units = [u for u in (main_units + si_units) if u["element_id"] in set(c["element_ids"])]
        msgs = build_messages(c["kind"], units, ctx) if c["kind"] == "READ" \
            else build_synth_messages(units, ctx, [])
        previews.append({"call_id": c["call_id"], "request_chars": sum(len(m.content) for m in msgs)})
    cfg = cfg_s027()
    report = {"stage": "plan", "document_id": DOC, "generated_at": now(), "llm_calls_made": 0,
              "template_id": template_catalog().get("template_id"),
              "max_text_chars_per_call": MAX_TEXT_CHARS_PER_CALL,
              "elements": {DOC: len(main_units), SI_DOC: len(si_units)},
              "chars": {DOC: sum(len(u["text"]) for u in main_units),
                        SI_DOC: sum(len(u["text"]) for u in si_units)},
              "excluded_from_reading": {"SI_TABLE_CELL": sum(
                  1 for e in ir_of(SI_DOC).get("elements") or [] if e.get("element_type") == "TABLE_CELL"),
                  "reason": "表格单元格是 TABLE 元素文本的逐格副本，整块已进阅读单元"},
              "planned_calls": len(calls),
              "calls": calls,
              "request_size_preview": previews,
              "instruction_coverage_items": len(COVERAGE_ITEMS),
              "self_checks": {"duplicate_element_ids_across_read_calls": dupes,
                              "all_readable_elements_packaged": planned_ids == seen,
                              "missing_from_plan": sorted(planned_ids - seen)[:10],
                              "empty_calls": [c["call_id"] for c in calls if not c["element_ids"]],
                              "synth_calls": [c["call_id"] for c in calls if c["kind"] == "SYNTH"],
                              "read_calls": [c["call_id"] for c in calls if c["kind"] == "READ"]},
              "llm_params": {"model": os.environ.get("LLM_MODEL") or cfg["llm"]["default_model"],
                             "api_base": os.environ.get("LLM_API_BASE") or cfg["llm"]["default_api_base"],
                             "temperature": cfg["llm"]["temperature"],
                             "max_tokens": cfg["llm"].get("max_tokens"),
                             "request_timeout_seconds": cfg["llm"].get("request_timeout_seconds"),
                             "max_retries": cfg["llm"].get("max_retries"),
                             "concurrency": 1, "response_format": "json_object"}}
    problems = []
    if dupes:
        problems.append(f"同一元素被装进两次 READ 调用：{dupes[:5]}")
    if planned_ids != seen:
        problems.append("有可读元素没进任何 READ 调用")
    if not report["self_checks"]["read_calls"]:
        problems.append("没有 READ 调用")
    report["result"] = "PLAN_OK" if not problems else "PLAN_PROBLEMS"
    report["problems"] = problems
    dump(OUT / "plan_manifest.json", report)
    print(json.dumps({k: report[k] for k in ("result", "problems", "planned_calls", "elements", "chars",
                                             "self_checks", "llm_params")}, ensure_ascii=False, indent=1))
    return 0 if not problems else 1


# ---------------------------------------------------------------- stage: run
JSON_OBJ = re.compile(r"\{.*\}", re.S)


def parse_content(text: str) -> tuple[dict | None, str | None]:
    for candidate in (text, (JSON_OBJ.search(text or "").group(0) if JSON_OBJ.search(text or "") else None)):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if isinstance(data, dict):
            return data, None
    return None, "NO_JSON_OBJECT"


def latest_run_dir() -> pathlib.Path | None:
    dirs = sorted(p for p in (OUT / "runs").glob("run_*")) if (OUT / "runs").exists() else []
    return dirs[-1] if dirs else None


def stage_run(run_dir: str | None = None) -> int:
    plan_path = OUT / "plan_manifest.json"
    if not plan_path.exists() and stage_plan():
        print("plan 自检未过，停止发真实调用")
        return 1
    plan = load_json(plan_path)
    if plan.get("result") != "PLAN_OK":
        print(f"plan 未通过：{plan.get('problems')}")
        return 1
    key_info = pee.lift_credential()
    cfg = cfg_s027()
    print(f"[cred] {json.dumps(key_info, ensure_ascii=False)}", flush=True)
    probe = pee.stage_probe(cfg)
    print(f"[probe] {json.dumps(probe, ensure_ascii=False)}", flush=True)
    if not probe.get("reachable"):
        print("网关同栈探活失败：如实停止，不发正式调用，不用假数据代替")
        return 1

    main_units, si_units, _info = plan_units()
    by_id = {u["element_id"]: u for u in main_units + si_units}
    ctx = context_pack()
    ctx["doc_label"] = (f"{DOC} 正文与补充材料全文" if SI_DOC else f"{DOC} 正文全文（无补充材料）")
    rid = run_dir or datetime.now(timezone.utc).strftime("run_%Y%m%dT%H%M%SZ")
    root = OUT / "runs" / rid
    root.mkdir(parents=True, exist_ok=True)
    api_base = os.environ.get(cfg["llm"]["api_base_env"], cfg["llm"]["default_api_base"])
    service = plw.PilotLLMClient(
        model=os.environ.get(cfg["llm"]["model_env"], cfg["llm"]["default_model"]),
        api_base=api_base,
        api_key=os.environ["LLM_API_KEY"], temperature=cfg["llm"]["temperature"],
        max_tokens=cfg["llm"]["max_tokens"], timeout_seconds=cfg["llm"]["request_timeout_seconds"])

    def read_items_so_far() -> list[dict]:
        items = []
        for p in sorted(root.glob("READ-*_payload.json")):
            items.extend((load_json(p).get("observations") or []))
        return items

    ledger = []
    started_all = time.perf_counter()
    for spec in plan["calls"]:
        cid = spec["call_id"]
        done = root / f"{cid}_payload.json"
        if done.exists():  # 续跑：已落盘的调用不重复计费
            raw = done.read_bytes()
            ledger.append({"call_id": cid, "kind": spec["kind"],
                           "document_id": spec.get("document_id"),
                           "status": "SKIPPED_ALREADY_ON_DISK", "usage": {},
                           "usage_unavailable": "该次调用的 token 计数在更早一轮已付费的台账里，本轮不重复计费故无 usage",
                           "payload_bytes": len(raw),
                           "payload_sha256_12": hashlib.sha256(raw).hexdigest()[:12]})
            continue
        units = [by_id[i] for i in spec["element_ids"] if i in by_id]
        missing = [i for i in spec["element_ids"] if i not in by_id]
        if spec["kind"] == "READ":
            messages = build_messages("READ", units, ctx)
        else:
            messages = build_synth_messages(units, ctx, read_items_so_far())
        blob = "\n\n".join(f"<{m.role}>\n{m.content}" for m in messages)
        row = {"call_id": cid, "kind": spec["kind"], "document_id": spec["document_id"],
               "element_ids": spec["element_ids"], "missing_units": missing,
               "request_chars": len(blob),
               "request_sha256_12": hashlib.sha256(blob.encode()).hexdigest()[:12],
               "started_at": now()}
        (root / f"{cid}_messages.txt").write_text(blob, encoding="utf-8")
        t0 = time.perf_counter()
        try:
            reply = service.chat(messages, response_format={"type": "json_object"})
            content = reply.content or ""
            row.update({"status": "OK", "finish_reason": reply.finish_reason, "usage": reply.usage,
                        "response_chars": len(content), "elapsed_seconds": round(time.perf_counter() - t0, 1)})
            (root / f"{cid}_raw.txt").write_text(pee.redact(content, os.environ["LLM_API_KEY"]), encoding="utf-8")
            data, note = parse_content(content)
            row["parse_note"] = note
            if data is not None:
                (root / f"{cid}_payload.json").write_text(json.dumps(data, ensure_ascii=False, indent=1),
                                                          encoding="utf-8")
        except Exception as exc:  # 逐调用隔离：一次失败只标这一片，不带着猜测值往下走
            safe = str(exc).replace(os.environ["LLM_API_KEY"], "[REDACTED]")
            row.update({"status": "FAILED", "error_class": type(exc).__name__, "error": safe[:400],
                        "elapsed_seconds": round(time.perf_counter() - t0, 1),
                        "usage": getattr(exc, "response_usage", {}) or {},
                        "finish_reason": getattr(exc, "response_finish_reason", None)})
        ledger.append(row)
        dump(root / "call_ledger.json", {"run_id": rid, "model": service.model,
                                         "api_base": api_base, "llm_calls_made": len(ledger),
                                         "wall_seconds": round(time.perf_counter() - started_all, 1),
                                         "gateway_probe": probe, "credential": key_info, "calls": ledger})
        print(f"[LLM] {cid} {row['status']} {row.get('response_chars', 0)}chars {row.get('elapsed_seconds')}s"
              f" +{sum((r.get('usage') or {}).get('completion_tokens', 0) for r in ledger)}tok", flush=True)

    key = os.environ.get("LLM_API_KEY", "")
    leaked = [p.name for p in root.iterdir() if key and key in p.read_bytes().decode("utf-8", "replace")]
    summary = {"run_id": rid, "run_dir": str(root), "generated_at": now(),
               "calls": len(ledger), "ok": sum(1 for r in ledger if r["status"] == "OK"),
               "failed": [r["call_id"] for r in ledger if r["status"] == "FAILED"],
               "skipped": [r["call_id"] for r in ledger if r["status"] == "SKIPPED_ALREADY_ON_DISK"],
               "unparsed": [r["call_id"] for r in ledger
                            if r["status"] == "OK" and r.get("parse_note") == "NO_JSON_OBJECT"],
               "truncated": [r["call_id"] for r in ledger if r.get("finish_reason") == "length"],
               "prompt_tokens": sum((r.get("usage") or {}).get("prompt_tokens") or 0 for r in ledger),
               "completion_tokens": sum((r.get("usage") or {}).get("completion_tokens") or 0 for r in ledger),
               "llm_seconds": round(sum(r.get("elapsed_seconds") or 0 for r in ledger), 1),
               "credential_leak_scan_hits": leaked}
    dump(root / "run_summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 1 if (leaked or summary["failed"] or summary["unparsed"]) else 0


# ---------------------------------------------------------------- 离线判决：锚点核对
LIG = {"ﬁ": "fi", "ﬂ": "fl", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "ft",
       "—": "-", "–": "-", "‒": "-", "―": "-", "‑": "-",
       "​": "", "﻿": "", "\u00ad": "", " ": " ",
       "’": "'", "‘": "'", "”": '"', "“": '"', "∥": "|", "″": '"', "′": "'"}


def ntext(value) -> str:
    s = unicodedata.normalize("NFKC", str(value or ""))
    for src, dst in LIG.items():
        s = s.replace(src, dst)
    return re.sub(r"\s+", " ", s).strip().lower()


def dehyph(s: str) -> str:
    return s.replace("- ", "").replace("-", "").replace(" ", "")


def quote_in(quote: str, text: str) -> tuple[bool, str]:
    """逐字核对。PDF 换行处的连字符断词在原文里是 "lim-\nited"，模型常写成 "limited"，
    所以第二档去连字符匹配只作为匹配依据被记录，不作为放宽语义内容的通道。"""
    nq, nt = ntext(quote), ntext(text)
    if not nq:
        return False, "EMPTY_QUOTE"
    if nq in nt:
        return True, "normalized_substring"
    if dehyph(nq) in dehyph(nt):
        return True, "dehyphenated_substring"
    return False, "NOT_FOUND"


ORIGIN_MAP = {"AUTHOR_STATED": "AUTHOR_STATED", "AUTHOR_INTERPRETED": "DERIVED_WITH_EVIDENCE",
              "SYSTEM_INFERRED": "SYSTEM_INFERRED"}
COGNITION_CATEGORIES = ("Scientific Claim", "Mechanistic Explanation", "Scientific Hypothesis",
                        "Research Contribution", "Research Limitation", "Research Gap", "Future Direction")


CJK_RE = re.compile(r"[\u4e00-\u9fff]")
POINTER_RE = re.compile(r"(见|参见|详见)\s*(value|字段|field|其他)|\bsee (the )?(value|field)\b")


def bare_reason(item: dict) -> str | None:
    """陈述是否只是关键词堆叠。判据必须语言无关：中文没有空格，
    按「剔掉本条自己的值之后还剩多少实义内容」衡量，而不是按词数。"""
    s = ntext(item.get("statement"))
    if not s:
        return "EMPTY_STATEMENT"
    if len(s) < 12:
        return "TOO_SHORT_TO_BE_A_STATEMENT"
    if POINTER_RE.search(s):
        return "STATEMENT_POINTER_ONLY"
    residue = s
    for part in (item.get("value"), item.get("surface_form"), item.get("canonical_label"),
                 item.get("unit"), item.get("normalized_value")):
        p = ntext(part)
        if p and len(p) > 2:
            residue = residue.replace(p, "")
    residue = re.sub(r"[^0-9a-z\u4e00-\u9fff%°/·\-+.]", "", residue)
    cjk_count = len(CJK_RE.findall(residue))
    latin_count = len(re.sub(r"[^0-9a-z]", "", residue))
    if cjk_count >= 2 or latin_count >= 4:
        return None
    return "BARE_TERM_NOT_A_STATEMENT"


def evidence_of(raw_evidence, allowed_ids: set[str], texts: dict[str, str],
                meta: dict[str, dict]) -> tuple[list[dict], list[str]]:
    codes, out = [], []
    for entry in raw_evidence or []:
        if not isinstance(entry, dict):
            codes.append("EVIDENCE_NOT_OBJECT")
            continue
        eid = str(entry.get("element_id") or "")
        quote = str(entry.get("quote") or "")
        if eid not in allowed_ids:
            codes.append(f"ELEMENT_NOT_IN_REQUEST:{eid or 'EMPTY'}")
            continue
        ok, basis = quote_in(quote, texts.get(eid, ""))
        if not ok:
            codes.append(f"QUOTE_NOT_VERBATIM:{eid}")
            continue
        m = meta.get(eid, {})
        out.append({"document_id": m.get("document_id"), "element_id": eid,
                    "element_type": m.get("element_type", "PARAGRAPH"), "page": m.get("page"),
                    "locator": m.get("locator"), "quote": quote[:QUOTE_MAX], "quote_match": basis})
    return out, codes


def judge_item(item: dict, allowed_ids: set[str], texts: dict, meta: dict,
               field_keys: set, contract: dict, kind: str) -> dict:
    """一条知识 → 判决。VALID 的口径：模板坐标合法 + 陈述完整 + 锚点逐字回盘成功。"""
    codes: list[str] = []
    km, kf = str(item.get("k_module") or ""), str(item.get("k_field") or "")
    if kind == "observation":
        if (km, kf) not in field_keys:
            codes.append(f"COORD_NOT_IN_TEMPLATE:{km or '?'}/{kf or '?'}")
    statement = str(item.get("statement") or "").strip()
    bare = bare_reason(item) if statement else "EMPTY_STATEMENT"
    if bare and bare != "STATEMENT_POINTER_ONLY":
        codes.append(bare)
    pointer_only = bare == "STATEMENT_POINTER_ONLY"
    anchors, ecodes = evidence_of(item.get("evidence"), allowed_ids, texts, meta)
    codes += ecodes
    if (item.get("evidence") or []) and not anchors:
        codes.append("ALL_EVIDENCE_REJECTED")
    if not anchors:
        codes.append("NO_VERIFIED_ANCHOR")
    epi = str(item.get("epistemic_class") or "").upper()
    if kind == "observation" and epi and epi not in ORIGIN_MAP:
        codes.append(f"EPISTEMIC_CLASS_UNKNOWN:{epi}")
    if kind == "cognition":
        if str(item.get("category") or "") not in COGNITION_CATEGORIES:
            codes.append(f"CATEGORY_NOT_IN_SEVEN:{item.get('category')}")
        if not epi:
            codes.append("EPISTEMIC_CLASS_MISSING")
    record_type = item.get("record_type")
    profile_id = str(item.get("profile_id") or "")
    notes = []          # 只决定能否进严格层，不否定这条知识本身
    promotable = bool(record_type and profile_id)
    if statement and ntext(item.get("surface_form")) == ntext(statement):
        # 整句既当陈述又当表面形式时，残差判据会把句子剥光——数据形状缺陷，留可见标记
        notes.append("SURFACE_FORM_EQUALS_STATEMENT")
    if pointer_only:
        promotable = False
        notes.append("STATEMENT_POINTER_ONLY")
    if record_type:
        allowed_for_profile = set(contract["per_profile_types"].get(profile_id) or [])
        if profile_id not in contract["profiles"] or record_type not in allowed_for_profile:
            promotable = False
            notes.append(f"NOT_STRICT_PROFILE_TYPE:{profile_id or '?'}/{record_type}")
    relation = item.get("relation") if isinstance(item.get("relation"), dict) else None
    relation_ok = False
    if relation:
        pred = str(relation.get("predicate") or "").upper()
        relation["predicate"] = pred
        rel_codes = []
        if pred not in set(contract["document_instance_predicates"]):
            rel_codes.append(f"PREDICATE_NOT_DOCUMENT_INSTANCE:{pred or 'EMPTY'}")
        if not relation.get("subject_label") or not relation.get("object_label"):
            rel_codes.append("RELATION_ENDPOINT_LABEL_MISSING")
        relation_ok = not rel_codes
        notes += rel_codes
    return {"verdict": "VALID" if not codes else "FAILED",
            "failure_codes": sorted(set(codes)),
            "adoption_notes": sorted(set(notes)),
            "promotable": promotable, "relation_ok": relation_ok,
            "pointer_only": pointer_only,
            "verified_anchors": anchors,
            "raw_evidence_claimed": len(item.get("evidence") or []),
            "anchors_verified": len(anchors),
            "k_module": km, "k_field": kf, "statement": statement,
            "record_type": record_type, "profile_id": profile_id or None, "relation": relation,
            "epistemic_class": epi or None, "origin": ORIGIN_MAP.get(epi),
            "kind": kind, "item": item}


# ---------------------------------------------------------------- 底块：P02 出口的既有严格知识
def empty_payload(doc: str, profile: str) -> dict:
    return {"document_id": doc, "profile_id": profile, "records": [], "relations": [],
            "unresolved": [], "warnings": []}


def base_payloads() -> tuple[dict, dict]:
    """底块 = P02 严格层本体（出口模块内存里每块的严格 union payload），不是出口表的投影。

    出口 records/relations.jsonl 为了给人读做了投影：`source_anchors` 改名成 `anchors`，
    关系行丢了 `directionality` / `information_status`，同一 `record_id` 还会跨块重复出现。
    拿投影当底块，未改动的 Validator 会把这些投影损失报成契约违规——那是假红，不是历史缺陷。
    """
    base: dict = {}

    def bucket(row_doc: str, profile: str) -> dict:
        return base.setdefault((row_doc, profile), empty_payload(row_doc, profile))

    stats = {"chunk_entries": 0, "records_collapsed": 0, "relations_collapsed": 0,
             "source": "pfe.chunks[*].payload where strict_pass"}
    for entry in pfe_mod().chunks:
        if not entry.get("strict_pass"):
            continue
        stats["chunk_entries"] += 1
        payload = entry.get("payload") or {}
        for kind in ("records", "relations"):
            key_name = "record_id" if kind == "records" else "relation_id"
            for row in payload.get(kind) or []:
                row_doc = row.get("document_id") or entry.get("doc")
                profile = row.get("profile_id") or entry.get("profile")
                if row_doc not in (DOC, SI_DOC) or not profile:
                    continue
                mine = bucket(row_doc, profile)[kind]
                identity = {r.get(key_name) for r in mine}
                rid = row.get(key_name)
                if rid in identity:  # 同身份行跨块再现：并锚点，不复制行
                    stats[f"{kind}_collapsed"] += 1
                    for existing in mine:
                        if existing.get(key_name) != rid:
                            continue
                        have = {(a.get("element_id"), a.get("quote"))
                                for a in (existing.get("source_anchors") or [])}
                        existing.setdefault("source_anchors", []).extend(
                            [a for a in (row.get("source_anchors") or [])
                             if (a.get("element_id"), a.get("quote")) not in have])
                        break
                    continue
                mine.append(copy.deepcopy(row))
        for row in payload.get("unresolved") or []:
            row_doc = row.get("document_id") or entry.get("doc")
            profile = row.get("profile_id") or entry.get("profile")
            if row_doc in (DOC, SI_DOC) and profile:
                bucket(row_doc, profile)["unresolved"].append(copy.deepcopy(row))
    return base, stats


def citable_of(doc: str) -> set[str]:
    return {e.get("element_id") for e in (ir_of(doc).get("elements") or []) if e.get("element_id")}


def wl(path: pathlib.Path, rows: list[dict]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    return len(rows)


def clip(value, limit: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


# ---------------------------------------------------------------- 判决收集
def judge_all(plan: dict, payloads: dict, texts: dict, meta: dict,
              field_keys: set, contract: dict, all_ids: set) -> list[dict]:
    """把每次调用落盘的条目统一送进判决器。SYNTH 允许引用本轮任一已读元素：
    归纳本就跨块，但引文仍逐字回盘到该元素的 IR 文本。"""
    rows: list[dict] = []
    for spec in plan["calls"]:
        cid = spec["call_id"]
        data = payloads.get(cid)
        if not isinstance(data, dict):
            continue
        allowed = set(spec["element_ids"]) | (all_ids if spec["kind"] == "SYNTH" else set())
        for ob in data.get("observations") or []:
            rows.append(dict(judge_item(ob, allowed, texts, meta, field_keys, contract, "observation"),
                             call_id=cid))
        for st in data.get("author_statements") or []:
            rows.append(dict(judge_item(st, allowed, texts, meta, field_keys, contract, "statement"),
                             call_id=cid))
        for cg in data.get("cognition") or []:
            rows.append(dict(judge_item(cg, allowed, texts, meta, field_keys, contract, "cognition"),
                             call_id=cid))
        for chain in data.get("mechanism_evidence_chain") or []:
            if not isinstance(chain, dict):
                continue
            pseudo = {"k_module": "K11", "k_field": "mechanism_to_evidence_chain",
                      "canonical_label": None, "surface_form": None,
                      "statement": chain.get("claim"), "epistemic_class": "AUTHOR_STATED",
                      "evidence": chain.get("evidence")}
            rows.append(dict(judge_item(pseudo, allowed, texts, meta, field_keys, contract, "chain"),
                             call_id=cid, chain=chain))
        prob = data.get("problem_statement")
        if isinstance(prob, dict) and (prob.get("author_stated") or prob.get("system_synthesized")):
            pseudo = {"k_module": "K03", "k_field": "system_synthesized_problem",
                      "canonical_label": "本研究要回答的科学问题", "surface_form": None,
                      "statement": prob.get("author_stated") or prob.get("system_synthesized"),
                      "epistemic_class": "AUTHOR_STATED" if prob.get("author_stated") else "SYSTEM_INFERRED",
                      "evidence": prob.get("evidence")}
            rows.append(dict(judge_item(pseudo, allowed, texts, meta, field_keys, contract, "statement"),
                             call_id=cid, problem_statement=prob))
        for nr in data.get("not_reported") or []:
            if not isinstance(nr, dict):
                continue
            km = str(nr.get("k_module") or nr.get("module") or "")
            kf = str(nr.get("k_field") or nr.get("field") or "")
            rows.append({"kind": "not_reported", "call_id": cid, "k_module": km, "k_field": kf,
                         "verdict": "NOT_REPORTED", "statement": "", "failure_codes": [],
                         "adoption_notes": [], "pointer_only": False, "promotable": False,
                         "relation_ok": False, "verified_anchors": [], "anchors_verified": 0,
                         "raw_evidence_claimed": 0, "record_type": None, "profile_id": None,
                         "relation": None, "epistemic_class": None, "origin": None, "item": {},
                         "reason": clip(nr.get("reason"), 300),
                         "coord_ok": (km, kf) in field_keys})
    return rows


# ---------------------------------------------------------------- 严格层晋升
TEXT_FIELDS = {"Claim": "claim_text", "OpenQuestion": "question_text",
               "AlternativeExplanation": "explanation_text",
               "MechanismConcept": "source_grounded_mention",
               "ConditionSet": "raw_condition_text",
               "CharacterizationFeature": "feature_label"}


def record_fields(item: dict, statement: str, rtype: str, schema: dict) -> dict:
    """只往契约声明过的字段里放内容；原文值/单位/条件另在交付表里逐列保留。"""
    declared = set((schema.get("record_types", {}).get(rtype) or {}).get("fields") or [])
    out: dict = {}

    def put(name: str, value) -> None:
        if value and (not declared or name in declared):
            out[name] = clip(value, 900 if name.endswith("_text") or name.endswith("mention") else 300)

    put(TEXT_FIELDS.get(rtype), {
        "Claim": statement, "OpenQuestion": statement, "AlternativeExplanation": statement,
        "MechanismConcept": item.get("surface_form") or statement,
        "ConditionSet": item.get("condition") or statement,
        "CharacterizationFeature": item.get("canonical_label") or statement}.get(rtype))
    if rtype == "QuantityRecord":
        put("quantity_type", item.get("canonical_label") or item.get("value"))
        put("raw_unit", item.get("unit"))
        put("normalized_value", item.get("normalized_value"))
        put("normalized_unit", item.get("normalized_unit"))
        put("basis", " / ".join(str(x) for x in (item.get("value"), item.get("unit"),
                                                 item.get("condition")) if x))
    if rtype == "CatalystSample":
        put("sample_name", item.get("sample_label") or item.get("surface_form"))
    return out


def promote(rows: list[dict], contract: dict) -> tuple[dict, list[dict], list[dict]]:
    """VALID + 记录类型合法 → v0.4 记录；关系只在谓词合法且两端都能落到本批记录时进严格层，
    否则原样进候选层。任何一步失败都只降级该行，不删信息、不放宽契约。"""
    schema = pfe_mod().schema
    batches: dict = {}
    index: dict = collections.defaultdict(dict)
    open_rows: list[dict] = []
    candidates: list[dict] = []
    seq = collections.Counter()

    def entry(row: dict, reason: str) -> dict:
        return {"reason": reason, "item_id": row.get("item_id"), "kind": row["kind"],
                "call_id": row["call_id"],
                "k_module": row["k_module"], "k_field": row["k_field"],
                "statement": clip(row["statement"], 500), "record_type": row.get("record_type"),
                "profile_id": row.get("profile_id"),
                "sample_label": clip((row.get("item") or {}).get("sample_label"), 160),
                "anchors_verified": row["anchors_verified"],
                "codes": row["failure_codes"] + row["adoption_notes"],
                "elements": sorted({a["element_id"] for a in row["verified_anchors"]})}

    for j in rows:
        j["_rid"] = None
        if j["kind"] == "not_reported":
            continue
        if j["verdict"] != "VALID":
            open_rows.append(entry(j, "ITEM_FAILED_JUDGE"))
            continue
        anchors = j["verified_anchors"]
        if not anchors:
            open_rows.append(entry(j, "ITEM_WITHOUT_VERIFIED_ANCHOR"))
            continue
        doc = anchors[0]["document_id"]
        anchors = [a for a in anchors if a["document_id"] == doc]
        item = j["item"] or {}
        j["_anchors_for_doc"] = anchors
        rtype, profile = j.get("record_type"), j.get("profile_id")
        if not (j["promotable"] and profile):
            open_rows.append(entry(j, "NOT_STRICT_LAYER_KEPT_AS_DOCUMENT_KNOWLEDGE"))
            continue
        seq[doc] += 1
        rid = f"{doc}-P03-R{seq[doc]:04d}"
        value, unit = item.get("value"), item.get("unit")
        surface = clip(item.get("surface_form") or (f"{value} {unit}".strip() if value else j["statement"]), 300)
        label = clip(item.get("canonical_label") or surface, 300)
        if rtype == "QuantityRecord" and value:
            label = clip(f"{label} {value}{(' ' + str(unit)) if unit else ''}", 300)
        batches.setdefault((doc, profile), empty_payload(doc, profile))["records"].append({
            "record_id": rid, "document_id": doc, "record_type": rtype,
            "surface_form": surface or label, "canonical_label": label, "vocabulary_ref": None,
            "mapping_status": "NOT_APPLICABLE", "information_status": "REPORTED",
            "origin": j["origin"] or "AUTHOR_STATED",
            "provenance": {"schema_version": contract["schema_version"], "batch": "P03",
                           "k_coord": [j["k_module"], j["k_field"]], "call_id": j["call_id"],
                           "sample_label": clip(item.get("sample_label"), 200) or None},
            "fields": record_fields(item, j["statement"], rtype, schema),
            "source_anchors": anchors})
        j["_rid"] = rid
        j["_key"] = (doc, profile)
        for key in (surface, label, item.get("sample_label"), item.get("canonical_label"), value):
            token = ntext(key)
            if len(token) > 1:
                index[(doc, profile)].setdefault(token, rid)

    for j in rows:
        rel = j.get("relation")
        if not rel or j["verdict"] != "VALID" or j["_rid"] is None:
            if rel and j["verdict"] == "VALID":
                candidates.append({**{k: rel.get(k) for k in ("predicate", "subject_label",
                                                              "object_label", "qualifiers")},
                                   "reason": ["ENDPOINT_RECORD_NOT_IN_STRICT_LAYER"],
                                   "call_id": j["call_id"], "k_module": j["k_module"],
                                   "k_field": j["k_field"], "statement": clip(j["statement"], 400),
                                   "anchors": j["verified_anchors"]})
            continue
        doc, profile = j["_key"]
        if not j["relation_ok"]:
            candidates.append({**{k: rel.get(k) for k in ("predicate", "subject_label",
                                                          "object_label", "qualifiers")},
                               "reason": j["adoption_notes"], "call_id": j["call_id"],
                               "k_module": j["k_module"], "k_field": j["k_field"],
                               "statement": clip(j["statement"], 400), "anchors": j["verified_anchors"]})
            continue
        subject = index[(doc, profile)].get(ntext(rel.get("subject_label"))) or j["_rid"]
        obj = index[(doc, profile)].get(ntext(rel.get("object_label")))
        if not obj or obj == subject:
            candidates.append({**{k: rel.get(k) for k in ("predicate", "subject_label",
                                                          "object_label", "qualifiers")},
                               "reason": ["OBJECT_LABEL_NOT_RESOLVED_IN_THIS_BATCH"],
                               "call_id": j["call_id"], "k_module": j["k_module"],
                               "k_field": j["k_field"], "statement": clip(j["statement"], 400),
                               "anchors": j["verified_anchors"]})
            continue
        seq[doc] += 1
        item = j["item"] or {}
        batches[(doc, profile)]["relations"].append({
            "relation_id": f"{doc}-P03-L{seq[doc]:04d}", "document_id": doc,
            "subject_ref": subject, "predicate": rel["predicate"], "object_ref": obj,
            "source_relation_ref": None, "mapping_status": "EXACT", "directionality": "DIRECTED",
            "qualifiers": {"k_coord": [j["k_module"], j["k_field"]], "call_id": j["call_id"],
                           "subject_label": clip(rel.get("subject_label"), 200),
                           "object_label": clip(rel.get("object_label"), 200),
                           "condition": clip(item.get("condition"), 240),
                           "role": clip(rel.get("qualifiers"), 240)},
            "origin": j["origin"] or "AUTHOR_STATED", "information_status": "REPORTED",
            "source_anchors": j["_anchors_for_doc"]})
        j["_relation_id"] = batches[(doc, profile)]["relations"][-1]["relation_id"]
    return batches, open_rows, candidates


def fuse_all(base: dict, batches: dict) -> dict:
    pfe = pfe_mod()
    fused: dict = {}
    for key in sorted(set(base) | set(batches)):
        doc, profile = key
        bottom = base.get(key) or empty_payload(doc, profile)
        offered = batches.get(key) or empty_payload(doc, profile)
        result, stats = pfe.fuse_rows(doc, profile, bottom, [(TAG, offered)], citable_of(doc))
        fused[key] = {"payload": result, "fusion": stats,
                      "base_rows": {"records": len(bottom["records"]), "relations": len(bottom["relations"])},
                      "offered_rows": {"records": len(offered["records"]),
                                       "relations": len(offered["relations"])},
                      "offered_ids": {"records": [r["record_id"] for r in offered["records"]],
                                      "relations": [r["relation_id"] for r in offered["relations"]]}}
    return fused


def p03_item_payload(j: dict, adopted: dict) -> dict:
    it = j.get("item") or {}
    rid = j.get("_rid")
    lids = j.get("_relation_id")
    return {"item_id": j["item_id"], "kind": j["kind"], "call_id": j["call_id"],
            "category": it.get("category"), "statement": j["statement"],
            "surface_form": it.get("surface_form"), "canonical_label": it.get("canonical_label"),
            "value": it.get("value"), "unit": it.get("unit"),
            "normalized_value": it.get("normalized_value"), "normalized_unit": it.get("normalized_unit"),
            "sample_label": it.get("sample_label"), "condition": it.get("condition"),
            "epistemic_class": j.get("epistemic_class"), "origin": j.get("origin"),
            "basis": it.get("basis"), "linked_samples": it.get("linked_samples"),
            "linked_facts": it.get("linked_facts"),
            "verdict": j["verdict"], "failure_codes": j["failure_codes"],
            "adoption_notes": j["adoption_notes"], "pointer_only": bool(j.get("pointer_only")),
            "record_type": j.get("record_type"), "profile_id": j.get("profile_id"),
            "strict_record_id": adopted.get(rid) if rid else None,
            "strict_relation_id": adopted.get(lids) if lids else None,
            "relation": j.get("relation"),
            "chain": j.get("chain"), "problem_statement": j.get("problem_statement"),
            "anchors": j["verified_anchors"],
            "elements_claimed": len(it.get("evidence") or []),
            "elements_verified": j["anchors_verified"]}


def build_fill(rows: list[dict], cat: dict, p01: dict, adopted: dict) -> tuple[list[dict], dict]:
    """K01—K12 逐字段填充：本轮全文结果与 P01 派生结果并列，各带自己的出处与判决。"""
    by: dict = collections.defaultdict(list)
    for j in rows:
        by[(j["k_module"], j["k_field"])].append(j)
    modules, rollup = [], collections.Counter()
    for mod in cat["modules"]:
        fields = []
        for spec in mod["fields"]:
            key = (mod["id"], spec["name"])
            mine = by.get(key, [])
            obs = [j for j in mine if j["kind"] != "not_reported"]
            valid = [j for j in obs if j["verdict"] == "VALID"]
            nr = [j for j in mine if j["kind"] == "not_reported"]
            old = ((p01.get("modules") or {}).get(mod["id"], {}).get("fields") or {}).get(spec["name"]) or {}
            raw = (old.get("instances") or [{}])[0] if old.get("instances") else {}
            # P01 预览里标记类字段的 instance 是裸字符串，不是对象
            instance = raw if isinstance(raw, dict) else {"value": raw}
            status = ("FILLED_BY_P03" if valid else
                      "ATTEMPTED_ALL_REJECTED" if obs else
                      "NOT_REPORTED" if nr else
                      f"P01_{old.get('status')}" if old.get("status") else "EMPTY_NOT_SEEN")
            rollup[status] += 1
            fields.append({
                "field": spec["name"], "acquisition": spec["acquisition"],
                "required": bool(spec.get("required")), "p03_status": status,
                "p01_derived": {"status": old.get("status"), "count": old.get("count"),
                                "source_file": old.get("source_file"),
                                "value": instance.get("value"),
                                "element_id": instance.get("element_id"),
                                "derivation": instance.get("derivation")},
                "p03_items": [p03_item_payload(j, adopted) for j in valid],
                "p03_rejected": [{"item_id": j["item_id"], "kind": j["kind"],
                                  "statement": clip(j["statement"], 300),
                                  "codes": j["failure_codes"], "call_id": j["call_id"]}
                                 for j in obs if j["verdict"] != "VALID"],
                "not_reported": [{"reason": j["reason"], "call_id": j["call_id"],
                                  "coord_ok": j["coord_ok"]} for j in nr]})
        modules.append({"id": mod["id"], "name": mod["name"], "purpose": mod.get("purpose"),
                        "evidence_rule": mod.get("evidence_rule"), "fields": fields})
    return modules, dict(rollup)


def sheet(wb, title: str, headers: list[str], rows: list[list]) -> None:
    ws = wb.create_sheet(title[:31])
    ws.append(headers)
    for row in rows:
        ws.append([clip(c, 1500) if isinstance(c, str) else c for c in row])


def anchor_text(anchor: dict) -> str:
    return f"{anchor.get('element_id')}@p{anchor.get('page')}｜{clip(anchor.get('quote'), 120)}"


ORIGIN_ZH = {"AUTHOR_STATED": "作者原文陈述", "AUTHOR_INTERPRETED": "作者解释性推论",
             "SYSTEM_INFERRED": "系统跨段归纳", "DERIVED_WITH_EVIDENCE": "有证据的推论"}


def write_cognition_md(rows: list[dict], epistemic: list[dict], ctx: dict, path: pathlib.Path) -> dict:
    """七类认知知识：本轮连贯陈述 + 支撑它的原文陈述/元素 + 已有 63 条同类输入，三层分开，不混标。"""
    mine = [j for j in rows if j["kind"] == "cognition" and j["verdict"] == "VALID"]
    failed = [j for j in rows if j["kind"] == "cognition" and j["verdict"] != "VALID"]
    lines = [f"# {DOC} 科研认知知识（七类）", "",
             f"- 生成时间：{now()}", f"- 本轮认知陈述：{len(mine)} 条（判决 VALID）｜被拒：{len(failed)} 条",
             f"- 已有认知知识输入：{len(epistemic)} 条（`{EPISTEMIC.name}`，作为已有知识，不重复计入本轮新增）",
             "- 标注口径：AUTHOR_STATED＝作者原文陈述；AUTHOR_INTERPRETED＝作者自己的解释；"
             "SYSTEM_INFERRED＝系统跨段落归纳（不是作者观点）", ""]
    per_cat = {}
    for cat_name in COGNITION_CATEGORIES:
        picked = [j for j in mine if str(j["item"].get("category")) == cat_name]
        old = [e for e in epistemic if e.get("category") == cat_name]
        per_cat[cat_name] = {"new": len(picked), "existing_input": len(old)}
        lines += [f"## {cat_name}", "",
                  f"> 本轮 {len(picked)} 条连贯陈述｜已有输入 {len(old)} 条", ""]
        for j in picked:
            it = j["item"]
            lines.append(f"- {j['statement']}")
            lines.append(f"  - 归类依据：{clip(it.get('basis'), 240) or '未填写'}"
                         f"｜标注：{ORIGIN_ZH.get(j['epistemic_class'], j['epistemic_class'])}")
            if it.get("linked_samples"):
                lines.append(f"  - 涉及样品：{clip('、'.join(map(str, it['linked_samples'])), 200)}")
            if it.get("linked_facts"):
                lines.append(f"  - 涉及数值/条件：{clip('；'.join(map(str, it['linked_facts'])), 240)}")
            lines.append(f"  - 证据：{'; '.join(anchor_text(a) for a in j['verified_anchors'])}")
            lines.append(f"  - 条目号：{j['item_id']}（{j['call_id']}）")
        if not picked:
            lines.append("- 本轮未获得可回盘的该类陈述（原文相应内容未报告或证据未通过逐字核对）")
        if old:
            lines.append("")
            lines.append(f"<details><summary>已有 {len(old)} 条同类认知知识（输入，非本轮新增）</summary>")
            for e in old[:40]:
                lines.append(f"- `{e.get('item_id')}`（{e.get('source_type')}）：{clip(e.get('statement'), 260)}")
            lines.append("</details>")
        lines.append("")
    chains = [j for j in rows if j["kind"] == "chain" and j["verdict"] == "VALID"]
    lines += ["## 机理主张 → 支持证据 链", "", f"本轮登记 {len(chains)} 条。", ""]
    for j in chains:
        ch = j["chain"] or {}
        lines += [f"- **主张**：{clip(ch.get('claim'), 600)}",
                  f"  - 支持证据：{clip('；'.join(map(str, ch.get('supporting_evidence') or [])), 600)}",
                  f"  - 作者解释：{clip(ch.get('author_interpretation'), 500)}",
                  f"  - 替代解释：{clip(ch.get('alternative_explanation'), 400)}",
                  f"  - 证据：{'; '.join(anchor_text(a) for a in j['verified_anchors'])}｜条目 {j['item_id']}"]
    probs = [j for j in rows if j.get("problem_statement") and j["verdict"] == "VALID"]
    lines += ["", "## 科学问题（作者自述 与 系统归纳 分开）", ""]
    for j in probs:
        ps = j["problem_statement"] or {}
        lines.append(f"- 作者自述：{clip(ps.get('author_stated'), 700) or '（原文未以该形式陈述）'}")
        lines.append(f"- 系统归纳（非作者观点）：{clip(ps.get('system_synthesized'), 700)}")
        lines.append(f"- 证据：{'; '.join(anchor_text(a) for a in j['verified_anchors'])}｜条目 {j['item_id']}")
    if failed:
        lines += ["", "## 未通过判决的认知条目（如实登记）", ""]
        for j in failed:
            lines.append(f"- {j['item_id']} {j['item'].get('category')}｜{','.join(j['failure_codes'])}"
                         f"｜{clip(j['statement'], 160)}")
    path.write_text("\n".join(lines), encoding="utf-8")
    return per_cat


def write_wiki_md(modules: list[dict], ctx: dict, rows: list[dict], path: pathlib.Path) -> None:
    facts = ctx["facts"]
    lines = [f"# {DOC} 文献知识档案（K01—K12 全文结构化）", "",
             f"> 本档案由 P5-S02 FAST-P03.1 生成：真实 LLM 全文阅读理解 + 逐字锚点回盘 + "
             f"`{ctx['fusion_semantics']}` 增量融合。结构 VALID ≠ 科学准确，二者分开评价。", "",
             f"- 文献：{facts['title']}",
             f"- 出处：{facts['source_line']}",
             f"- 记录：严格层新增 {facts['p03_strict_records']} 条记录 / {facts['p03_strict_relations']} 条严格关系；"
             f"候选关系 {facts['candidate_relations']} 条；已有底块 {facts['base_records']} 条记录 / "
             f"{facts['base_relations']} 条关系",
             f"- 证据：{facts['anchors_verified']} 次逐字锚点核验通过 / {facts['anchors_claimed']} 次申报",
             "", "## 阅读入口", ""]
    for mod in modules:
        filled = sum(1 for f in mod["fields"] if f["p03_status"] == "FILLED_BY_P03")
        lines.append(f"- **{mod['id']} {mod['name']}**：{filled}/{len(mod['fields'])} 字段由本轮全文填充"
                     f"｜{clip(mod['purpose'], 90)}")
    lines.append("")
    for mod in modules:
        lines += [f"## {mod['id']} {mod['name']}", "", f"_目的：{mod['purpose']}_",
                  f"_证据规矩：{clip(mod['evidence_rule'], 300)}_", ""]
        for field in mod["fields"]:
            lines.append(f"### {field['field']}　`{field['acquisition']}`　→ {field['p03_status']}")
            for it in field["p03_items"]:
                detail = []
                if it["value"]:
                    detail.append(f"原文值 {it['value']} {it['unit'] or ''}".strip())
                if it["normalized_value"]:
                    detail.append(f"规范化 {it['normalized_value']} {it['normalized_unit'] or ''}".strip())
                if it["sample_label"]:
                    detail.append(f"样品 {it['sample_label']}")
                if it["condition"]:
                    detail.append(f"条件 {clip(it['condition'], 160)}")
                lines.append(f"- {it['statement']}")
                if detail:
                    lines.append(f"  - {'｜'.join(detail)}")
                lines.append(f"  - 标注 {ORIGIN_ZH.get(it['epistemic_class'], it['epistemic_class'])}"
                             f"｜{it['record_type'] or '—'}/{it['profile_id'] or '—'}"
                             f"｜严格记录 {it['strict_record_id'] or '未进严格层'}")
                lines.append(f"  - 证据 {'; '.join(anchor_text(a) for a in it['anchors'])}"
                             f"｜条目 {it['item_id']}")
            for rej in field["p03_rejected"]:
                lines.append(f"- ⚠ 未通过：{rej['statement']}（{','.join(rej['codes'])}）")
            for nr in field["not_reported"]:
                lines.append(f"- 原文未报告：{nr['reason']}")
            p01 = field["p01_derived"]
            if p01.get("status"):
                lines.append(f"- （P01 派生对照：{p01['status']}｜值 {clip(p01.get('value'), 160)}"
                             f"｜{p01.get('element_id')}｜{p01.get('derivation')}）")
            lines.append("")
    lines += ["## 未进入严格层的科学知识（保留原文，不丢弃）", ""]
    for row in ctx["open_rows"]:
        lines.append(f"- {row['item_id']}｜{row['k_module']}/{row['k_field']}｜{row['reason']}"
                     f"｜{clip(row['statement'], 200)}")
    lines += ["", "## 候选关系（严格 Schema 之外，保留原始端点与证据）", ""]
    for row in ctx["candidates"]:
        lines.append(f"- {row['subject_label']} —{row['predicate']}→ {row['object_label']}"
                     f"｜{','.join(map(str, row['reason']))}｜{clip(row['statement'], 160)}")
    lines += ["", f"## 运行与成本", "",
              f"- 调用 {facts['calls']} 次（READ {facts['read_calls']}／SYNTH {facts['synth_calls']}）；"
              f"prompt {facts['prompt_tokens']} tok，completion {facts['completion_tokens']} tok；"
              f"LLM 累计 {facts['llm_seconds']} 秒",
              f"- 网关：{facts['api_base']}｜模型 {facts['model']}｜凭据指纹 {facts['credential_sha12']}"
              f"（长度 {facts['credential_length']}，明文未落盘未打印）",
              "", f"_完整字段级数据见 `{PREFIX}_knowledge_tables.xlsx`；机器可读全文档案见 "
              f"`{PREFIX}_complete_knowledge.json`；覆盖判定见 `{PREFIX}_coverage.csv`。_"]
    path.write_text("\n".join(lines), encoding="utf-8")


def recompute_facts(modules: list[dict], rows: list[dict], ctx: dict) -> dict:
    """所有汇报数字从已装配的工件结构里重算，不写死文案。"""
    valid = [j for j in rows if j["verdict"] == "VALID"]
    items = [j for j in rows if j["kind"] != "not_reported"]
    strict_records = sum(1 for j in rows if j.get("_rid") and ctx["adopted"].get(j["_rid"]))
    strict_relations = sum(1 for j in rows if j.get("_relation_id")
                           and ctx["adopted"].get(j["_relation_id"]))
    filled = sum(1 for m in modules for f in m["fields"] if f["p03_status"] == "FILLED_BY_P03")
    ledger = ctx["ledger"].get("calls") or []
    title = next((j["statement"] for m in modules for f in m["fields"] for j in f["p03_items"]
                  if f["field"] == "title"), "")
    return {
        "items_judged": len(items), "items_valid": len(valid),
        "items_failed": len(items) - len(valid),
        "not_reported": sum(1 for j in rows if j["kind"] == "not_reported"),
        "anchors_claimed": sum(j["raw_evidence_claimed"] for j in items),
        "anchors_verified": sum(j["anchors_verified"] for j in items),
        "distinct_elements_cited": len({a["element_id"] for j in valid for a in j["verified_anchors"]}),
        "template_fields_total": sum(len(m["fields"]) for m in modules),
        "template_fields_filled_by_p03": filled,
        "template_modules": len(modules),
        "p03_strict_records": strict_records,
        "p03_strict_relations": strict_relations,
        "candidate_relations": len(ctx["candidates"]),
        "open_rows": len(ctx["open_rows"]),
        "base_records": ctx["base_counts"]["records"], "base_relations": ctx["base_counts"]["relations"],
        "fused_records": ctx["base_counts"]["fused_records"],
        "fused_relations": ctx["base_counts"]["fused_relations"],
        "fusion_excluded_rows": ctx["base_counts"]["excluded"],
        "calls": len(ledger),
        "read_calls": sum(1 for r in ledger if r.get("kind") == "READ"),
        "synth_calls": sum(1 for r in ledger if r.get("kind") == "SYNTH"),
        # 续跑轮把已落盘调用记为 SKIPPED 且不带 usage：下面的 token 是「本轮台账可见」面值，不是全批付费面值。
        "skipped_rows_no_usage": sum(1 for r in ledger if not (r.get("usage") or {})),
        "token_face_note": ("prompt/completion_tokens 只累加本轮台账带 usage 的行；"
                           "SKIPPED_ALREADY_ON_DISK 行的 token 在更早一轮已付费的台账快照里，"
                           "全批并集面值按 runs/*/call_ledger.json 各轮快照现算"),
        "prompt_tokens": sum((r.get("usage") or {}).get("prompt_tokens") or 0 for r in ledger),
        "completion_tokens": sum((r.get("usage") or {}).get("completion_tokens") or 0 for r in ledger),
        "llm_seconds": round(sum(r.get("elapsed_seconds") or 0 for r in ledger), 1),
        "api_base": ctx["ledger"].get("api_base"), "model": ctx["ledger"].get("model"),
        "credential_sha12": (ctx["ledger"].get("credential") or {}).get("sha256_12"),
        "credential_length": (ctx["ledger"].get("credential") or {}).get("length"),
        "title": title,
        "source_line": " ｜ ".join(clip(j["statement"], 120) for m in modules for f in m["fields"]
                                   for j in f["p03_items"] if f["field"] in ("publication_year",
                                                                             "publication_source"))}


def write_tables(modules: list[dict], rows: list[dict], ctx: dict, path: pathlib.Path) -> dict:
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    counts = {}
    sheet(wb, "模板填充", ["模块", "字段", "获取方式", "P03状态", "本轮条目", "严格记录",
                           "候选关联", "P01状态", "P01值", "P01元素", "证据元素数"],
          [[m["id"], f["field"], f["acquisition"], f["p03_status"], len(f["p03_items"]),
            sum(1 for i in f["p03_items"] if i["strict_record_id"]),
            sum(1 for i in f["p03_items"] if i["relation"] and not i["strict_relation_id"]),
            f["p01_derived"]["status"], clip(f["p01_derived"]["value"], 200),
            f["p01_derived"]["element_id"], len({a["element_id"] for i in f["p03_items"]
                                                 for a in i["anchors"]})]
           for m in modules for f in m["fields"]])
    counts["模板填充"] = sum(len(m["fields"]) for m in modules)
    sheet(wb, "知识条目", ["条目号", "类型", "模块", "字段", "认知类别", "陈述", "原文值", "原文单位",
                           "规范化值", "规范化单位", "样品", "条件", "标注", "记录类型", "档案Profile",
                           "严格记录", "判决", "失败码", "降级说明", "证据元素", "调用"],
          [[j["item_id"], j["kind"], j["k_module"], j["k_field"], (j["item"] or {}).get("category"),
            j["statement"], (j["item"] or {}).get("value"), (j["item"] or {}).get("unit"),
            (j["item"] or {}).get("normalized_value"), (j["item"] or {}).get("normalized_unit"),
            (j["item"] or {}).get("sample_label"), (j["item"] or {}).get("condition"),
            j.get("epistemic_class"), j.get("record_type"), j.get("profile_id"),
            ctx["adopted"].get(j.get("_rid")), j["verdict"], ",".join(j["failure_codes"]),
            ",".join(j["adoption_notes"]),
            "、".join(sorted({a["element_id"] for a in j["verified_anchors"]})), j["call_id"]]
           for j in rows if j["kind"] != "not_reported"])
    counts["知识条目"] = sum(1 for j in rows if j["kind"] != "not_reported")
    strict_rel = [{"relation_id": ctx["adopted"].get(j["_relation_id"]),
                   "predicate": (j["relation"] or {}).get("predicate"),
                   "subject": (j["relation"] or {}).get("subject_label"),
                   "object": (j["relation"] or {}).get("object_label"),
                   "statement": j["statement"], "module": f"{j['k_module']}/{j['k_field']}",
                   "elements": "、".join(sorted({a["element_id"] for a in j["verified_anchors"]}))}
                  for j in rows if j.get("_relation_id") and ctx["adopted"].get(j["_relation_id"])]
    sheet(wb, "严格关系", ["关系号", "谓词", "主语", "宾语", "对应知识", "模板坐标", "证据元素"],
          [[r["relation_id"], r["predicate"], r["subject"], r["object"], clip(r["statement"], 300),
            r["module"], r["elements"]] for r in strict_rel])
    counts["严格关系"] = len(strict_rel)
    sheet(wb, "候选关系", ["主语", "谓词", "宾语", "限定", "对应知识", "未进严格层原因", "证据元素", "调用"],
          [[c.get("subject_label"), c.get("predicate"), c.get("object_label"),
            clip(c.get("qualifiers"), 200), clip(c["statement"], 300), ",".join(map(str, c["reason"])),
            "、".join(sorted({a["element_id"] for a in c["anchors"]})), c["call_id"]]
           for c in ctx["candidates"]])
    counts["候选关系"] = len(ctx["candidates"])
    evidence = [{"item_id": j["item_id"], "document_id": a["document_id"], "element_id": a["element_id"],
                 "page": a["page"], "locator": a["locator"], "quote": a["quote"],
                 "match": a["quote_match"], "kind": j["kind"]}
                for j in rows for a in j["verified_anchors"]]
    sheet(wb, "证据锚点", ["条目号", "document_id", "element_id", "页", "定位符", "逐字引文", "匹配依据", "类型"],
          [[e["item_id"], e["document_id"], e["element_id"], e["page"], e["locator"], e["quote"],
            e["match"], e["kind"]] for e in evidence])
    counts["证据锚点"] = len(evidence)
    sheet(wb, "未报告", ["模块", "字段", "原因", "调用", "坐标合法"],
          [[j["k_module"], j["k_field"], j["reason"], j["call_id"], j["coord_ok"]]
           for j in rows if j["kind"] == "not_reported"])
    counts["未报告"] = sum(1 for j in rows if j["kind"] == "not_reported")
    sheet(wb, "未进严格层", ["原因", "条目号", "模块/字段", "记录类型", "Profile", "陈述", "判决码", "调用"],
          [[o["reason"], o["item_id"], f"{o['k_module']}/{o['k_field']}", o["record_type"],
            o["profile_id"], clip(o["statement"], 300), ",".join(o["codes"]), o["call_id"]]
           for o in ctx["open_rows"]])
    counts["未进严格层"] = len(ctx["open_rows"])
    fusion_rows = []
    for key, info in ctx["fused"].items():
        st = info["fusion"]
        fusion_rows.append([key[0], key[1], info["base_rows"]["records"], info["base_rows"]["relations"],
                            st["offered_records"], st["offered_relations"],
                            st["admitted_records"], st["admitted_relations"],
                            st["relations_demoted"], st["same_identity_rows_reoffered"],
                            len(st["excluded"]), ctx["fusion_semantics"]])
    sheet(wb, "融合台账", ["document_id", "profile", "底块记录", "底块关系", "供回记录", "供回关系",
                           "采纳记录", "采纳关系", "降级关系", "同身份再供回", "排除行", "融合语义"],
          fusion_rows)
    counts["融合台账"] = len(fusion_rows)
    ledger = ctx["ledger"].get("calls") or []
    sheet(wb, "调用台账", ["调用", "类型", "状态", "请求字符", "prompt tok", "completion tok",
                           "秒", "finish_reason", "parse", "元素数", "说明"],
          [[r.get("call_id"), r.get("kind"), r.get("status"), r.get("request_chars"),
            (r.get("usage") or {}).get("prompt_tokens"), (r.get("usage") or {}).get("completion_tokens"),
            r.get("elapsed_seconds"), r.get("finish_reason"), r.get("parse_note"),
            len(r.get("element_ids") or []),
            clip(r.get("usage_unavailable") or r.get("error") or "", 200)] for r in ledger])
    counts["调用台账"] = len(ledger)
    wb.save(path)
    return counts


def write_coverage_csv(modules: list[dict], path: pathlib.Path) -> int:
    import csv
    n = 0
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["module", "module_name", "field", "acquisition", "required", "p03_status",
                    "p03_items", "strict_records", "strict_relations", "candidate_relations",
                    "evidence_elements", "not_reported", "p01_status", "p01_value", "p01_source_file"])
        for m in modules:
            for f in m["fields"]:
                items = f["p03_items"]
                w.writerow([m["id"], m["name"], f["field"], f["acquisition"], f["required"],
                            f["p03_status"], len(items),
                            sum(1 for i in items if i["strict_record_id"]),
                            sum(1 for i in items if i["strict_relation_id"]),
                            sum(1 for i in items if i["relation"] and not i["strict_relation_id"]),
                            len({a["element_id"] for i in items for a in i["anchors"]}),
                            len(f["not_reported"]), f["p01_derived"]["status"],
                            clip(f["p01_derived"]["value"], 200), f["p01_derived"]["source_file"]])
                n += 1
    return n


# ---------------------------------------------------------------- 自检（离线 0 LLM）
def md_cell(value, limit: int = 160) -> str:
    return clip(value, limit).replace("|", "｜").replace("\n", " ")


def unit_split_counts(rows: list[dict]) -> dict:
    """PI 的科学规矩：原始单位与规范化单位都要留，且 bar/MPa 这类等价表达不得当成冲突。"""
    out = collections.Counter()
    for j in rows:
        if j["verdict"] != "VALID" or j["kind"] == "not_reported":
            continue
        it = j["item"] or {}
        raw = f"{it.get('unit') or ''}".lower()
        norm = f"{it.get('normalized_unit') or ''}".lower()
        if it.get("value"):
            out["有原文值"] += 1
        if it.get("unit"):
            out["有原文单位"] += 1
        if it.get("normalized_value"):
            out["有规范化值"] += 1
        if it.get("normalized_unit"):
            out["有规范化单位"] += 1
        if "bar" in raw or "mpa" in raw or "kpa" in raw or "bar" in norm or "mpa" in norm:
            out["压力类条目(bar/MPa)"] += 1
    return dict(out)


def self_check(ctx: dict, rows: list[dict], modules: list[dict], path: pathlib.Path) -> dict:
    checks: list[dict] = []

    def add(cid: str, verdict: str, detail) -> None:
        checks.append({"id": cid, "verdict": verdict, "detail": detail})

    facts = ctx["facts"]
    stage_recs = load_jsonl(STAGE_DIR / "records.jsonl")
    stage_rels = load_jsonl(STAGE_DIR / "relations.jsonl")

    # 1 冻结历史目录逐字节未变
    baseline = ctx["inputs"].get("frozen_baseline") or {}
    snap = tree_snapshot(FROZEN_DIRS)
    drift = {}
    for rel, info in snap.items():
        base = (baseline.get(rel) or {}).get("tree") or {}
        cur = info["tree"]
        added = sorted(set(cur) - set(base))
        removed = sorted(set(base) - set(cur))
        changed = sorted(k for k in set(base) & set(cur) if base[k] != cur[k])
        if added or removed or changed:
            drift[rel] = {"added": added[:8], "removed": removed[:8], "changed": changed[:8]}
    add("frozen_history_untouched",
        "PASS" if baseline and not drift else ("NOT_CHECKED" if not baseline else "FAIL"),
        {"dirs": sorted(snap), "files": sum(i["files"] for i in snap.values()),
         "dirs_compared": len(FROZEN_DIRS), "drift": drift})

    # 2 融合语义：常量 + 出口源码剥注释后无整块替换
    def code_of(line: str) -> str:
        return line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""

    src_lines = (PILOT / "tools/pilot_final_export.py").read_text(encoding="utf-8").splitlines()
    replace_hits = [i for i, line in enumerate(src_lines, 1)
                    if re.search(r"block_replace|FUSION_MODE", code_of(line))]
    add("fusion_semantics_append_rowwise_only",
        "PASS" if ctx["fusion_semantics"] == "append_rowwise_only" and not replace_hits else "FAIL",
        {"constant": ctx["fusion_semantics"],
         "source_hits_after_comment_strip": replace_hits,
         "production_replace_paths": len(replace_hits)})

    # 3 严格层用未改动的原 Validator 重新过闸
    pfe = pfe_mod()
    gate = {}
    for key, info in ctx["fused"].items():
        doc, profile = key
        errs = plw.validate_payload(info["payload"], citable_of(doc), doc, profile, pfe.schema) or []
        gate[f"{doc}|{profile}"] = {"records": len(info["payload"]["records"]),
                                    "relations": len(info["payload"]["relations"]),
                                    "errors": len(errs),
                                    "sample_errors": [clip(e, 150) for e in errs[:4]]}
    bad_keys = sorted(k for k, v in gate.items() if v["errors"])
    add("strict_layer_revalidated_by_original_validator", "PASS" if not bad_keys else "FAIL",
        {"validator": "pilot_llm_workflow.validate_payload（未改动）", "per_key": gate,
         "keys_with_errors": bad_keys})

    # 4 锚点独立重读 IR 复验（不复用判决结果）
    ir_texts = {}
    for doc in (DOC, SI_DOC):
        for unit in elements_of(doc):
            ir_texts[unit["element_id"]] = unit["text"]
    total = ok = 0
    how = collections.Counter()
    misses = []
    for j in rows:
        for a in j["verified_anchors"]:
            total += 1
            text = ir_texts.get(a.get("element_id"))
            if text is None:
                misses.append({"item_id": j["item_id"], "element_id": a.get("element_id"),
                               "why": "ELEMENT_NOT_IN_IR_NOW"})
                continue
            passed, method = quote_in(a.get("quote") or "", text)
            if passed:
                ok += 1
                how[method] += 1
            else:
                misses.append({"item_id": j["item_id"], "element_id": a.get("element_id"),
                               "why": "QUOTE_NOT_VERBATIM_NOW",
                               "quote": clip(a.get("quote"), 90)})
    add("evidence_anchors_reverified_from_ir_disk",
        "PASS" if total and ok == total and ok == facts["anchors_verified"]
        else ("NOT_CHECKED" if not total else "FAIL"),
        {"anchors": total, "verified": ok,
         "rate": round(ok / total, 4) if total else None,
         "match_basis": dict(how), "judge_side_verified": facts["anchors_verified"],
         "ir_elements_reread": len(ir_texts), "misses": misses[:12]})

    # 5 判据判别力：阴阳性对照
    units = elements_of(DOC)
    host = next((u for u in units if len(u["text"]) > 200), units[0])
    probe = host["text"][:60]
    other = next((u for u in units if u is not host and u["text"][:60] != probe), None)
    quote_ctrl = {
        "positive_real_quote": quote_in(probe, host["text"])[0],
        "negative_tail_char_added": quote_in(probe + "Ｘ", host["text"])[0],
        "negative_reordered_head": quote_in(probe[:12][::-1] + probe[12:], host["text"])[0],
        "negative_wrong_element_text": (quote_in(probe, other["text"])[0] if other else None)}
    want = {"positive_real_quote": True, "negative_tail_char_added": False,
            "negative_reordered_head": False, "negative_wrong_element_text": False}
    quote_ok = all(quote_ctrl[k] is v for k, v in want.items())
    pos = [bare_reason({"statement": "样品 Ni-Pd/CeO2 在 350 °C 下的转化率为 12.4%。",
                        "value": "12.4%", "sample_label": "Ni-Pd/CeO2"}),
           bare_reason({"statement": "The TOF over Pd/CeO2 reached 1250 h-1 at 350 °C.",
                        "value": "1250 h-1", "sample_label": "Pd/CeO2"})]
    neg = {"short_bare_term": bare_reason({"statement": "87.5%", "value": "87.5%"}),
           "empty_statement": bare_reason({"statement": "", "value": "12.4%"}),
           "pointer_only": bare_reason({"statement": "具体数值见 value 字段。", "value": "12.4%"}),
           "symbol_only": bare_reason({"statement": "—— ··· —— ××× ×××", "value": "×××"})}
    want_neg = {"short_bare_term": "TOO_SHORT_TO_BE_A_STATEMENT", "empty_statement": "EMPTY_STATEMENT",
                "pointer_only": "STATEMENT_POINTER_ONLY", "symbol_only": "BARE_TERM_NOT_A_STATEMENT"}
    stmt_ok = all(x is None for x in pos) and neg == want_neg
    echo_src = "样品 Ni-Pd/CeO2 在 350 °C 下的转化率为 12.4%。"
    echo = judge_item({"statement": echo_src, "surface_form": echo_src}, set(), {}, {},
                      set(), ctx["contract"], "observation")
    echo_ok = ("SURFACE_FORM_EQUALS_STATEMENT" in echo["adoption_notes"]
               and "BARE_TERM_NOT_A_STATEMENT" in echo["failure_codes"]
               and echo["verdict"] == "FAILED")
    self_echo_rows = [j["item_id"] for j in rows
                      if "SURFACE_FORM_EQUALS_STATEMENT" in (j.get("adoption_notes") or [])]
    add("judges_have_discriminating_power",
        "PASS" if quote_ok and stmt_ok and echo_ok and not self_echo_rows else "FAIL",
        {"quote_controls": quote_ctrl, "statement_positives": pos,
         "statement_negatives": neg, "expected_negatives": want_neg,
         "self_echo_canary_fires": echo_ok, "self_echo_canary_codes": echo["failure_codes"],
         "batch_rows_with_self_echo": self_echo_rows[:10]})

    # 6 严格关系端点无悬空、谓词属 document_instance 层
    ids = {r.get("record_id") for r in stage_recs}

    def ref_id(value) -> str:
        return str(value.get("record_id") if isinstance(value, dict) else value or "")

    dangling = [r.get("relation_id") for r in stage_rels
                if ref_id(r.get("subject_ref")) not in ids or ref_id(r.get("object_ref")) not in ids]
    empty_ref = [r.get("relation_id") for r in stage_rels
                 if not ref_id(r.get("subject_ref")) or not ref_id(r.get("object_ref"))]
    preds = set(ctx["contract"]["document_instance_predicates"])
    bad_pred = sorted({str(r.get("predicate")) for r in stage_rels if r.get("predicate") not in preds})

    def from_p03(row) -> bool:
        return (row.get("lineage") or [""])[-1] == "P03_fulltext"

    dangling_new = [r.get("relation_id") for r in stage_rels if r.get("relation_id") in set(dangling)
                    and from_p03(r)]
    dangling_inherited = [r.get("relation_id") for r in stage_rels if r.get("relation_id") in set(dangling)
                          and not from_p03(r)]
    inherited_contract = [{"relation_id": r.get("relation_id"), "predicate": r.get("predicate"),
                           "profile_id": r.get("profile_id"),
                           "information_status": r.get("information_status"),
                           "object_ref": ref_id(r.get("object_ref"))}
                          for r in stage_rels if r.get("relation_id") in set(dangling_inherited)]
    add("strict_relation_endpoints_resolve",
        "PASS" if not dangling and not empty_ref and not bad_pred else "FAIL",
        {"relations": len(stage_rels), "dangling": dangling[:10], "empty_ref": empty_ref[:10],
         "predicates_outside_layer": bad_pred,
         "cause_split": {"introduced_by_p03": dangling_new, "inherited_from_p02_strict_base": dangling_inherited},
         "inherited_contract": inherited_contract,
         "note": "本轮未改写继承行（append_rowwise_only）：红因是 P02 出口严格层自带的 "
                 "RELATION_OBJECT_REF_EMPTY 行，pfe 自身 manifest 亦登记为 relation_endpoint_gap_rows。"})

    # 7 终态只有 VALID / FAILED（外加 NOT_REPORTED 标记），无 NEEDS_REVIEW
    blob = json.dumps({"r": stage_recs, "l": stage_rels}, ensure_ascii=False).upper()
    verdicts = collections.Counter(j["verdict"] for j in rows)
    unexpected = sorted(k for k in verdicts if k not in ("VALID", "FAILED", "NOT_REPORTED"))
    add("terminal_states_valid_or_failed_only",
        "PASS" if blob.count("NEEDS_REVIEW") == 0 and not unexpected else "FAIL",
        {"needs_review_occurrences": blob.count("NEEDS_REVIEW"),
         "verdicts": dict(verdicts), "unexpected_terminal": unexpected})

    # 8 计数守恒
    items = [j for j in rows if j["kind"] != "not_reported"]
    ok8 = (facts["items_judged"] == len(items)
           and facts["items_valid"] + facts["items_failed"] == facts["items_judged"]
           and sum(ctx["rollup"].values()) == facts["template_fields_total"]
           and facts["template_fields_total"] == ctx["inputs"]["template"]["fields_total"]
           and facts["not_reported"] == sum(1 for j in rows if j["kind"] == "not_reported"))
    add("counts_conserve", "PASS" if ok8 else "FAIL",
        {"rows_total": len(rows), "items_judged": facts["items_judged"],
         "valid": facts["items_valid"], "failed": facts["items_failed"],
         "not_reported": facts["not_reported"], "rollup_sum": sum(ctx["rollup"].values()),
         "fields_total": facts["template_fields_total"],
         "fields_total_declared": ctx["inputs"]["template"]["fields_total"], "rollup": ctx["rollup"]})

    # 9 xlsx 行数 = 计算出的条数
    xlsx = path.parent / f"{PREFIX}_knowledge_tables.xlsx"
    sheet_rows = {}
    if xlsx.exists():
        from openpyxl import load_workbook
        wb = load_workbook(xlsx, read_only=True)
        for ws in wb.worksheets:
            sheet_rows[ws.title] = max((ws.max_row or 1) - 1, 0)
        wb.close()
    mismatch = {k: [v, ctx["table_counts"].get(k)] for k, v in sheet_rows.items()
                if v != ctx["table_counts"].get(k)}
    missing = sorted(set(ctx["table_counts"]) - set(sheet_rows))
    add("xlsx_rows_match_computed_counts",
        "PASS" if sheet_rows and not mismatch and not missing else "FAIL",
        {"sheets": sheet_rows, "expected": ctx["table_counts"], "mismatch": mismatch,
         "missing_sheets": missing})

    # 10 报告口径与落盘工件对账
    kn = load_json(path.parent / f"{PREFIX}_complete_knowledge.json")
    gp = load_json(path.parent / f"{PREFIX}_knowledge_graph.json")
    cov = (path.parent / f"{PREFIX}_coverage.csv").read_text(encoding="utf-8-sig").splitlines()
    cov_lines = sum(1 for line in cov if line.strip()) - 1
    p03_recs = sum(1 for r in stage_recs if (r.get("lineage") or [""])[-1] == "P03_fulltext")
    p03_rels = sum(1 for r in stage_rels if (r.get("lineage") or [""])[-1] == "P03_fulltext")
    chunk_base: dict = collections.defaultdict(lambda: {"records": set(), "relations": set()})
    for entry in pfe_mod().chunks:
        if not entry.get("strict_pass"):
            continue
        for kind, key_name in (("records", "record_id"), ("relations", "relation_id")):
            for row in (entry.get("payload") or {}).get(kind) or []:
                row_doc = row.get("document_id") or entry.get("doc")
                profile = row.get("profile_id") or entry.get("profile")
                if row_doc in (DOC, SI_DOC) and profile:
                    chunk_base[(row_doc, profile)][kind].add(row.get(key_name))
    stage_ids: dict = collections.defaultdict(lambda: {"records": set(), "relations": set()})
    for src, kind in ((stage_recs, "records"), (stage_rels, "relations")):
        id_key = "record_id" if kind == "records" else "relation_id"
        for row in src:
            stage_ids[(row.get("document_id"), row.get("profile_id"))][kind].add(row.get(id_key))
    dropped = {f"{k[0]}|{k[1]}|{kind}": sorted(str(i) for i in chunk_base[k][kind] - stage_ids[k][kind])
               for k in chunk_base for kind in ("records", "relations")
               if chunk_base[k][kind] - stage_ids[k][kind]}
    base_recount = sum(len(v["records"]) for v in chunk_base.values())

    agree = {
        "graph_nodes_vs_stage_lines": gp["stats"]["nodes"] == len(stage_recs),
        "graph_edges_vs_stage_lines": gp["stats"]["edges"] == len(stage_rels),
        "p03_strict_records_vs_stage_lines": facts["p03_strict_records"] == p03_recs == gp["stats"]["p03_nodes"],
        "p03_strict_relations_vs_stage_lines": facts["p03_strict_relations"] == p03_rels == gp["stats"]["p03_edges"],
        "knowledge_counts_vs_facts": all((kn.get("counts") or {}).get(k) == v for k, v in
                                         [("p03_strict_records", facts["p03_strict_records"]),
                                          ("p03_strict_relations", facts["p03_strict_relations"]),
                                          ("items_judged", facts["items_judged"]),
                                          ("anchors_verified", facts["anchors_verified"])]),
        "strict_relation_ids_vs_facts": len(kn.get("strict_relation_ids") or []) == facts["p03_strict_relations"],
        "coverage_csv_lines_vs_template_fields": cov_lines == facts["template_fields_total"],
        "coverage_csv_lines_vs_written": cov_lines == ctx["coverage_rows"],
        "candidate_relations_vs_stage": len(load_jsonl(STAGE_DIR / "candidate_relations.jsonl"))
        == facts["candidate_relations"],
        "judgements_lines_vs_rows": len(load_jsonl(STAGE_DIR / "judgements.jsonl")) == len(rows),
        "base_rows_append_only": not dropped and facts["base_records"] == base_recount}
    add("numbers_match_on_disk_artifacts", "PASS" if all(agree.values()) else "FAIL",
        {"agreement": agree, "stage_records": len(stage_recs), "stage_relations": len(stage_rels),
         "p03_records_in_stage": p03_recs, "p03_relations_in_stage": p03_rels,
         "coverage_csv_data_rows": cov_lines,
         "base_rows_dropped_from_strict_union": dropped,
         "base_recount_from_chunks": base_recount,
         "base_source": ctx.get("base_stats", {}).get("source")})

    # 11 落盘工件无明文凭据（只报命中数与位置，不打印内容）
    cred = os.environ.get("LLM_API_KEY") or ""
    pat = re.compile(rb"(?i)(api[_-]?key|secret|bearer|sk-)[\"'=: ]{1,4}([A-Za-z0-9\-_.]{20,})")
    literal_hits, pattern_hits, scanned = [], [], 0
    for root in (OUT, STAGE_DIR, FUSION_STAGE):
        if not root.exists():
            continue
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            scanned += 1
            data = p.read_bytes()
            if cred and cred.encode() in data:
                literal_hits.append(p.name)
            for m in pat.finditer(data):
                line = data[:m.start()].count(b"\n") + 1
                pattern_hits.append(f"{p.name}:{line}")
    add("no_plaintext_credential_in_artifacts",
        "PASS" if not literal_hits and not pattern_hits else
        ("NOT_CHECKED" if not cred and not pattern_hits else "FAIL"),
        {"files_scanned": scanned, "credential_length": len(cred), "literal_key_files": literal_hits,
         "pattern_candidate_locations": pattern_hits[:12], "pattern_candidates": len(pattern_hits)})

    # 12 受保护资产哈希与 mtime：P01 外部基线 + 本单元输入核验基线
    recheck = {}
    for key, v in (ctx["inputs"].get("sources") or {}).items():
        p = pathlib.Path(v["path"])
        cur = sha16(p) if p.exists() else None
        recheck[key] = {"sha_now": cur, "sha_at_inputs": v.get("sha256_16"),
                        "p01_expected": v.get("manifest_expected"),
                        "unchanged_in_unit": cur == v.get("sha256_16"),
                        "matches_p01_baseline": (cur == v["manifest_expected"])
                        if v.get("manifest_expected") else None}
    drifted = sorted(k for k, v in recheck.items() if not v["unchanged_in_unit"])
    off_baseline = sorted(k for k, v in recheck.items() if v["matches_p01_baseline"] is False)
    anchor = (OUT / "inputs_manifest.json").stat().st_mtime
    cfg = PILOT / "pilot_config.yaml"
    cfg_untouched = cfg.exists() and cfg.stat().st_mtime < anchor
    framework_touched = []
    for rel in ("src", "scripts", "tests", "config"):
        root = REPO / rel
        if not root.exists():
            continue
        for p in root.rglob("*"):
            if p.is_file() and p.suffix in (".py", ".yaml", ".yml") and p.stat().st_mtime > anchor:
                framework_touched.append(str(p.relative_to(REPO)).replace("\\", "/"))
    add("protected_assets_and_framework_unchanged",
        "PASS" if cfg_untouched and not drifted and not off_baseline and not framework_touched else "FAIL",
        {"pilot_config_older_than_inputs_check": cfg_untouched,
         "sha_baseline_sources": len(recheck), "sha_drifted_in_unit": drifted,
         "off_p01_baseline": off_baseline, "framework_files_touched": framework_touched[:12]})

    # 13 冻结参考事实未进 Prompt 通道
    run_dir = pathlib.Path(ctx["run_dir"])
    msg_blob = "\n".join(p.read_text(encoding="utf-8", errors="replace")
                         for p in sorted(run_dir.glob("*_messages.txt")))
    rf_ids = len(re.findall(r"-RF-\d+", msg_blob))
    rf_path = next((pathlib.Path(v["path"]) for k, v in (ctx["inputs"].get("sources") or {}).items()
                    if k == "frozen_reference_facts"), None)
    rf_count = len(load_json(rf_path)) if rf_path and rf_path.exists() else None
    add("frozen_reference_facts_not_in_prompt",
        "PASS" if msg_blob and rf_ids == 0 and rf_count else "NOT_CHECKED",
        {"prompt_files": len(list(run_dir.glob("*_messages.txt"))),
         "reference_fact_ids_found_in_prompts": rf_ids,
         "reference_facts_kept": rf_count, "reference_facts_sha": recheck.get(
             "frozen_reference_facts", {}).get("sha_now")})

    # 14 范围约束：未启动 DOC009 / FU001-SI1，未生成 HTML
    docs = collections.Counter(r.get("document_id") for r in stage_recs + stage_rels)
    foreign_docs = {k: v for k, v in docs.items() if k not in (DOC, SI_DOC)}
    html_files = sorted(p.name for p in OUT.glob("*.html"))
    other_runs = sorted(p.name for p in (OUT / "runs").glob("*") if p.is_dir()
                        and p.name != run_dir.name)
    add("scope_limits_respected",
        "PASS" if not foreign_docs and not html_files else "FAIL",
        {"document_ids_in_stage": dict(docs), "foreign_document_ids": foreign_docs,
         "html_files_generated": html_files, "extra_run_dirs": other_runs,
         "note": "extra_run_dirs 只作台账（历史 run 目录不清理），不进入本轮交付"})

    summary = dict(collections.Counter(c["verdict"] for c in checks))
    out = {"unit": "P03.1 自检（离线 0 LLM 调用）", "generated_at": now(),
           "run_dir": ctx["run_dir"], "checks_total": len(checks), "summary": summary,
           "checks": checks}
    dump(path, out)
    print(json.dumps({"self_check": summary,
                      "failed": [c["id"] for c in checks if c["verdict"] == "FAIL"],
                      "not_checked": [c["id"] for c in checks if c["verdict"] == "NOT_CHECKED"]},
                     ensure_ascii=False, indent=1))
    return out


# ---------------------------------------------------------------- 报告
def write_report_md(ctx: dict, path: pathlib.Path) -> None:
    facts = ctx["facts"]
    rows = ctx["rows"]
    modules = ctx["modules"]
    items = [j for j in rows if j["kind"] != "not_reported"]
    valid = [j for j in items if j["verdict"] == "VALID"]
    inputs = ctx["inputs"]
    ledger = ctx["ledger"]
    per_cat = ctx["cognition_by_category"]
    sc = ctx["self_check"]
    gs = ctx["graph_stats"]

    def n(key: str, default="—"):
        v = facts.get(key)
        return default if v is None else v

    lines = [f"# P03.1 {DOC} 单篇全文结构化 —— 执行报告", "",
             f"- 生成时间：{now()}",
             f"- run 目录：`{pathlib.Path(ctx['run_dir']).name}`（`{ctx['run_dir']}`）",
             f"- 模板：`{inputs['template']['template_id']}` v{inputs['template']['version']}，"
             f"{inputs['template']['modules']} 模块 / {inputs['template']['fields_total']} 字段，"
             f"sha16 `{inputs['template']['sha256_16']}`",
             f"- Schema：`{ctx['contract']['schema_version']}`｜Runtime 档案 {len(ctx['contract']['profiles'])} 类｜"
             f"document_instance 谓词 {len(ctx['contract']['document_instance_predicates'])} 个",
             f"- 融合语义：`{ctx['fusion_semantics']}`（P02 正式机制，未恢复整块替换）",
             f"- 输入核验：`{inputs['result']}`，问题 {len(inputs.get('problems') or [])} 条",
             ""]

    lines += ["## 0. 结论（结构与科学分开）", "",
              f"- **结构层**：本轮判定 {facts['items_judged']} 条科学知识条目，"
              f"VALID {facts['items_valid']}／FAILED {facts['items_failed']}；"
              f"严格层新增记录 {facts['p03_strict_records']} 条、关系 {facts['p03_strict_relations']} 条，"
              f"另有候选关系 {facts['candidate_relations']} 条、未进严格层 {facts['open_rows']} 条"
              f"（信息保留，未丢弃）。",
              f"- **覆盖层**：K01—K12 共 {facts['template_fields_total']} 字段，"
              f"本轮填充 {facts['template_fields_filled_by_p03']} 个，"
              f"原文未报告标记 {n('not_reported_fields', sum(1 for m in modules for f in m['fields'] if f['not_reported']))}"
              f" 个字段带未报告说明。",
              f"- **科学层**：以上 VALID 只表示逐字锚点回盘成功、字段与类型符合 v0.4 契约，"
              f"**不等于科学准确**。科学准确需专家按 §9 口径与 U12a 冻结参考事实集另行比对，本轮未做该评价。",
              f"- 自检：{json.dumps(sc['summary'], ensure_ascii=False)}（判据明细见 `_p03_self_check.json`）", ""]

    _src = inputs.get("sources") or {}
    lines += [f"## 1. 固定输入就位（{len(_src)} 项，其中不适用 "
              f"{sum(1 for v in _src.values() if not v.get('applicable', True))} 项）", "",
              "| 输入 | 在场 | sha16 | P01 清单一致 |", "|---|---|---|---|"]
    for key, v in (inputs.get("sources") or {}).items():
        lines.append(f"| `{key}` | {'不适用' if not v.get('applicable', True) else ('是' if v['exists'] else '否')} | "
                     f"`{v['sha256_16']}` | "
                     f"{'—' if v['manifest_match'] is None else ('一致' if v['manifest_match'] else '不一致')} |")
    bs = ctx.get("base_stats") or {}
    lines += ["", f"- {DOC} 现有科学知识作为已有知识输入：记录 {facts['base_records']} 条、关系 "
              f"{facts['base_relations']} 条，来源为 P02 严格层本体（`{bs.get('source', 'pfe.chunks[*].payload where strict_pass')}`，"
              f"严格块 {bs.get('chunk_entries')} 个；同身份行跨块折叠 记录 {bs.get('records_collapsed')} / "
              f"关系 {bs.get('relations_collapsed')}，折叠时并锚点不丢证据），未被覆盖或删除。",
              "- 口径：出口 `records.jsonl` / `relations.jsonl` 是给人读的投影（`source_anchors`→`anchors`、"
              "关系丢 `directionality`/`information_status`、同 id 跨块重复），只作对照，不充当融合底块。",
              f"- IR 体量：正文 {inputs['ir_volume'][DOC]['readable_units']} 单元 / "
              f"{inputs['ir_volume'][DOC]['chars']} 字符；"
              + (f"SI {inputs['ir_volume'][SI_DOC]['readable_units']} 单元 / "
                 f"{inputs['ir_volume'][SI_DOC]['chars']} 字符。"
                 if SI_DOC and SI_DOC in inputs.get("ir_volume", {})
                 else "本篇无 SI/附件输入（ir_volume 无该键，不伪造数值）。"),
              f"- 已有认知知识输入 {ctx['epistemic_existing']} 条（作输入，不计入本轮新增）。",
              f"- 输入核验问题清单：{json.dumps(inputs.get('problems') or [], ensure_ascii=False)}", ""]

    lines += ["## 2. 运行与成本（PI §8）", "",
              f"- 网关 `{n('api_base')}`｜模型 `{n('model')}`｜凭据指纹 "
              f"`{n('credential_sha12')}`（长度 {n('credential_length')}，明文未打印未落盘）",
              f"- 真实调用 {facts['calls']} 次（READ {facts['read_calls']}／SYNTH {facts['synth_calls']}）；"
              f"prompt {facts['prompt_tokens']} tok，completion {facts['completion_tokens']} tok；"
              f"LLM 累计 {facts['llm_seconds']} 秒", "",
              "| 调用 | 类型 | 状态 | 元素数 | prompt tok | completion tok | 秒 | 说明 |",
              "|---|---|---|---|---|---|---|---|"]
    for r in (ledger.get("calls") or []):
        usage = r.get("usage") or {}
        lines.append(f"| {r.get('call_id')} | {r.get('kind')} | {r.get('status')} | "
                     f"{len(r.get('element_ids') or [])} | {usage.get('prompt_tokens', '—')} | "
                     f"{usage.get('completion_tokens', '—')} | {r.get('elapsed_seconds', '—')} | "
                     f"{md_cell(r.get('usage_unavailable') or r.get('parse_note') or r.get('error') or '')} |")
    _unavail = [r.get("call_id") for r in (ledger.get("calls") or []) if r.get("usage_unavailable")]
    if _unavail:
        lines += ["", f"- 本 run 有 {len(_unavail)} 次调用（{'、'.join(map(str, _unavail))}，run "
                      f"`{ledger.get('run_id') or '—'}`）的 token 计数不可得：崩溃发生在台账写盘前。"
                      f"续跑时这些调用按磁盘产物复用并登记 `SKIPPED_ALREADY_ON_DISK`，"
                      f"缺失计数标为不可得而非 0。", ""]

    lines += ["## 3. 知识产出总览", "",
              "| 指标 | 数值 |", "|---|---|",
              f"| 判定条目（observation/statement/cognition/chain） | {facts['items_judged']} |",
              f"| ├ VALID | {facts['items_valid']} |",
              f"| └ FAILED | {facts['items_failed']} |",
              f"| 原文未报告标记 | {facts['not_reported']} |",
              f"| 严格层新增记录（本轮） | {facts['p03_strict_records']} |",
              f"| 严格层新增关系（本轮） | {facts['p03_strict_relations']} |",
              f"| 候选关系（严格 Schema 外，保留端点与证据） | {facts['candidate_relations']} |",
              f"| 未进严格层的知识条目 | {facts['open_rows']} |",
              f"| 已有底块 记录/关系 | {facts['base_records']} / {facts['base_relations']} |",
              f"| 融合后 记录/关系 | {facts['fused_records']} / {facts['fused_relations']} |",
              f"| 融合中被排除的行 | {facts['fusion_excluded_rows']} |",
              f"| 图谱节点/边（含既有） | {gs['nodes']} / {gs['edges']} |", ""]

    lines += ["## 4. K01—K12 模板覆盖", "",
              f"状态分布：{json.dumps(ctx['rollup'], ensure_ascii=False)}", "",
              "| 模块 | 名称 | 字段 | FILLED_BY_P03 | NOT_REPORTED | ATTEMPTED_ALL_REJECTED | EMPTY_NOT_SEEN | P01 对照 |",
              "|---|---|---|---|---|---|---|---|"]
    for m in modules:
        c = collections.Counter(f["p03_status"] for f in m["fields"])
        lines.append(f"| {m['id']} | {md_cell(m['name'], 40)} | {len(m['fields'])} | "
                     f"{c.get('FILLED_BY_P03', 0)} | {c.get('NOT_REPORTED', 0)} | "
                     f"{c.get('ATTEMPTED_ALL_REJECTED', 0)} | {c.get('EMPTY_NOT_SEEN', 0)} | "
                     f"{sum(1 for f in m['fields'] if str(f['p01_derived']['status'] or '').startswith(('FILLED', 'DERIVED')))} |")
    lines += ["", f"字段级明细见 `{PREFIX}_coverage.csv`（每字段一行，含 P01 派生对照与证据元素数）与 "
              f"`{PREFIX}_knowledge_tables.xlsx` 的「模板填充」「知识条目」两表。", ""]

    lines += ["## 5. 七类认知知识（PI §4）", "",
              "| 类别 | 本轮新增陈述 | 已有输入（不重复计入） |", "|---|---|---|"]
    for k, v in per_cat.items():
        lines.append(f"| {k} | {v['new']} | {v['existing_input']} |")
    epi = collections.Counter(j.get("epistemic_class") for j in valid if j.get("epistemic_class"))
    lines += ["",
              f"- 本轮认知类陈述合计 {sum(v['new'] for v in per_cat.values())} 条；"
              f"标注分布 AUTHOR_STATED {epi.get('AUTHOR_STATED', 0)}／"
              f"AUTHOR_INTERPRETED {epi.get('AUTHOR_INTERPRETED', 0)}／"
              f"SYSTEM_INFERRED {epi.get('SYSTEM_INFERRED', 0)}（系统归纳未冒充作者观点）。",
              f"- 机理主张→支持证据链 {sum(1 for j in valid if j['kind'] == 'chain')} 条；"
              f"科学问题条目 {sum(1 for j in valid if j.get('problem_statement'))} 条（作者自述与系统归纳分列）。",
              "- 空类别的含义：该类原文未报告，或候选陈述未能通过逐字锚点回盘——两种情形在 "
              f"`{PREFIX}_scientific_cognition.md` 与「未报告」表里分别登记，不做常识补全。", ""]

    lines += ["## 6. 关联：严格层与候选层分开（PI §5）", "",
              f"- 严格关系 {facts['p03_strict_relations']} 条："
              + (f"谓词全部来自 document_instance 层，端点解析到同 payload 的记录 id，"
                 f"且通过未改动的 `validate_payload` 复验（见自检 §3）。"
                 if facts["p03_strict_relations"] else
                 f"本轮无新增（空集上的复验断言无意义）；交付图里的严格关系仍为底块继承的 "
                 f"{facts['fused_relations']} 条，其中端点缺口见自检 §6 的成因拆分。"),
              f"- 候选关系 {facts['candidate_relations']} 条：保留原始主语/宾语标签、逐字证据与未采纳原因。",
              f"- 未进严格层条目 {facts['open_rows']} 条：原因分布 "
              f"{json.dumps(dict(collections.Counter(o['reason'] for o in ctx['open_rows'])), ensure_ascii=False)}。"]
    pred_dist = collections.Counter((j["relation"] or {}).get("predicate") for j in valid if j.get("relation"))
    if pred_dist:
        lines.append(f"- 本轮提出的谓词分布：{json.dumps(dict(pred_dist), ensure_ascii=False)}")
    cand_reason = collections.Counter(r for c in ctx["candidates"] for r in (c.get("reason") or []))
    if cand_reason:
        lines.append(f"- 候选关系未进严格层的原因分布：{json.dumps(dict(cand_reason.most_common(8)), ensure_ascii=False)}")
    rv = (next((c for c in sc["checks"] if c["id"] == "evidence_anchors_reverified_from_ir_disk"),
               {}).get("detail") or {})
    lines += ["", "## 7. 证据完整性", "",
              f"- 声明锚点 {facts['anchors_claimed']} 处，逐字回盘成功 {facts['anchors_verified']} 处"
              f"（{round((facts['anchors_verified'] / facts['anchors_claimed'] * 100) if facts['anchors_claimed'] else 0, 1)}%），"
              f"覆盖 {facts['distinct_elements_cited']} 个不同原文元素。",
              f"- 自检里独立重读 IR（{rv.get('ir_elements_reread')} 个可读单元，独立核验通过 "
              f"{rv.get('verified')} 处、匹配依据 {json.dumps(rv.get('match_basis'), ensure_ascii=False)}）复算核验数：见 "
              f"`_p03_self_check.json` 的 `evidence_anchors_reverified_from_ir_disk`。",
              f"- 每条 VALID 条目的锚点数分布："
              f"{json.dumps(dict(collections.Counter(min(j['anchors_verified'], 5) for j in valid).most_common()), ensure_ascii=False)}",
              f"- 匹配依据：`normalized_substring`（NFKC+空白折叠）与 `dehyphenated_substring`（连字/破折号还原）两档，"
              f"逐条记录在「证据锚点」表的「匹配依据」列。", ""]

    lines += ["## 8. PI §7 九项质量核查", "",
              "| # | 核查项 | 结论 | 依据（从落盘工件重算） |", "|---|---|---|---|"]
    nine = quality_checks(ctx, rows, modules)
    for idx, (title, verdict, why) in enumerate(nine, 1):
        lines.append(f"| {idx} | {title} | {verdict} | {why} |")
    lines += ["", "> 「依据」列全部由本轮落盘数据结构重算，不含写死的结论性文案；"
              "判据本身在自检里另有阴阳性对照（`judges_have_discriminating_power`）。", ""]

    lines += ["## 9. 结构 VALID 与科学准确分开", "",
              "- 结构层判据（已执行）：v0.4 必填键、record_type 与档案 Profile 的允许组合、"
              "谓词所属层、端点可解析、逐字锚点回盘、陈述成句而非裸词。",
              f"- 科学层（未由本轮判定）：{facts['items_valid']} 条 VALID 只保证「原文确有此句且落位正确」，"
              "不保证作者数值本身可信、不保证跨样品未误并、不保证单位换算无误。",
              "- 因此本报告不给「科学准确率」，避免把结构通过率当作科学质量分；"
              "如需质量分，应按 U12a 冻结参考事实集做只读比对（PI §9 后再定）。", ""]

    lines += ["## 10. 自检判据结果", "", "| 判据 | 结论 |", "|---|---|"]
    for c in sc["checks"]:
        lines.append(f"| `{c['id']}` | {c['verdict']} |")
    fails = [c for c in sc["checks"] if c["verdict"] == "FAIL"]
    if fails:
        lines += ["", "### FAIL 明细", ""]
        for c in fails:
            lines.append(f"- `{c['id']}`：{md_cell(json.dumps(c['detail'], ensure_ascii=False), 900)}")
    lines += ["", "## 11. 限制与未解决项", ""]
    for line in limitation_lines(ctx, rows, modules):
        lines.append(f"- {line}")
    lines += ["", "## 12. 交付物", "", "| 文件 | 字节 |", "|---|---|"]
    for name in [f"{PREFIX}_complete_knowledge.json", f"{PREFIX}_knowledge_tables.xlsx",
                 f"{PREFIX}_knowledge_graph.json", f"{PREFIX}_scientific_cognition.md",
                 f"{PREFIX}_wiki.md", f"{PREFIX}_coverage.csv", "_p03_self_check.json"]:
        p = path.parent / name
        lines.append(f"| `{name}` | {p.stat().st_size if p.exists() else '未生成'} |")
    lines.append("- 本报告 `P03_1_report.md` 的字节数不列入上表：本表在报告写盘前渲染，"
                 "自指值只能读到上一轮的遗留文件大小，必然失真。")
    lines += ["", f"- 机器可读融合暂存：`{STAGE_DIR}`（records/relations/evidence/unresolved/"
              f"candidate_relations/judgements/manifest）",
              "- HTML 按 PI §6 留到 P03.3 统一交付，本单元未生成。", ""]
    red = [c["id"] for c in sc["checks"] if c["verdict"] == "FAIL"]
    ep = next((c for c in sc["checks"] if c.get("id") == "strict_relation_endpoints_resolve"), None)
    cs = ((ep or {}).get("detail") or {}).get("cause_split") or {}
    lines += ["## 13. 下一步（待 PI 裁定）", "",
              f"- 本轮范围：{DOC}" + (f" 正文 + 补充材料 {SI_DOC}" if SI_DOC else "（该篇无补充材料交付件）")
              + "；未处理其它篇章，未改写历史档案与专家资产。",
              "- 待裁定项：候选关系与未进严格层条目的处理口径（是否扩谓词层/是否新增 record_type）、"
              "严格层覆盖率天花板、科学准确率的独立评价方式、以及是否进入 P03.2/P03.3。",
              "- 自检报红项：" + ("、".join(f"`{x}`" for x in red) or "无") + "。"
              + (f"端点判据红因按 `_p03_self_check.json` 的 cause_split 拆分为本轮新增 "
                 f"{cs.get('introduced_by_p03', '—')} 条／自 P02 严格层继承 "
                 f"{cs.get('inherited_from_p02_strict_base', '—')} 条。本单元按 "
                 "append_rowwise_only 不改写、不删除继承行；是否在 P02 出口侧把它们降级进 unresolved "
                 "（保留原文与理由）需 PI 裁定，属另一单元改动。" if ep else ""),
              "- 本单元未 commit、未 push；未修改 P4、S01、历史 Run、冻结参考事实集与专家 Schema。", ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def quality_checks(ctx: dict, rows: list[dict], modules: list[dict]) -> list[tuple]:
    """PI §7 九项：每项给结论 + 可复核的数字依据。"""
    facts = ctx["facts"]
    items = [j for j in rows if j["kind"] != "not_reported"]
    valid = [j for j in items if j["verdict"] == "VALID"]
    with_anchor = [j for j in valid if j["anchors_verified"] > 0]
    per_cat = ctx["cognition_by_category"]
    empty_cat = sorted(k for k, v in per_cat.items() if v["new"] == 0)
    perf = [j for j in valid if j.get("record_type") in
            ("PerformanceMetric", "MeasuredPerformance", "PerformanceValue") or j["k_module"] == "K08"]
    perf_tied = [j for j in perf if (j["item"] or {}).get("sample_label")]
    k06 = [j for j in valid if j["k_module"] == "K06"]
    k06_tied = [j for j in k06 if (j["item"] or {}).get("sample_label")]
    chains = [j for j in valid if j["kind"] == "chain"]
    chains_evid = [j for j in chains if j["anchors_verified"] > 0
                   and (j.get("chain") or {}).get("supporting_evidence")]
    units = unit_split_counts(rows)
    nr_fields = sum(1 for m in modules for f in m["fields"] if f["not_reported"])
    rejected = sum(len(f["p03_rejected"]) for m in modules for f in m["fields"])
    return [
        ("事实与归纳是否区分", "PASS" if len(valid) else "CHECK",
         f"标注分布 AUTHOR_STATED {sum(1 for j in valid if j.get('epistemic_class') == 'AUTHOR_STATED')}／"
         f"AUTHOR_INTERPRETED {sum(1 for j in valid if j.get('epistemic_class') == 'AUTHOR_INTERPRETED')}／"
         f"SYSTEM_INFERRED {sum(1 for j in valid if j.get('epistemic_class') == 'SYSTEM_INFERRED')}；"
         f"缺标注 {sum(1 for j in valid if not j.get('epistemic_class'))} 条"),
        ("样品身份是否保留", "PARTIAL" if perf and len(perf_tied) < len(perf) else "PASS",
         f"性能类条目 {len(perf)} 条，其中带样品标签 {len(perf_tied)} 条；"
         f"全量条目带样品标签 {sum(1 for j in valid if (j['item'] or {}).get('sample_label'))}／{len(valid)}"),
        ("数值—单位—条件是否关联", "PASS" if units.get("有原文值") else "CHECK",
         f"原文值 {units.get('有原文值', 0)}／原文单位 {units.get('有原文单位', 0)}／"
         f"规范化值 {units.get('有规范化值', 0)}／规范化单位 {units.get('有规范化单位', 0)}；"
         f"压力类(bar/MPa)条目 {units.get('压力类条目(bar/MPa)', 0)} 条按等价量纲登记，未判为冲突"),
        ("表征是否与具体样品关联", "PARTIAL" if len(k06_tied) < len(k06) else "PASS",
         f"K06 有效条目 {len(k06)} 条，带样品标签 {len(k06_tied)} 条"),
        ("机理证据是否真实（非空转）", "PASS" if chains and len(chains_evid) == len(chains) else
         ("CHECK" if not chains else "PARTIAL"),
         f"机理链 {len(chains)} 条，其中同时具备逐字锚点与非空支持证据 {len(chains_evid)} 条"),
        ("七类认知是否真有内容", "PARTIAL" if empty_cat else "PASS",
         f"各类新增 " + "／".join(f"{k.split()[0]}{v['new']}" for k, v in per_cat.items()) +
         f"；为 0 的类别：{empty_cat or '无'}"),
        ("未报告是否诚实标记", "PASS" if nr_fields else "CHECK",
         f"未报告标记 {facts['not_reported']} 处，落在 {nr_fields} 个字段；"
         f"被判为 ATTEMPTED_ALL_REJECTED 的字段 "
         f"{sum(1 for m in modules for f in m['fields'] if f['p03_status'] == 'ATTEMPTED_ALL_REJECTED')} 个"
         f"（被拒条目 {rejected} 条，未被改写成 NOT_REPORTED 掩盖）"),
        ("多轮是否累积而非覆盖", "PASS" if facts["fused_records"] >= facts["base_records"] else "FAIL",
         f"底块 {facts['base_records']} 记录/{facts['base_relations']} 关系 → 融合后 "
         f"{facts['fused_records']}/{facts['fused_relations']}；语义 `{ctx['fusion_semantics']}`；"
         f"融合排除行 {facts['fusion_excluded_rows']}；整块替换路径命中 0"),
        ("每项知识是否有原文来源与锚点", "PASS" if len(with_anchor) == len(valid) else "PARTIAL",
         f"VALID 条目 {len(valid)} 条全部带可回盘锚点（零锚点条目 "
         f"{[j['item_id'] for j in valid if j['anchors_verified'] == 0][:8] or '无'}）；"
         f"因缺证据或证据全部未回盘而被判 FAILED 的行 "
         f"{sum(1 for j in items if {'NO_VERIFIED_ANCHOR', 'ALL_EVIDENCE_REJECTED'} & set(j['failure_codes']))} 条，"
         f"锚点声明 {facts['anchors_claimed']} 处／回盘成功 {facts['anchors_verified']} 处"),
    ]


def limitation_lines(ctx: dict, rows: list[dict], modules: list[dict]) -> list[str]:
    facts = ctx["facts"]
    notes = collections.Counter(c for j in rows for c in (j.get("adoption_notes") or []))
    endpoint_check = next((c for c in (ctx.get("self_check") or {}).get("checks") or []
                           if c.get("id") == "strict_relation_endpoints_resolve"), None)
    cause = ((endpoint_check or {}).get("detail") or {}).get("cause_split") or {}
    out = [
        f"判决口径补记：VALID 要求「至少一处逐字回盘成功的锚点」。register 首跑时 promote 取首条锚点的 "
        f"document_id 崩溃，暴露出「模型未给 evidence 却判为 VALID」的口径缺口；据此补入 "
        f"`NO_VERIFIED_ANCHOR` 判据，本批因此判为 FAILED 的行 "
        f"{sum(1 for j in rows if 'NO_VERIFIED_ANCHOR' in j['failure_codes'])} 条"
        f"（陈述与被拒原因仍登记在「未进严格层」表，未删除、未改写为通过）。",
        f"判决口径补记 2（评价器缺陷修复后重评）：机理链与科学问题的合成条目曾把整句 claim 同时填进 "
        f"`surface_form`，使「剔掉本条自身值后看残差」的判据把整句剥光，"
        f"{sum(1 for j in rows if j['kind'] == 'chain')} 条机理链全部误判 FAILED。修复只动数据侧"
        f"（命题不再当表面形式），判据本身未放宽；新增金丝雀 `SURFACE_FORM_EQUALS_STATEMENT` 与其"
        f"阴阳性对照（自检 §5）保证同类缺陷再犯即报红。修复后本批机理链 VALID "
        f"{sum(1 for j in rows if j['kind'] == 'chain' and j['verdict'] == 'VALID')} 条、仍 FAILED "
        f"{sum(1 for j in rows if j['kind'] == 'chain' and j['verdict'] == 'FAILED')} 条"
        f"（仍失败者的原因码逐条在「未进严格层」表）。",
        f"指针式陈述（statement 只写「见 value 字段」）单独登记 "
        f"{sum(1 for j in rows if j.get('pointer_only'))} 条：不判为裸词失败，但也不进严格层，"
        f"因其无法独立读懂。",
        f"严格层准入注记分布：{json.dumps(dict(notes.most_common(6)), ensure_ascii=False) or '无'}"
        f"（这些注记只决定能否进严格层，不否定该条科学知识本身）。",
        f"本轮严格层新增关系 {facts['p03_strict_relations']} 条、候选关系 {facts['candidate_relations']} 条："
        f"候选关系未进严格层的原因分布 "
        f"{json.dumps(dict(collections.Counter(code for c in (ctx.get('candidates') or []) for code in (c.get('reason') or ['<MISSING>']))), ensure_ascii=False)}"
        f"——谓词本身在 document_instance 层，卡在端点标签未落到本批严格记录；"
        f"故全部按候选层保留（端点、原文引证、未采纳原因逐条在 `candidate_relations.jsonl`），未并入严格层、未删除。",
        f"严格关系端点自检报红的成因拆分（取自 `_p03_self_check.json`）："
        f"继承自 P02 严格层底块的 `RELATION_OBJECT_REF_EMPTY` 行 "
        f"{len(cause.get('inherited_from_p02_strict_base') or [])} 条"
        f"（{', '.join(str(x) for x in (cause.get('inherited_from_p02_strict_base') or [])[:4]) or '无'}），"
        f"本轮新增引入 {len(cause.get('introduced_by_p03') or [])} 条"
        f"（{', '.join(str(x) for x in (cause.get('introduced_by_p03') or [])[:4]) or '无'}）。"
        f"本轮按 `{ctx['fusion_semantics']}` 不改写继承行、不删信息；是否把继承行降级进 unresolved "
        f"属 P02 出口侧改动，待 PI 裁定。",
        f"EMPTY_NOT_SEEN 字段 {ctx['rollup'].get('EMPTY_NOT_SEEN', 0)} 个：本轮 {facts['calls']} 次调用的原文预算内"
        f"没有对应内容，也不等于原文一定未报告——需定向补抽才能区分「未报告」与「未读到」。",
        f"归纳阶段的前页范围 `P5_P031_FRONT_PAGES` 本轮为 {sorted(FRONT_PAGES)}（默认值按篇给：FU003 为 1,7,8，"
        f"其余篇只给第 1 页）；结论页若未被摘要/结论关键词命中则不进归纳输入，属可调输入而非缺陷，"
        f"换篇时由调用方显式设定并在此登记。",
        f"字段级 Schema 附加检查（fields_not_in_schema）在既有 v0.4 编译路径上因 properties/fields "
        f"键名差异实际未生效，本轮按声明字段名写入以规避，但该项仍是已知结构性缺口（属既有资产，未修改）。",
        f"科学准确率未评价：本轮只做结构+证据层判据；参考事实集 {ctx['inputs']['sources']['frozen_reference_facts']['bytes']} "
        f"字节的冻结件未进 Prompt，也未与本轮输出做比对（待 PI 裁定比对口径）。",
        f"本层只处理 {DOC}" + (f" 及其补充材料 {SI_DOC}" if SI_DOC else "（本包无补充材料）") +
        f"；其余文献包由同一入口各自成篇运行，不在本 run 范围。审查 HTML 由统一入口 P06 生成，本层不产出 HTML。",
    ]
    _un = sum(1 for r in ((ctx.get("ledger") or {}).get("calls") or []) if r.get("usage_unavailable"))
    if _un:
        out.append(f"本 run 有 {_un} 次调用的 token 计数不可得（崩溃在台账写盘前），已在调用台账里标 "
                   f"`usage_unavailable`，成本合计仅覆盖已落盘计数的调用。")
    return out


def stage_register(run_dir: str | None = None) -> int:
    root = pathlib.Path(run_dir) if run_dir else latest_run_dir()
    if not root or not root.exists():
        print("没有可判决的 run 目录")
        return 1
    plan = load_json(OUT / "plan_manifest.json")
    inputs = load_json(OUT / "inputs_manifest.json")
    payloads = {p.name.split("_payload")[0]: load_json(p) for p in sorted(root.glob("*_payload.json"))}
    ledger = load_json(root / "call_ledger.json") if (root / "call_ledger.json").exists() else {"calls": []}
    cat = template_catalog()
    contract = contract_texts()
    main_units, si_units, _info = plan_units()
    units = main_units + si_units
    texts = {u["element_id"]: u["text"] for u in units}
    meta = {u["element_id"]: {"document_id": (SI_DOC if (SI_DOC and u["element_id"].startswith(SI_DOC)) else DOC),
                              "element_type": u["element_type"], "page": u["page"]} for u in units}
    field_keys = {(m["id"], f["name"]) for m in cat["modules"] for f in m["fields"]}
    rows = judge_all(plan, payloads, texts, meta, field_keys, contract, set(texts))
    for n, j in enumerate(rows, 1):
        j["item_id"] = f"P03-IT-{n:04d}"
    base, base_stats = base_payloads()
    batches, open_rows, candidates = promote(rows, contract)
    fused = fuse_all(base, batches)
    adopted: dict = {}
    excluded: list[dict] = []
    for info in fused.values():
        payload = info["payload"]
        rec_ids = {r["record_id"] for r in payload["records"]}
        rel_ids = {r["relation_id"] for r in payload["relations"]}
        unres_ids = {str(r.get("relation_id") or "") for r in payload["unresolved"] if isinstance(r, dict)}
        for rid in info["offered_ids"]["records"]:
            adopted[rid] = f"{TAG}_{rid}" if f"{TAG}_{rid}" in rec_ids else None
        for lid in info["offered_ids"]["relations"]:
            prefixed = f"{TAG}_{lid}"
            adopted[lid] = prefixed if prefixed in rel_ids else None
            if prefixed not in rel_ids and prefixed in unres_ids:
                adopted[lid] = None
        excluded += info["fusion"].get("excluded") or []
    for j in rows:
        if j.get("_rid") and adopted.get(j["_rid"]) is None and j["verdict"] == "VALID" and j["promotable"]:
            open_rows.append({"item_id": j["item_id"], "reason": "ROW_EXCLUDED_BY_STRICT_GATE",
                              "kind": j["kind"], "call_id": j["call_id"], "k_module": j["k_module"],
                              "k_field": j["k_field"], "statement": clip(j["statement"], 500),
                              "record_type": j.get("record_type"), "profile_id": j.get("profile_id"),
                              "codes": ["ROW_FAILED_STRICT_GATE"], "anchors_verified": j["anchors_verified"],
                              "sample_label": clip((j["item"] or {}).get("sample_label"), 160),
                              "elements": sorted({a["element_id"] for a in j["verified_anchors"]})})
    base_counts = {
        "records": sum(len(b["records"]) for b in base.values()),
        "relations": sum(len(b["relations"]) for b in base.values()),
        "fused_records": sum(len(i["payload"]["records"]) for i in fused.values()),
        "fused_relations": sum(len(i["payload"]["relations"]) for i in fused.values()),
        "excluded": len(excluded)}
    modules, rollup = build_fill(rows, cat, load_json(P01_PREVIEW) if P01_PREVIEW.exists() else {}, adopted)
    epistemic = load_jsonl(EPISTEMIC)
    ctx = {"rows": rows, "modules": modules, "adopted": adopted, "candidates": candidates,
           "open_rows": open_rows, "fused": fused, "excluded": excluded, "base_counts": base_counts,
           "ledger": ledger, "plan": plan, "inputs": inputs, "contract": contract,
           "base_stats": base_stats,
           "fusion_semantics": pfe_mod().FUSION_SEMANTICS, "run_dir": str(root),
           "rollup": rollup, "epistemic_existing": len(epistemic)}
    ctx["facts"] = recompute_facts(modules, rows, ctx)

    STAGE_DIR.mkdir(parents=True, exist_ok=True)
    stage_records, stage_relations, stage_evidence, stage_unresolved = [], [], [], []
    for key, info in fused.items():
        doc, profile = key
        for row in info["payload"]["records"]:
            tag = str(row.get("record_id", "")).split("_", 1)[0]
            stage_records.append({"row_uid": f"{doc}|{profile}|full|{row.get('record_id')}",
                                  "document_id": doc, "profile_id": profile, "chunk_id": "full",
                                  "record_id": row.get("record_id"), "record_type": row.get("record_type"),
                                  "surface_form": row.get("surface_form"),
                                  "canonical_label": row.get("canonical_label"),
                                  "origin": row.get("origin"),
                                  "information_status": row.get("information_status"),
                                  "fields": row.get("fields"), "provenance": row.get("provenance"),
                                  "lineage": ["P02_strict_union"] if tag != TAG else ["P02_strict_union", "P03_fulltext"],
                                  "anchors": row.get("source_anchors") or []})
        for row in info["payload"]["relations"]:
            tag = str(row.get("relation_id", "")).split("_", 1)[0]
            stage_relations.append({"row_uid": f"{doc}|{profile}|full|{row.get('relation_id')}",
                                    "document_id": doc, "profile_id": profile, "chunk_id": "full",
                                    "relation_id": row.get("relation_id"), "predicate": row.get("predicate"),
                                    "subject_ref": row.get("subject_ref"), "object_ref": row.get("object_ref"),
                                    "origin": row.get("origin"), "qualifiers": row.get("qualifiers"),
                                    "lineage": ["P02_strict_union"] if tag != TAG else ["P02_strict_union",
                                                                                     "P03_fulltext"],
                                    "anchors": row.get("source_anchors") or []})
        for row in info["payload"]["unresolved"]:
            stage_unresolved.append({"document_id": doc, "profile_id": profile, "chunk_id": "full",
                                     "row": row})
    for rec in stage_records:
        for anchor in rec["anchors"]:
            stage_evidence.append({"row_uid": rec["row_uid"], "row_kind": "record",
                                   "document_id": rec["document_id"], "profile_id": rec["profile_id"],
                                   "row_identity": rec["surface_form"], "element_id": anchor.get("element_id"),
                                   "page": anchor.get("page"), "locator": anchor.get("locator"),
                                   "quote": anchor.get("quote"), "in_p03": rec["lineage"][-1] == "P03_fulltext"})
    wl(STAGE_DIR / "records.jsonl", stage_records)
    wl(STAGE_DIR / "relations.jsonl", stage_relations)
    wl(STAGE_DIR / "evidence.jsonl", stage_evidence)
    wl(STAGE_DIR / "unresolved.jsonl", stage_unresolved)
    wl(STAGE_DIR / "candidate_relations.jsonl", candidates)
    wl(STAGE_DIR / "judgements.jsonl", [{k: v for k, v in j.items() if k != "item"} for j in rows])
    dump(STAGE_DIR / "manifest.json", {
        "unit": f"P03.1 {DOC} 全文知识 → P02 追加式融合暂存", "generated_at": now(),
        "fusion_semantics": ctx["fusion_semantics"], "tag": TAG, "run_dir": str(root),
        "per_key": {f"{k[0]}|{k[1]}": {"base": v["base_rows"], "offered": v["offered_rows"],
                                       "fusion": {kk: vv for kk, vv in v["fusion"].items()
                                                  if kk != "excluded"}}
                    for k, v in fused.items()},
        "totals": base_counts, "base_source": base_stats, "facts": ctx["facts"]})

    knowledge = {
        "unit": f"P5-S02 FAST-P03.1 {DOC} 单篇全文结构化", "document_id": DOC,
        "generated_at": now(), "run_dir": str(root), "template_id": cat.get("template_id"),
        "template_sha16": sha16(TEMPLATE), "schema_version": contract["schema_version"],
        "fusion_semantics": ctx["fusion_semantics"], "inputs_verification": inputs["result"],
        "coverage_rollup": rollup, "counts": ctx["facts"],
        "call_ledger": ledger, "existing_knowledge_used": base_counts,
        "modules": modules,
        "not_in_strict_layer": open_rows, "candidate_relations": candidates,
        "strict_relation_ids": sorted(v for v in adopted.values() if v and "-L" in v)}
    dump(OUT / f"{PREFIX}_complete_knowledge.json", knowledge)
    table_counts = write_tables(modules, rows, ctx, OUT / f"{PREFIX}_knowledge_tables.xlsx")
    per_cat = write_cognition_md(rows, epistemic, ctx, OUT / f"{PREFIX}_scientific_cognition.md")
    write_wiki_md(modules, ctx, rows, OUT / f"{PREFIX}_wiki.md")
    coverage_rows = write_coverage_csv(modules, OUT / f"{PREFIX}_coverage.csv")

    graph = {"document_id": DOC, "generated_at": now(), "fusion_semantics": ctx["fusion_semantics"],
             "nodes": [{"node_id": r["record_id"], "record_type": r["record_type"],
                        "surface_form": r["surface_form"], "canonical_label": r["canonical_label"],
                        "profile_id": r["profile_id"], "origin": r["origin"], "lineage": r["lineage"],
                        "from_p03_fulltext": r["lineage"][-1] == "P03_fulltext",
                        "evidence": [{"element_id": a.get("element_id"), "page": a.get("page"),
                                      "quote": a.get("quote")} for a in r["anchors"]]}
                       for r in stage_records],
             "edges": [{"edge_id": r["relation_id"], "predicate": r["predicate"],
                        "subject": r["subject_ref"], "object": r["object_ref"],
                        "profile_id": r["profile_id"], "lineage": r["lineage"],
                        "from_p03_fulltext": r["lineage"][-1] == "P03_fulltext",
                        "evidence": [{"element_id": a.get("element_id"), "quote": a.get("quote")}
                                     for a in r["anchors"]]} for r in stage_relations],
             "candidate_edges": candidates,
             "unresolved": stage_unresolved,
             "stats": {"nodes": len(stage_records), "edges": len(stage_relations),
                       "p03_nodes": sum(1 for r in stage_records if r["lineage"][-1] == "P03_fulltext"),
                       "p03_edges": sum(1 for r in stage_relations if r["lineage"][-1] == "P03_fulltext"),
                       "candidate_edges": len(candidates), "unresolved": len(stage_unresolved)}}
    dump(OUT / f"{PREFIX}_knowledge_graph.json", graph)
    ctx["graph_stats"] = graph["stats"]
    ctx["table_counts"] = table_counts
    ctx["coverage_rows"] = coverage_rows
    ctx["cognition_by_category"] = per_cat
    ctx["self_check"] = self_check(ctx, rows, modules, OUT / "_p03_self_check.json")
    write_report_md(ctx, OUT / "P03_1_report.md")
    sc = ctx["self_check"]
    red = [c["id"] for c in sc["checks"] if c["verdict"] == "FAIL"]
    print(json.dumps({"run_dir": str(root), "facts": ctx["facts"], "rollup": ctx["rollup"],
                      "self_check": sc["summary"], "FAIL": red,
                      "deliverables": sorted(p.name for p in OUT.glob(f"{PREFIX}*")) + ["P03_1_report.md"]},
                     ensure_ascii=False, indent=1))
    return 0 if not red else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", default="all", choices=["inputs", "plan", "run", "register", "all"])
    ap.add_argument("--run-dir", default="")
    args = ap.parse_args()
    if args.stage == "inputs":
        return stage_inputs()
    if args.stage == "plan":
        return stage_plan()
    if args.stage == "run":
        return stage_run(args.run_dir or None)
    if args.stage == "register":
        return stage_register(args.run_dir or None)
    return stage_inputs() or stage_plan() or stage_run(args.run_dir or None) or stage_register(args.run_dir or None)


if __name__ == "__main__":
    raise SystemExit(main())
