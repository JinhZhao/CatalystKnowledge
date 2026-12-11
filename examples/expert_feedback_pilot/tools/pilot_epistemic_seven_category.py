"""P5-S02.7 FAST-T02：FU003 七类科研认知知识的「一个逻辑任务」真实抽取。

为什么单独写这个工具而不是复用 mechanism_argument_and_evidence 档案：那条通道按 v0.4 的 Record Type
发问，而七类里有两类（Research Contribution / Future Direction）在 Schema 中没有对应类型，
所以整档案重跑既拿不到缺失类别，又会把 FU003 的实验型知识重新抽一遍（PI 明令禁止）。
本工具只做一件事：把七类放进同一次任务的同一段指令里，按原文长度组织调用，只覆盖摘要/引言/结果与讨论/
结论/相关方法/图表说明，并把已有的 2 条 Scientific Claim 作为「已登记、勿重复」输入。

三条硬规矩写进判决而不是写在提示里：
  * 证据引文必须逐字落在本次真正发给模型的那个 element 文本里（防幻觉补全）；
  * statement 必须是完整科学陈述：孤立术语/物质名/技术名不配计入有效认知知识；
  * 每类必须给出三态 information_status：NOT_REPORTED / NOT_EXTRACTED / NOT_ASSESSED，不得把没抽到写成没有。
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
from datetime import datetime, timezone

SCRIPT = pathlib.Path(__file__).resolve()
TOOLS = SCRIPT.parent
PILOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import pilot_epistemic_extraction as pee  # noqa: E402  复用抬凭据/配置副本，不重写一套
import pilot_epistemic_knowledge as pek  # noqa: E402  复用七类定义、章节判定与逐字核对
import pilot_llm_workflow as plw  # noqa: E402

# 默认值 = 历史行为（FU003 + output_s027）；通用单篇工作流用进程级环境变量换文献，不改代码。
DOC = os.environ.get("P5_SEVEN_DOC") or "FU003"
OUT = PILOT / "output_s027"
KROOT = pathlib.Path(os.environ.get("P5_KNOWLEDGE_ROOT") or OUT)
DEST = pathlib.Path(os.environ.get("P5_SEVEN_OUT") or OUT / "epistemic_seven")
IR_DIR = pathlib.Path(os.environ.get("P5_IR_DIR") or (PILOT / "output" / "document_ir"))
pek.IR_DIR = IR_DIR  # 让 section_index 与 ir_elements 读同一份 IR，避免章节定位与证据文本分属两批
STARTED = time.perf_counter()
SECTIONS = ("摘要", "引言", "结果与讨论", "结论", "方法与实验", "图表及图注")
METHOD_KEEP_MARKERS = True  # 相关方法：只带上含认知信号的段落，避免把配方全文塞进付费调用
NO_TYPE_CATEGORIES = ("Research Contribution", "Future Direction")
# 只有人工确认过的文献才在 prompt 里附主题描述；其余只报编号，不把别的文献的主题当先验。
DOC_HINTS = {"FU003": "Ni-Pd/CeO2 self-healing catalyst paper"}


def cfg_s027() -> dict:
    cfg = json.loads(json.dumps(plw.config()))  # pilot_config.yaml 只读，只改进程内副本
    cfg["output_dir"] = "output_s027"
    cfg["llm"]["max_tokens"] = int(os.environ.get("P5_LLM_MAX_TOKENS") or 48000)
    return cfg


def ir_elements() -> list[dict]:
    ir = json.loads((IR_DIR / f"{DOC}_document_ir.json").read_text(encoding="utf-8"))
    return sorted(ir.get("elements") or [], key=lambda e: pek.element_order(str(e.get("element_id"))))


def marker_hits(text: str) -> list[str]:
    low = (text or "").lower()
    return [cat for cat, marks in pek.CATEGORY_MARKERS.items() if any(m in low for m in marks)]


def scope_elements() -> tuple[list[dict], dict]:
    """按 PI §3.3 的取材范围挑段落，并记录被排除的方法段落及理由（可复核，不静默删）。"""
    sec_map, _heads = pek.section_index(DOC)
    keep, dropped = [], collections.Counter()
    for e in ir_elements():
        eid = str(e.get("element_id"))
        text = str(e.get("text") or "").strip()
        section = sec_map.get(eid, "未定位")
        if not text or len(text) < 20:
            dropped["短元素或空"] += 1
            continue
        if section == "参考文献" or section == "补充材料":
            dropped[f"章节排除:{section}"] += 1
            continue
        if section == "方法与实验" and METHOD_KEEP_MARKERS and not marker_hits(text):
            dropped["方法与实验:无认知信号"] += 1
            continue
        if section not in SECTIONS:
            dropped[f"章节排除:{section}"] += 1
            continue
        keep.append({"element_id": eid, "section": section, "text": text,
                     "element_type": e.get("element_type"), "categories_hint": marker_hits(text)})
    return keep, dict(dropped)


def pack(units: list[dict], max_chars: int) -> list[list[dict]]:
    """按长度装箱：一次调用装尽可能多的连续段落，但绝不按类别拆调用。"""
    groups: list[list[dict]] = []
    cur, size = [], 0
    for u in units:
        add = len(u["text"]) + 40
        if cur and size + add > max_chars:
            groups.append(cur)
            cur, size = [], 0
        cur.append(u)
        size += add
    if cur:
        groups.append(cur)
    return groups


CATEGORY_DEF = {
    "Scientific Claim": "作者明确主张/结论（含被证据支持的判断）。",
    "Mechanistic Explanation": "解释为什么发生、机理链条或因果归因。",
    "Scientific Hypothesis": "作者提出的假设、推测或待验证解释。",
    "Research Contribution": "本工作的创新点与贡献（相对已有工作的新增能力）。",
    "Research Limitation": "本研究自身的局限（不是领域通用局限）。",
    "Research Gap": "文献中尚未解决、尚未报道的研究空白。",
    "Future Direction": "作者提出的未来研究方向。",
}

INSTRUCTION = """TASK: Extract the author's epistemic (knowledge-attitude) content from the supplied
evidence of ONE document, covering ALL SEVEN categories in this single task:
""" + "\n".join(f"  {i+1}. {c} -- {CATEGORY_DEF[c]}" for i, c in enumerate(pek.CATEGORIES)) + """

Rules you must follow:
* Return only what the authors actually wrote in the supplied evidence. Do not use outside knowledge.
* evidence_quote MUST be copied verbatim from ONE supplied element, and evidence_element_id must be
  that element's id. If you cannot quote it, drop the item.
* statement must be a COMPLETE scientific statement (subject + what is claimed/explained/limited),
  not an isolated term, material name, technique name, or number.
* source_type: AUTHOR_STATED (the authors' own words) | CITED_EXTERNAL (attributed to other work,
  e.g. "previous studies showed") | SYSTEM_INFERRED (only if you must infer; use sparingly).
* author_certainty: CERTAIN (assertive) | HEDGED (may/suggest/likely/possibly) | CONTESTED (disagreement).
* scope: the conditions/materials/reaction the statement applies to. Research Limitation must say whether
  it limits THIS study (THIS_STUDY) or the FIELD in general (DOMAIN) in scope_basis.
* Do not duplicate the items listed under ALREADY REGISTERED.
* For every category you processed, add one line to category_report with status REPORTED (items found)
  or NOT_REPORTED (you checked this evidence and the authors did not state it). Never invent items.

Output strict JSON:
{"epistemic_items":[{"category":"...","statement":"...","subject":"...","source_type":"...",
  "author_certainty":"...","scope":"...","scope_basis":"...","statement_is_complete":true,
  "evidence_element_id":"...","evidence_quote":"...","related_sample_or_measurement":"..."}],
 "category_report":[{"category":"...","status":"REPORTED|NOT_REPORTED","note":"..."}]}
"""


def build_messages(units: list[dict], existing: list[dict]) -> list:
    ev = "\n\n".join(f"[{u['element_id']}] ({u['section']}) {u['text']}" for u in units)
    already = "\n".join(f"- {r['category']}: {r['statement']}" for r in existing) or "- (none)"
    hint = DOC_HINTS.get(DOC)
    head = f"DOCUMENT: {DOC}" + (f" ({hint})." if hint else ".")
    return [plw.ChatMessage("system", INSTRUCTION),
            plw.ChatMessage("user",
                            f"{head}\n\n"
                            f"ALREADY REGISTERED (do not duplicate):\n{already}\n\n"
                            f"SUPPLIED EVIDENCE ({len(units)} elements):\n{ev}\n")]


VERB_RE = re.compile(r"\b(is|are|was|were|be|been|enable\w*|prevent\w*|result\w*|show\w*|demonstrat\w*|"
                     r"suggest\w*|propose\w*|attribut\w*|arise\w*|due|may|might|can|could|should|limit\w*|"
                     r"remain\w*|stem\w*|originat\w*|provid\w*|lead\w*|giv\w*|caus\w*|maintain\w*|"
                     r"achiev\w*|exhibit\w*|requir\w*|involve\w*|report\w*|find\w*|establish\w*|"
                     r"confirm\w*|observ\w*|develop\w*|exceed\w*|outperform\w*|surpass\w*)\b", re.I)


MORPH_RE = re.compile(r"\b[a-z]{4,}(ed|ing|ies)\b", re.I)


def statement_verdict(item: dict) -> tuple[bool, str]:
    """有效认知知识 = 完整陈述。孤立术语/物质名/技术名靠「词数 + 短而不许自称完整」拦下。

    谓词判定用两级证据：词表命中或英语动词词形变化（-ed/-ing/-ies）。两者都没命中但模型自称
    完整时按 SELF_MARK_ONLY 放行并单独计数——词表是开放集合，缺一个动词不该把科学陈述丢掉。
    """
    raw = re.sub(r"\s+", " ", str(item.get("statement") or "").strip())
    words = re.findall(r"[A-Za-z0-9%°·\-]+", raw)
    if not raw:
        return False, "EMPTY_STATEMENT"
    if len(words) < 5:
        return False, "TOO_FEW_WORDS"
    if len(words) <= 6 and not item.get("statement_is_complete"):
        return False, "SHORT_WITHOUT_SELF_MARK"
    marked = bool(VERB_RE.search(raw)) or bool(MORPH_RE.search(raw))
    if not marked and not item.get("statement_is_complete"):
        return False, "NO_PREDICATE_MARKER"
    return True, "MARKER_PRESENT" if marked else "SELF_MARK_ONLY"


def verbatim_key(s) -> str:
    """连字映射 + 去空白 + 去连字符合一：PDF 断词（spe-\\ncies）与 ﬁ/ﬂ 字形差异不是证据不成立。

    只用于「能不能对上」；落盘的 evidence_quote 仍是模型给出的原文字节。
    """
    text = str(s or "").lower()
    for ch, rep in pek.LIGATURES.items():
        text = text.replace(ch, rep)
    return "".join(c for c in text if not c.isspace() and c not in "-–—\u00ad")


def quote_verbatim(quote: str, sent_text: str) -> bool:
    """逐字核对在被发送的那段原文上，而不是整篇 IR 上：段落都不同就等于证据不成立。"""
    a, b = verbatim_key(quote), verbatim_key(sent_text)
    return bool(a) and a in b


def statement_verdict_legacy(item: dict) -> tuple[bool, str]:
    """修尺子前的谓词判据（词表命中才算，短陈述不给自称完整的出路）。

    不参与准入，只用于在已落盘的 payload 上重放，量化旧口径会误拒多少条完整陈述。
    """
    raw = re.sub(r"\s+", " ", str(item.get("statement") or "").strip())
    words = re.findall(r"[A-Za-z0-9%°·\-]+", raw)
    if not raw:
        return False, "EMPTY_STATEMENT"
    if len(words) < 5:
        return False, "TOO_FEW_WORDS"
    if not VERB_RE.search(raw):
        return False, "NO_PREDICATE_MARKER"
    if len(words) <= 6 and not item.get("statement_is_complete"):
        return False, "SHORT_WITHOUT_SELF_MARK"
    return True, "MARKER_PRESENT"


def quote_verbatim_legacy(quote: str, sent_text: str) -> bool:
    """修尺子前的逐字判据（单侧连字映射、保留连字符）。同样只用于重放对照。"""
    a = "".join(str(quote).split()).lower()
    b = "".join(str(sent_text).split()).lower()
    for ch, rep in pek.LIGATURES.items():
        a = a.replace(ch, rep)
    return bool(a) and a in b


def norm_key(s) -> str:
    return "".join(pek.norm_present(str(s or ""))[0].split()).lower()


def link(rows: list[dict], entities: list[dict], facts: list[dict], records: list[dict] | None = None) -> dict:
    """把每条认知知识关联到已登记的科学实体与实验记录（按归一化字面包含，不做猜测性合并）。

    长度 <4 的字面（如 "Pd"）会大面积误连，因此不入索引；被跳过的短名如实计数。
    融合层事实的 entity_surface 多为空，所以另以出口 records 的字面建第二层索引，两者都留可回溯 id。
    """
    ent_idx, fact_idx, rec_idx, skipped_short = [], [], [], 0

    def add(idx, key, row):
        nonlocal skipped_short
        if len(key) >= 4:
            idx.append((key, row))
        else:
            skipped_short += 1

    for e in entities:
        add(ent_idx, norm_key(e.get("surface_form")), e)
    for f in facts:
        add(fact_idx, norm_key(f.get("entity_surface")), f)
    for r in records or []:
        for field in ("surface_form", "canonical_label"):
            add(rec_idx, norm_key(r.get(field)), r)

    stats = collections.Counter()
    for row in rows:
        blob = norm_key(f"{row.get('statement')} {row.get('evidence_quote')}")
        row["linked_entities"] = [{"entity_id": e.get("entity_id"), "surface_form": e.get("surface_form"),
                                   "role_class": e.get("role_class"),
                                   "basis": "NAME_MENTION_IN_STATEMENT_OR_EVIDENCE"}
                                  for k, e in ent_idx if k in blob]
        row["linked_facts"] = [{"fact_id": f.get("fact_id"), "entity_surface": f.get("entity_surface"),
                                "property_key": f.get("property_key"),
                                "basis": "NAME_MENTION_IN_STATEMENT_OR_EVIDENCE"}
                               for k, f in fact_idx if k in blob]
        seen_uid = {x.get("fact_id") for x in row["linked_facts"]}
        for k, r in rec_idx:
            if k in blob and r.get("row_uid") not in seen_uid:
                seen_uid.add(r.get("row_uid"))
                row["linked_facts"].append({"row_uid": r.get("row_uid"), "record_type": r.get("record_type"),
                                            "surface_form": r.get("surface_form"),
                                            "basis": "NAME_MENTION_IN_STATEMENT_OR_EVIDENCE"})
        stats["with_entity"] += bool(row["linked_entities"])
        stats["with_fact"] += bool(row["linked_facts"])
    stats["short_names_excluded_from_index"] = skipped_short
    stats["entity_index_size"] = len(ent_idx)
    stats["fact_index_size"] = len(fact_idx)
    stats["record_index_size"] = len(rec_idx)
    return dict(stats)


def load_existing() -> tuple[list[dict], dict]:
    """复用认知通道在该文献（DOC）上已登记的条目：既当「勿重复」输入，也单独复判其陈述完整性。"""
    rows = [r for r in pek.read_jsonl(KROOT / "epistemic" / "epistemic_knowledge.jsonl")
            if r.get("document_id") == DOC]
    signal = {r.get("category"): r for r in pek.read_jsonl(KROOT / "epistemic" / "epistemic_source_signal.jsonl")
              if r.get("document_id") == DOC}
    return rows, signal


def scoped_groups() -> tuple[list[dict], dict, list[list[dict]]]:
    keep, dropped = scope_elements()
    max_chars = int(cfg_s027()["llm"].get("max_context_chars_per_call", 14000))
    return keep, dropped, pack(keep, max_chars)


# ---------------------------------------------------------------- stage: plan（0 次 LLM）
def stage_plan() -> int:
    keep, dropped, groups = scoped_groups()
    existing, signal = load_existing()
    cfg = cfg_s027()
    seen, dup = set(), []
    for g in groups:
        for u in g:
            if u["element_id"] in seen:
                dup.append(u["element_id"])
            seen.add(u["element_id"])
    planned = []
    for i, g in enumerate(groups, 1):
        planned.append({"call_id": f"SEV-{i:02d}",
                        "element_ids": [u["element_id"] for u in g],
                        "element_count": len(g),
                        "context_chars": sum(len(u["text"]) + 40 for u in g),
                        "sections": sorted({u["section"] for u in g}),
                        "category_signals_in_chunk": {c: n for c, n in
                                                      collections.Counter(
                                                          c for u in g for c in u["categories_hint"]).most_common()}})
    manifest = {
        "stage": "plan", "document_id": DOC, "generated_at": datetime.now(timezone.utc).isoformat(),
        "section_scope": list(SECTIONS),
        "method_section_policy": "只带上含七类认知信号的方法段落（PI §3.3「相关方法」），排除项逐个计数登记",
        "elements_in_ir": len(ir_elements()),
        "elements_in_scope": len(keep),
        "scope_chars": sum(len(u["text"]) for u in keep),
        "dropped_elements_by_reason": dropped,
        "planned_calls": len(groups),
        "calls": planned,
        "max_context_chars_per_call": cfg["llm"]["max_context_chars_per_call"],
        "llm_params": {"model_env": cfg["llm"]["model_env"], "default_model": cfg["llm"]["default_model"],
                       "api_base_env": cfg["llm"]["api_base_env"],
                       "api_base_default": cfg["llm"]["default_api_base"],
                       "temperature": cfg["llm"]["temperature"], "max_tokens": cfg["llm"]["max_tokens"],
                       "request_timeout_seconds": cfg["llm"]["request_timeout_seconds"],
                       "credential": "LLM_API_KEY 由会话内抬取，不落盘不打印"},
        "no_category_splitting": "七类在同一次任务指令里，调用只按原文长度装箱，不按类别拆",
        "reuse_baseline": {
            "existing_items_from_s026_epistemic_channel": [
                {"knowledge_id": r.get("knowledge_id"), "category": r.get("category"),
                 "statement": (r.get("statement") or "")[:160],
                 "statement_recheck_valid": statement_verdict(r)[0],
                 "evidence_element_ids": [a.get("element_id") for a in (r.get("evidence") or [])][:5]}
                for r in existing],
            "per_category_signal_scan": {
                c: {"status": (signal.get(c) or {}).get("status"),
                    "signal_elements": (signal.get(c) or {}).get("signal_element_count"),
                    "already_extracted": (signal.get(c) or {}).get("extracted_item_count")}
                for c in pek.CATEGORIES},
        },
        "self_checks": {"duplicate_element_ids_across_calls": dup,
                        "all_scope_elements_packaged": sorted(seen) == sorted(u["element_id"] for u in keep),
                        "empty_calls": [c["call_id"] for c in planned if not c["element_ids"]]},
        "llm_calls_made": 0,
    }
    DEST.mkdir(parents=True, exist_ok=True)
    path = DEST / "plan_manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"planned_calls": len(groups), "elements_in_scope": len(keep),
                     "scope_chars": manifest["scope_chars"], "self_checks": manifest["self_checks"],
                     "reuse": {c: v["status"] for c, v in manifest["reuse_baseline"]["per_category_signal_scan"].items()},
                     "plan_manifest": str(path)}, ensure_ascii=False, indent=2))
    sc = manifest["self_checks"]
    bad = [k for k, v in sc.items() if k != "all_scope_elements_packaged" and v]
    if sc["all_scope_elements_packaged"] is not True:
        bad.append("all_scope_elements_packaged")
    return 1 if bad else 0


# ---------------------------------------------------------------- stage: run（真实调用）
def parse_content(text: str) -> tuple[dict | None, str | None]:
    try:
        return json.loads(text), None
    except Exception:
        pass
    s, e = (text or "").find("{"), (text or "").rfind("}")
    if 0 <= s < e:
        try:
            return json.loads(text[s:e + 1]), "REPAIRED_OUTER_BRACES"
        except Exception as exc:
            return None, f"JSON_PARSE_FAILED:{type(exc).__name__}"
    return None, "NO_JSON_OBJECT"


def stage_run(run_dir: str | None = None) -> int:
    plan_path = DEST / "plan_manifest.json"
    if not plan_path.exists():
        if stage_plan():
            print("plan 自检未过，停止发真实调用")
            return 1
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    key_info = pee.lift_credential()
    cfg = cfg_s027()
    print(f"[cred] {json.dumps(key_info, ensure_ascii=False)}", flush=True)
    probe = pee.stage_probe(cfg)
    print(f"[probe] {json.dumps(probe, ensure_ascii=False)}", flush=True)
    if not probe.get("reachable"):
        print("网关同栈探活失败：如实停止，不发正式调用，不降级为假数据")
        return 1

    keep, _dropped, _groups = scoped_groups()
    by_id = {u["element_id"]: u for u in keep}
    existing, _signal = load_existing()
    rid = run_dir or datetime.now(timezone.utc).strftime("run_%Y%m%dT%H%M%SZ")
    root = DEST / "runs" / rid
    root.mkdir(parents=True, exist_ok=True)
    service = plw.PilotLLMClient(
        model=os.environ.get(cfg["llm"]["model_env"], cfg["llm"]["default_model"]),
        api_base=os.environ.get(cfg["llm"]["api_base_env"], cfg["llm"]["default_api_base"]),
        api_key=os.environ["LLM_API_KEY"], temperature=cfg["llm"]["temperature"],
        max_tokens=cfg["llm"]["max_tokens"], timeout_seconds=cfg["llm"]["request_timeout_seconds"])

    ledger = []
    started_all = time.perf_counter()
    for spec in plan["calls"]:
        cid = spec["call_id"]
        units = [by_id[i] for i in spec["element_ids"] if i in by_id]
        missing = [i for i in spec["element_ids"] if i not in by_id]
        messages = build_messages(units, existing)
        blob = "\n".join(m.content for m in messages)
        row = {"call_id": cid, "element_ids": spec["element_ids"], "missing_units": missing,
               "request_chars": len(blob), "request_sha256_12": hashlib.sha256(blob.encode()).hexdigest()[:12],
               "started_at": datetime.now(timezone.utc).isoformat()}
        (root / f"{cid}_messages.txt").write_text(blob, encoding="utf-8")
        t0 = time.perf_counter()
        try:
            reply = service.chat(messages, response_format={"type": "json_object"})
            content = reply.content or ""
            row.update({"status": "OK", "finish_reason": reply.finish_reason,
                        "usage": reply.usage, "response_chars": len(content),
                        "elapsed_seconds": round(time.perf_counter() - t0, 1)})
            (root / f"{cid}_raw.txt").write_text(pee.redact(content, os.environ["LLM_API_KEY"]),
                                                 encoding="utf-8")
            data, note = parse_content(content)
            row["parse_note"] = note
            if data is not None:
                (root / f"{cid}_payload.json").write_text(
                    json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            # 逐调用隔离：一次失败只标这一片，不带着猜测值往下走，也不重跑别的片。
            safe = str(exc).replace(os.environ["LLM_API_KEY"], "[REDACTED]")
            row.update({"status": "FAILED", "error_class": type(exc).__name__,
                        "error": safe[:400], "elapsed_seconds": round(time.perf_counter() - t0, 1),
                        "usage": getattr(exc, "response_usage", {}) or {},
                        "finish_reason": getattr(exc, "response_finish_reason", None)})
        ledger.append(row)
        (root / "call_ledger.json").write_text(
            json.dumps({"run_id": rid, "model": service.model, "llm_calls_made": len(ledger) + 1,
                        "wall_seconds": round(time.perf_counter() - started_all, 1),
                        "gateway_probe": probe, "credential": key_info, "calls": ledger},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[LLM] {cid} {row['status']} {row.get('response_chars')}chars "
              f"{row['elapsed_seconds']}s", flush=True)

    # 泄漏自检：真扫一遍落盘字节，而不是声明「已脱敏」。
    key = os.environ.get("LLM_API_KEY", "")
    leaked = [p.name for p in root.iterdir() if key and key in p.read_bytes().decode("utf-8", "replace")]
    summary = {"run_id": rid, "run_dir": str(root), "calls": len(ledger),
               "ok": sum(1 for r in ledger if r["status"] == "OK"),
               "failed": [r["call_id"] for r in ledger if r["status"] != "OK"],
               "unparsed": [r["call_id"] for r in ledger if r["status"] == "OK" and r.get("parse_note") == "NO_JSON_OBJECT"],
               "truncated": [r["call_id"] for r in ledger if r.get("finish_reason") == "length"],
               "prompt_tokens": sum((r.get("usage") or {}).get("prompt_tokens") or 0 for r in ledger),
               "completion_tokens": sum((r.get("usage") or {}).get("completion_tokens") or 0 for r in ledger),
               "llm_seconds": round(sum(r.get("elapsed_seconds") or 0 for r in ledger), 1),
               "credential_leak_scan_hits": leaked}
    (root / "run_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if leaked else 0


# ---------------------------------------------------------------- stage: register（离线判决）
def latest_run() -> pathlib.Path | None:
    dirs = sorted([p for p in (DEST / "runs").glob("run_*") if (p / "call_ledger.json").exists()]) \
        if (DEST / "runs").exists() else []
    return dirs[-1] if dirs else None


def stage_register(run_dir: str | None = None) -> int:
    root = DEST / "runs" / run_dir if run_dir else latest_run()
    if not root or not root.exists():
        print("没有可登记的 run 目录；先跑 plan/run")
        return 1
    plan = json.loads((DEST / "plan_manifest.json").read_text(encoding="utf-8"))
    ledger = json.loads((root / "call_ledger.json").read_text(encoding="utf-8"))
    prior_path = DEST / "epistemic_seven_manifest.json"
    prior = json.loads(prior_path.read_text(encoding="utf-8")) if prior_path.exists() else None
    keep, dropped = scope_elements()
    by_id = {u["element_id"]: u for u in keep}
    entities = [r for r in pek.read_jsonl(KROOT / "entities" / "unified_entities.jsonl")
                if r.get("document_id") == DOC]
    facts = [r for r in pek.read_jsonl(KROOT / "entities" / "science_facts.jsonl") if r.get("document_id") == DOC]
    exit_records = [r for r in pek.read_jsonl(KROOT / "final_knowledge" / "records.jsonl")
                    if r.get("document_id") == DOC]
    ir_text = {str(e.get("element_id")): str(e.get("text") or "") for e in ir_elements()}
    existing, signal = load_existing()

    items, rejects, per_call_cat, raw_items = [], [], {}, {}
    for row in ledger["calls"]:
        cid = row["call_id"]
        path = root / f"{cid}_payload.json"
        if row["status"] != "OK" or not path.exists():
            rejects.append({"item_id": f"{cid}-NONE", "category": None, "verdict": "CALL_NOT_AVAILABLE",
                            "detail": row.get("error") or row.get("parse_note"), "call_id": cid})
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        per_call_cat[cid] = {r.get("category"): r.get("status")
                             for r in payload.get("category_report") or [] if r.get("category")}
        for n, it in enumerate(payload.get("epistemic_items") or [], 1):
            cat = it.get("category")
            eid = str(it.get("evidence_element_id") or "")
            unit = by_id.get(eid)
            reasons = []
            if cat not in pek.CATEGORIES:
                reasons.append("UNKNOWN_CATEGORY")
            if not unit:
                reasons.append("EVIDENCE_ELEMENT_NOT_IN_SENT_SCOPE")
            elif not quote_verbatim(str(it.get("evidence_quote") or ""), unit["text"]):
                reasons.append("QUOTE_NOT_VERBATIM_IN_SENT_ELEMENT")
            ok, basis = statement_verdict(it)
            if not ok:
                reasons.append(basis)
            base = {"item_id": f"{cid}-{n:03d}", "category": cat, "statement": it.get("statement"),
                    "predicate_basis": basis if ok else None,
                    "subject": it.get("subject"), "source_type": it.get("source_type"),
                    "author_certainty": it.get("author_certainty"), "scope": it.get("scope"),
                    "scope_basis": it.get("scope_basis"),
                    "evidence_element_id": eid,
                    "evidence_section": (unit or {}).get("section"),
                    "evidence_quote": it.get("evidence_quote"),
                    "related_sample_or_measurement": it.get("related_sample_or_measurement"),
                    "call_id": cid, "document_id": DOC, "run_id": root.name}
            raw_items[base["item_id"]] = it
            if reasons:
                base["verdict"] = "REJECTED"
                base["reject_reasons"] = reasons
                rejects.append(base)
            else:
                base["verdict"] = "VALID"
                items.append(base)

    # 去重：同类别 + 归一化陈述同形只留一条，其余记 duplicate_of（不删信息）。
    seen, dedup = {}, []
    for it in sorted(items, key=lambda r: r["item_id"]):
        k = norm_key(f"{it['category']}|{it['statement']}")
        if k in seen:
            it["verdict"] = "DUPLICATE"
            it["duplicate_of"] = seen[k]["item_id"]
            rejects.append(it)
        else:
            seen[k] = it
            dedup.append(it)
    for it in dedup:
        k = norm_key(it["statement"])
        hit = next((r for r in existing if norm_key(r.get("statement") or "") == k), None)
        if hit:
            it["duplicate_of_existing"] = hit.get("knowledge_id")
    link_stats = link(dedup, entities, facts, exit_records)

    # 旧尺子重放：在同一批已落盘 payload 上复算修尺子前的判决，量化「误拒了多少条完整陈述/逐字引文」。
    legacy_stmt, legacy_quote = [], []
    for i in dedup:
        raw = raw_items.get(i["item_id"])
        if raw is None:
            continue
        ok_old, why = statement_verdict_legacy(raw)
        if not ok_old:
            legacy_stmt.append({"item_id": i["item_id"], "reason": why,
                                "statement": str(i.get("statement") or "")[:160]})
        unit = by_id.get(str(i.get("evidence_element_id") or "")) or {}
        if not quote_verbatim_legacy(str(i.get("evidence_quote") or ""), unit.get("text") or ""):
            legacy_quote.append(i["item_id"])
    legacy_replay = {
        "replayed_items": sum(1 for i in dedup if i["item_id"] in raw_items),
        "statement_would_reject": len(legacy_stmt),
        "statement_reject_reasons": dict(collections.Counter(x["reason"] for x in legacy_stmt)),
        "statement_reject_detail": legacy_stmt,
        "quote_would_reject": len(legacy_quote),
        "quote_reject_ids": legacy_quote,
    }

    # 尺子阴阳性对照：放宽连字/连字符后必须仍能拒掉伪造引文，否则逐字核对形同虚设。
    ruler_controls, control_problems = {}, []
    sample = next((i for i in dedup if i["item_id"] in raw_items), None)
    if sample:
        unit = by_id.get(str(sample["evidence_element_id"])) or {}
        src, q = str(unit.get("text") or ""), str(sample["evidence_quote"] or "")
        tampered = re.sub(r"\s+", " ", (q[:24] + " ZZZZQUOTEFABRICATION " + q[24:])).strip()
        hyphen_split = re.sub(r"([a-z])([a-z]{3,})", r"\1-\n\2", q, count=1)
        ruler_controls = {
            "item_id": sample["item_id"],
            "real_quote_passes": quote_verbatim(q, src),
            "tampered_quote_rejected": not quote_verbatim(tampered, src),
            "hyphen_linebreak_variant_passes": quote_verbatim(hyphen_split, src),
            "statement_ruler_control": {
                "full_sentence_passes": statement_verdict({"statement": q, "statement_is_complete": True})[0],
                "bare_term_rejected": statement_verdict({"statement": "CeO2",
                                                          "statement_is_complete": True})[0] is False,
                "short_unmarked_rejected": statement_verdict({"statement": "Pd Ni CeO2 catalyst",
                                                              "statement_is_complete": False})[0] is False,
            },
        }
        if not ruler_controls["tampered_quote_rejected"]:
            control_problems.append("逐字尺子对伪造引文放行，证据核对失效")
        if not all(ruler_controls["statement_ruler_control"].values()):
            control_problems.append("陈述完整性尺子对孤立术语/短陈述放行")

    for r in existing:
        ok, basis = statement_verdict(r)
        quote = next((a.get("quote") or a.get("text") for a in (r.get("evidence") or [])), None)
        anchor = next((a.get("element_id") for a in (r.get("evidence") or [])), None)
        dedup.append({"item_id": f"REUSE-{r.get('knowledge_id')}", "category": r.get("category"),
                      "statement": r.get("statement"), "subject": r.get("subject"),
                      "source_type": "AUTHOR_STATED", "author_certainty": r.get("author_certainty"),
                      "scope": r.get("scope"), "scope_basis": None,
                      "predicate_basis": basis if ok else None,
                      "evidence_element_id": anchor,
                      "evidence_section": r.get("source_section"),
                      "evidence_quote": quote,
                      "evidence_verbatim_in_ir": quote_verbatim(quote or "", ir_text.get(str(anchor or ""), "")),
                      "call_id": "REUSE", "document_id": DOC, "run_id": "s026_epistemic_channel",
                      "verdict": "REUSED", "provenance_basis": "REUSED_FROM_S026_EPISTEMIC_CHANNEL",
                      "statement_recheck": basis if ok else f"REJECTED:{basis}"})

    # 每类三态：REPORTED / NOT_REPORTED / NOT_EXTRACTED / NOT_ASSESSED，绝不把没抽到写成没有。
    cat_rows = []
    for cat in pek.CATEGORIES:
        valid = [i for i in dedup if i["category"] == cat and i["verdict"] in ("VALID", "REUSED")]
        reported_states = [per_call_cat.get(c, {}).get(cat) for c in per_call_cat]
        not_reported_clean = bool(reported_states) and all(
            s == "NOT_REPORTED" for s in reported_states) and not valid
        cat_rows.append({
            "category": cat,
            "valid_items": len(valid),
            "rejected_items": sum(1 for r in rejects if r.get("category") == cat),
            "reused_from_s026": sum(1 for i in valid if i["verdict"] == "REUSED"),
            "information_status": ("REPORTED" if valid else
                                   "NOT_REPORTED" if not_reported_clean else
                                   "NOT_EXTRACTED" if per_call_cat else "NOT_ASSESSED"),
            "status_basis": (f"{len(per_call_cat)}/{len(plan['calls'])} 调用成功并按类回报；"
                             + ("有有效条目" if valid else
                                "全部调用明确回报 NOT_REPORTED" if not_reported_clean else
                                "存在未成功或未回报的调用，不能判定原文没有" if per_call_cat else
                                "尚无真实调用产物")),
            "prior_scan_status": (signal.get(cat) or {}).get("status"),
            "prior_signal_elements": (signal.get(cat) or {}).get("signal_element_count"),
            "no_dedicated_schema_type": cat in NO_TYPE_CATEGORIES,
        })

    problems = []
    if [c for c in ledger["calls"] if c["status"] != "OK"]:
        problems.append("存在未成功的真实调用，登记结果不是全量证据")
    if any(r.get("missing_units") for r in ledger["calls"]):
        problems.append("有调用的计划 element 在取材集合里取不到文本")
    if sum(1 for c in cat_rows if c["information_status"] == "NOT_ASSESSED") > 0:
        problems.append("有类别完全没有被评估")
    problems.extend(control_problems)

    DEST.mkdir(parents=True, exist_ok=True)
    pek.write_jsonl(DEST / "epistemic_seven_items.jsonl", dedup)
    pek.write_jsonl(DEST / "epistemic_seven_rejected.jsonl", rejects)
    pek.write_jsonl(DEST / "epistemic_seven_category_status.jsonl", cat_rows)
    from_disk = len(pek.read_jsonl(DEST / "epistemic_seven_items.jsonl"))
    verbatim_miss = []
    for i in pek.read_jsonl(DEST / "epistemic_seven_items.jsonl"):
        if i.get("verdict") not in ("VALID", "REUSED"):
            continue
        anchor = str(i.get("evidence_element_id") or "")
        source = (((by_id.get(anchor) or {}).get("text")) if i.get("call_id") != "REUSE"
                  else ir_text.get(anchor, "")) or ""
        if not quote_verbatim(str(i.get("evidence_quote") or ""), str(source)):
            verbatim_miss.append(i.get("item_id"))
    if verbatim_miss:
        problems.append(f"落盘条目里有 {len(verbatim_miss)} 条引文在锚点原文上取不到逐字证据")
    manifest = {
        "stage": "register", "document_id": DOC, "run_id": root.name,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "wall_seconds": round(time.perf_counter() - STARTED, 2),
        "run_dir": str(root),
        "llm_calls_made": json.loads((root / "call_ledger.json").read_text(encoding="utf-8")).get("llm_calls_made"),
        "gateway_probe": ledger.get("gateway_probe"),
        "credential_handling": ledger.get("credential"),
        "scope": {"elements_in_scope": len(keep), "dropped_by_reason": dropped,
                  "sections": list(SECTIONS)},
        "items_total_on_disk": from_disk,
        "items_by_verdict": dict(collections.Counter(i["verdict"] for i in dedup)),
        "new_valid_items": sum(1 for i in dedup if i["verdict"] == "VALID"),
        "reused_items": sum(1 for i in dedup if i["verdict"] == "REUSED"),
        "rejected_total": len(rejects),
        "reject_reason_split": dict(collections.Counter(
            x for r in rejects for x in (r.get("reject_reasons") or [r.get("verdict")]))),
        "category_status": {c["category"]: c["information_status"] for c in cat_rows},
        "link_stats": link_stats,
        "evidence_ruler": {
            "normalization": "连字映射 + 去空白 + 去连字符/破折号，引文与原文两侧同做（PDF 断词与 ﬁ/ﬂ 字形不是证据不成立）",
            "checked_against": "本次真正发送的那个 element 原文",
            "previous_register_reject_split": (prior or {}).get("reject_reason_split"),
            "previous_register_run": (prior or {}).get("run_id"),
            "previous_note": "同 run_id 重登记会覆盖上一版 manifest，故该项可能为空；口径差异以 legacy_ruler_replay 为准",
            "legacy_ruler_replay": legacy_replay,
            "ruler_controls": ruler_controls,
        },
        "reused_items_recheck": {
            "count": sum(1 for i in dedup if i["verdict"] == "REUSED"),
            "quote_verbatim_in_ir": sum(1 for i in dedup if i["verdict"] == "REUSED"
                                        and i.get("evidence_verbatim_in_ir")),
            "statement_incomplete": [i["item_id"] for i in dedup if i["verdict"] == "REUSED"
                                     and i.get("statement_recheck") not in (None, "VALID")],
        },
        "field_census": {
            "source_type": dict(collections.Counter(str(i.get("source_type")) for i in dedup)),
            "author_certainty": dict(collections.Counter(str(i.get("author_certainty")) for i in dedup)),
            "predicate_basis": dict(collections.Counter(str(i.get("predicate_basis")) for i in dedup)),
            "scope_basis_conformance": {
                "enum_valid": sum(1 for i in dedup
                                  if str(i.get("scope_basis")) in ("THIS_STUDY", "DOMAIN", "None")),
                "free_text": sum(1 for i in dedup if i.get("scope_basis")
                                 and str(i.get("scope_basis")) not in ("THIS_STUDY", "DOMAIN", "None")),
                "absent": sum(1 for i in dedup if not i.get("scope_basis")),
            },
            "needs_expert_review": {
                "SELF_MARK_ONLY": [i["item_id"] for i in dedup
                                   if i.get("predicate_basis") == "SELF_MARK_ONLY"],
                "SYSTEM_INFERRED": [i["item_id"] for i in dedup
                                    if i.get("source_type") == "SYSTEM_INFERRED"],
            },
        },
        "gates": {"problems": problems,
                  "items_recounted_from_disk_match": from_disk == len(dedup),
                  "verbatim_recheck_miss": verbatim_miss,
                  "silent_missing_category": [c["category"] for c in cat_rows
                                              if c["information_status"] == "NOT_ASSESSED"]},
        "notes": ["七类共用一次任务指令，调用只按原文长度装箱（PI §3.2）",
                  "孤立术语/物质名/技术名按 statement_verdict 拦下，不计入有效认知知识",
                  "引文逐字核对只发生在本次真正发送的那个 element 文本上",
                  "scope_basis 只对 Research Limitation 要求 THIS_STUDY/DOMAIN 枚举，其余类别模型填了适用范围原文"],
    }
    old = DEST / "epistemic_seven_manifest.json"
    if old.exists() and (prior or {}).get("run_id") and (prior or {}).get("run_id") != root.name:
        (DEST / f"epistemic_seven_manifest.prev_{prior['run_id']}.json").write_text(
            old.read_text(encoding="utf-8"), encoding="utf-8")
    old.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 1 if (problems or verbatim_miss or not per_call_cat) else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["plan", "run", "register"], required=True)
    ap.add_argument("--run-dir")
    a = ap.parse_args()
    if a.stage == "plan":
        return stage_plan()
    if a.stage == "run":
        return stage_run(a.run_dir)
    return stage_register(a.run_dir)


if __name__ == "__main__":
    raise SystemExit(main())
