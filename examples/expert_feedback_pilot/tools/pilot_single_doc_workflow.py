#!/usr/bin/env python3
"""P5-S02 T01：通用单篇文献科研工作流统一入口（P01–P06）。

它做三件事，不做第四件：
  1. 把已经验收过的上游模块接进一条按篇参数化的链（委派子进程，不改它们的知识口径）；
  2. 每篇文献一个独立工作区 output_s029_<DOC>，历史 output*/ 只读；
  3. 每阶段跑完立刻落盘台账（调用数/Token/耗时/产物 sha256/来源是 FRESH 还是 CACHE_REUSE）。

工作区目录名必须以 output 开头，因为严格出口 pilot_final_export.py 按 PILOT/output*/... 认血缘。
付费阶段（P02 抽取与恢复、P04 七类认知、P05 全文理解）必须显式 --allow-llm，且入口先过同栈认证闸；
不加开关、不放宽 Schema、不把历史产物当成流程能跑的前提——历史产物只是可登记的阶段缓存。
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import html as html_mod
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone

SCRIPT = pathlib.Path(__file__).resolve()
TOOLS = SCRIPT.parent
PILOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

# 工作区前缀：--workspace-root 可换批次；名字必须以 output 开头，严格出口按 PILOT/output*/... 认血缘。
WORKSPACE_ROOT = "output_s029"
STAGES = ("P01", "P02", "P03", "P04", "P07", "P08", "P09", "P10", "P05", "P06")
STAGE_TITLES = {
    "P01": "完整文献输入与解析",
    "P02": "专家知识路由及结构化知识抽取",
    "P03": "实体规范化、事实整理与科学知识图谱构建",
    "P04": "七类作者观点与科研认知抽取",
    "P07": "全文知识档案（K01–K12 逐项实填，P03.1）",
    "P08": "最终知识档案合并（P03.3）",
    "P09": "规范化实体/事实/认知/关系整理（NORM-P01～P04）",
    "P10": "候选关系分层与开放关系准入",
    "P05": "大模型全文理解及科学问题提取",
    "P06": "统一知识档案整合、证据关联及 HTML 生成",
}
# 缺前置不出产物：如实 BLOCKED 并写明缺哪一段，不拿空产物冒充下游阶段跑过。
NEEDS = {"P03": ("P02",), "P04": ("P02",), "P07": ("P02", "P04"), "P08": ("P07", "P04"),
         "P09": ("P03", "P07"), "P10": ("P02", "P03"), "P05": ("P02",), "P06": ()}
OK_STATES = {"PASS", "REUSED", "CACHE_REUSE"}
PAID = {"P02", "P04", "P05", "P07"}
SEVEN_CATEGORIES = ("Scientific Claim", "Mechanistic Explanation", "Scientific Hypothesis",
                    "Research Contribution", "Research Limitation", "Research Gap", "Future Direction")
DEFAULT_EXIT_REUSE = "output_s026/final_knowledge"
DEFAULT_SQ_REUSE = "output_s027/sq_three_docs"
FROZEN_ASSETS = ("SQ_TEMPLATE.json", "SQ_EXTRACTION_SKILL.md")


# ---------------------------------------------------------------- 基础件
def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_json(p: pathlib.Path):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def read_jsonl(p: pathlib.Path) -> list[dict]:
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def write_json(p: pathlib.Path, payload) -> dict:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str), encoding="utf-8", newline="\n")
    return file_ref(p)


def write_jsonl(p: pathlib.Path, rows: list[dict]) -> dict:
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    return file_ref(p)


def file_ref(p: pathlib.Path) -> dict:
    if not p.exists():
        return {"path": rel(p), "exists": False}
    return {"path": rel(p), "exists": True, "bytes": p.stat().st_size, "sha256_16": sha(p)[:16],
            "rows": (sum(1 for l in p.read_text(encoding="utf-8").splitlines() if l.strip())
                     if p.suffix == ".jsonl" else None)}


def csv_rows(p: pathlib.Path) -> int | None:
    """CSV 的数据行数（去表头）：缺文件返回 None，与「表在但 0 行」区分开。"""
    if not p.exists():
        return None
    return max(0, sum(1 for l in p.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()) - 1)


def sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def rel(p: pathlib.Path) -> str:
    try:
        return str(p.relative_to(PILOT)).replace("\\", "/")
    except ValueError:
        return str(p).replace("\\", "/")


def master_manifest() -> dict:
    return read_json(PILOT / "reports" / "test_set_manifest.json")


def paper_of(doc: str) -> dict | None:
    for paper in master_manifest().get("papers", []):
        if paper.get("document_id") == doc:
            return paper
    return None


def doc_family(ws: pathlib.Path, doc: str) -> list[str]:
    """一篇文献 = 正文 + 它自己的 SI/附件（PI §4：SI 归属主篇，不作为独立论文）。"""
    fam = [doc]
    prep = read_json(ws / "preprocessing_manifest.json") or {}
    for row in prep.get("documents") or []:
        if row.get("parent_document_id") == doc or row.get("paper_id") == doc:
            if row.get("document_id") and row["document_id"] not in fam:
                fam.append(row["document_id"])
    return fam


def role_map(ws: pathlib.Path) -> dict:
    prep = read_json(ws / "preprocessing_manifest.json") or {}
    return {r["document_id"]: {"role": r.get("role"), "source_file": rel(PILOT / r["path"]) if r.get("path") else None,
                               "status": r.get("status")} for r in prep.get("documents") or []}


# ---------------------------------------------------------------- 环境与台账
class Workflow:
    def __init__(self, doc: str, args):
        self.doc = doc
        self.args = args
        root = getattr(args, "workspace_root", None) or WORKSPACE_ROOT
        self.ws = PILOT / f"{root}_{doc}"
        self.ws.mkdir(parents=True, exist_ok=True)
        (self.ws / "runs").mkdir(parents=True, exist_ok=True)
        (self.ws / "input").mkdir(parents=True, exist_ok=True)
        self.ledger_path = self.ws / "runs" / "workflow_ledger.json"
        self.ledger = read_json(self.ledger_path) or {
            "workflow": "single-doc-v1", "document_id": doc, "workspace": rel(self.ws),
            "workspace_root": root,
            "created_at": now(), "entry": rel(SCRIPT), "stages": {}, "cost_by_stage": {}, "cost": {
                "llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "wall_seconds": 0.0,
                "cached_llm_calls": 0,
                "credits": "NOT_AVAILABLE：网关响应未回传计费额度，故不猜测", "note":
                "llm_calls 只计本轮真实发起的调用；CACHE_REUSE 阶段读到的历史调用数记入 cached_llm_calls，"
                "不与本轮花费混标。总账由 cost_by_stage 现算，同一阶段重跑覆盖旧值。"},
            "protected": [rel(PILOT / n) for n in ("output", "output_s025", "output_s026", "output_s026_u10b",
                                                   "output_s026_u11e", "output_s027")],
        }
        self.save()

    # --- 台账
    def save(self):
        self.ledger_path.write_text(json.dumps(self.ledger, ensure_ascii=False, indent=1, default=str),
                                    encoding="utf-8", newline="\n")

    def record(self, stage, **body):
        entry = {"stage": stage, "title": STAGE_TITLES[stage], "finished_at": now(), **body}
        old = self.ledger["stages"].get(stage)
        if old:  # 重跑覆盖读数，但把上一轮读数留在 history，不让一次 BLOCKED 抹掉既有证据
            hist = list(old.get("history") or [])
            prev = {k: v for k, v in old.items() if k != "history"}
            hist.append(prev)
            entry["history"] = hist[-5:]
        self.ledger["stages"][stage] = entry
        self.save()
        print(f"[{stage}] {entry.get('status')} · {STAGE_TITLES[stage]} · "
              f"{json.dumps(entry.get('counts') or {}, ensure_ascii=False)}", flush=True)
        return entry

    def add_cost(self, stage, calls=0, prompt=0, completion=0, wall=0.0, cached_calls=0, cached_note=None, note=None):
        """同一阶段重跑覆盖旧值（不做累计相加），总账由 cost_by_stage 现算。"""
        self.ledger.setdefault("cost_by_stage", {})[stage] = {
            "llm_calls": int(calls or 0), "prompt_tokens": int(prompt or 0),
            "completion_tokens": int(completion or 0), "wall_seconds": round(float(wall or 0), 1),
            "cached_llm_calls": int(cached_calls or 0),
            "cached_note": cached_note or ("本轮未发起调用，数值取自被复用产物的历史清单" if cached_calls else None),
            "note": note,
            "recorded_at": now()}
        by = self.ledger["cost_by_stage"]
        c = self.ledger["cost"]
        c["llm_calls"] = sum(v["llm_calls"] for v in by.values())
        c["prompt_tokens"] = sum(v["prompt_tokens"] for v in by.values())
        c["completion_tokens"] = sum(v["completion_tokens"] for v in by.values())
        c["wall_seconds"] = round(sum(v["wall_seconds"] for v in by.values()), 1)
        c["cached_llm_calls"] = sum(v["cached_llm_calls"] for v in by.values())
        c["by_stage"] = by
        c["note"] = ("llm_calls 只计本轮真实发起的调用；CACHE_REUSE 阶段读到的历史调用数记入 cached_llm_calls，"
                     "不与本轮花费混标。总账由 cost_by_stage 现算，同一阶段重跑覆盖旧值。")
        self.save()

    # --- 子进程委派
    def env(self, paid: bool = False) -> dict:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["P5_OUTPUT_DIR"] = self.ws.name
        env["P5_MANIFEST"] = rel(self.ws / "input" / "package_manifest.json")
        env["P5_LLM_MAX_TOKENS"] = str(self.args.max_tokens)
        if paid:
            host = proxy_bypass(env)
            env["P5_GATEWAY_BYPASS_HOST"] = host
        return env

    def call(self, stage: str, module: str, argv: list[str], paid: bool = False, log_name: str | None = None,
             extra_env: dict | None = None):
        cmd = [sys.executable, str(TOOLS / module), *argv]
        log = self.ws / "runs" / f"{stage}_{log_name or module.replace('.py', '')}.log"
        if self.args.dry_run:
            (self.ws / "runs").mkdir(parents=True, exist_ok=True)
            pins = {k: str(v) for k, v in sorted((extra_env or {}).items()) if k.startswith("P5_")}
            log.write_text("DRY RUN: " + " ".join(cmd) + "\n# 重定向 "
                           + json.dumps(pins, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            print("  (dry-run) " + " ".join([module, *argv]) + f"  [{len(pins)} 项 P5_ 重定向 → {rel(log)}]",
                  flush=True)
            return 0, "DRY RUN"
        env = self.env(paid)
        env.update({k: str(v) for k, v in (extra_env or {}).items()})
        t0 = time.perf_counter()
        with log.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write("$ " + " ".join(cmd) + "\n")
            fh.write("# 重定向：" + json.dumps({k: str(v) for k, v in sorted(env.items())
                                              if k.startswith("P5_") or k in ("NO_PROXY",)}, ensure_ascii=False) + "\n\n")
            fh.flush()
            proc = subprocess.run(cmd, cwd=str(PILOT), env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
            fh.write(proc.stdout or "")
        tail = "\n".join((proc.stdout or "").splitlines()[-12:])
        print(f"  $ {module} {' '.join(argv)} → rc={proc.returncode} ({time.perf_counter() - t0:.1f}s) 日志 {rel(log)}",
              flush=True)
        return proc.returncode, tail


def proxy_bypass(env: dict) -> str:
    """网关走直连：把主机名加进 NO_PROXY，不改任何配置文件。"""
    cfg = read_config()
    base = (cfg.get("llm") or {}).get("default_api_base") or ""
    host = re.sub(r"/+$", "", base).split("/")[2] if "://" in base else ""
    if not host:
        return ""
    cur = [x.strip() for x in (env.get("NO_PROXY") or "").split(",") if x.strip()]
    if host not in cur:
        cur.append(host)
    env["NO_PROXY"] = ",".join(cur)
    env["no_proxy"] = env["NO_PROXY"]
    return host


def read_config() -> dict:
    import yaml
    return yaml.safe_load((PILOT / "pilot_config.yaml").read_text(encoding="utf-8"))["pilot"]


# ---------------------------------------------------------------- 认证闸（付费前置）
def auth_gate(wf: Workflow) -> dict:
    """同栈认证闸：抬取凭据（不打印不落盘）+ 一次 64 token 的最小探活。红=不进入付费阶段。"""
    if wf.args.dry_run:
        return {"reachable": True, "skipped": "dry-run：只拼装命令，不抬凭据也不探活"}
    import pilot_epistemic_extraction as pee
    os.environ["P5_OUTPUT_DIR"] = wf.ws.name
    os.environ["P5_LLM_MAX_TOKENS"] = str(wf.args.max_tokens)
    cred = pee.lift_credential()
    env = wf.env(paid=True)
    os.environ["NO_PROXY"] = env["NO_PROXY"]
    os.environ["no_proxy"] = env["no_proxy"]
    os.environ["LLM_API_BASE"] = env.get("LLM_API_BASE") or read_config()["llm"]["default_api_base"]
    os.environ["LLM_MODEL"] = env.get("LLM_MODEL") or read_config()["llm"]["default_model"]
    import pilot_llm_workflow as plw
    cfg = plw.config()
    cfg["llm"]["max_tokens"] = wf.args.max_tokens
    probe = pee.stage_probe(cfg)
    probe["credential"] = cred
    return probe


# ---------------------------------------------------------------- P01 输入与解析
def p01(wf: Workflow):
    doc = wf.doc
    paper = paper_of(doc)
    if not paper:
        wf.record("P01", status="BLOCKED",
                  detail=f"清单 reports/test_set_manifest.json 里没有 {doc} 这篇文献，无法确定输入包。")
        return False
    files = paper.get("files") or []
    main_rows = [f for f in files if (f.get("role") or "") in {"main", "main_pdf"}
                 or (paper.get("main_file") and f.get("path") == paper["main_file"])]
    si_rows = [f for f in files if f not in main_rows]
    package = {k: master_manifest()[k] for k in ("manifest_version", "test_set_id", "schema_baseline",
                                                "source_archive", "baseline_status") if k in master_manifest()}
    package["papers"] = [paper]
    package["scoped_for"] = {"document_id": doc, "selected_files": len(files),
                             "generated_by": rel(SCRIPT), "generated_at": now()}
    pkg_ref = write_json(wf.ws / "input" / "package_manifest.json", package)

    inventory = {"document_id": doc, "generated_at": now(), "main_files": [], "supplementary_files": [],
                 "source_status": {}, "si_citations_in_text": None, "notes": []}
    for f in files:
        p = PILOT / f["path"]
        row = {"path": rel(p), "role": "main" if f in main_rows else "supplementary_material",
               "bytes_on_disk": p.stat().st_size if p.exists() else None,
               "declared_bytes": f.get("bytes"),
               "sha256_recomputed": sha(p) if p.exists() else None,
               "declared_sha256": f.get("sha256"),
               "hash_match": (p.exists() and f.get("sha256") == sha(p))}
        (inventory["main_files"] if f in main_rows else inventory["supplementary_files"]).append(row)
    inventory["source_status"]["main"] = "PRESENT" if inventory["main_files"] else "SOURCE_MISSING"
    inventory["source_status"]["supplementary_material"] = \
        "PRESENT" if inventory["supplementary_files"] else "SOURCE_MISSING"
    if not si_rows:
        inventory["notes"].append(
            "该篇在清单里没有 SI/附件行 → 标记 SOURCE_MISSING：正文中对 SI 的引用不算已读取，"
            "涉及 SI 才能确定的知识类别一律记 NOT_EXTRACTED（不补造、也不停止正文抽取）。")

    rc, tail = wf.call("P01", "pilot_workflow.py", ["--stage", "preprocess"])
    prep = read_json(wf.ws / "preprocessing_manifest.json") or {}
    census, table_gap = {}, []
    ir_dir = wf.ws / "document_ir"
    for row in prep.get("documents") or []:
        ir = read_json(PILOT / row["document_ir"]) if row.get("document_ir") else None
        types = collections.Counter(e.get("element_type") for e in (ir or {}).get("elements") or [])
        census[row["document_id"]] = {"status": row.get("status"), "elements": sum(types.values()),
                                      "element_types": dict(types), "page_count": row.get("page_count"),
                                      "declared_tables": (row.get("counts") or {}).get("table_elements"),
                                      "errors": row.get("errors") or []}
        hist = read_json(PILOT / "output" / "document_ir" / f"{row['document_id']}_document_ir.json")
        hist_types = collections.Counter(e.get("element_type") for e in (hist or {}).get("elements") or [])
        tables_now = types.get("TABLE", 0) + types.get("TABLE_BLOCK", 0)
        tables_hist = hist_types.get("TABLE", 0) + hist_types.get("TABLE_BLOCK", 0)
        text = "\n".join(e.get("text") or "" for e in (ir or {}).get("elements") or [])
        mentions = sorted({m.group(0).strip() for m in
                           re.finditer(r"(?:Table|TABLE|表)\s*[IVX0-9]+", text)})[:40]
        elements = (ir or {}).get("elements") or []
        labels = {m.strip() for m in mentions}
        captions = [e for e in elements
                    if any((e.get("text") or "").strip().startswith(lbl) for lbl in labels)]
        caption_pages = {e.get("page") for e in captions if e.get("page") is not None}
        # 表格线没识别到，不代表表格里的数字没进 IR：题注同页的数值段落即证据。
        survive = sum(1 for e in elements
                     if e.get("element_type") == "PARAGRAPH" and e.get("page") in caption_pages
                     and e not in captions and len(re.findall(r"\d+", e.get("text") or "")) >= 3)
        table_gap.append({"document_id": row["document_id"], "tables_in_workspace_ir": tables_now,
                          "tables_in_historical_ir": tables_hist if hist else "NO_HISTORICAL_IR",
                          "table_citations_in_parsed_text": len(mentions),
                          "citations_sample": mentions,
                          "caption_element_ids": [e.get("element_id") for e in captions],
                          "numeric_paragraphs_on_caption_pages": survive,
                          "table_text_survives_as_paragraph": bool(survive),
                          "verdict": verdict_table_gap(tables_now, len(mentions))})
    inventory["element_census"] = census
    inventory["table_gap_diagnosis"] = table_gap
    ref = write_json(wf.ws / "p01_input_report.json", inventory)
    if inventory["supplementary_files"]:
        # 复用已有解析能力（同版本 pymupdf 解析链）在工作区内重解析 SI，历史 IR 不回写。
        pass
    wf.record("P01", status="PASS" if rc == 0 else "FAILED", provenance="FRESH",
              module="pilot_workflow.py --stage preprocess", rc=rc,
              artifacts={"package_manifest": pkg_ref, "input_report": ref},
              counts={"files": len(files), "documents_parsed": len(census),
                      "elements": sum(v["elements"] for v in census.values()),
                      "source_missing": [k for k, v in inventory["source_status"].items() if v == "SOURCE_MISSING"]},
              notes=inventory["notes"])
    return rc == 0


def verdict_table_gap(tables_now: int, citations: int) -> str:
    if tables_now:
        return "有表格元素，无需恢复"
    if citations:
        return "解析到正文引用了 Table/表 但 IR 里 0 个表格元素 → 解析遗漏（需按已有解析能力补，而非原文无表）"
    return "IR 内既无表格元素也无 Table/表 引用文字 → 该篇正文未以文字指向表格（待人工确认排版）"


# ---------------------------------------------------------------- P02 路由 + 结构化抽取 + 严格出口
def p02(wf: Workflow):
    doc = wf.doc
    fam = doc_family(wf.ws, doc)
    rc_route, _ = wf.call("P02", "pilot_workflow.py", ["--stage", "route"])
    route_manifest = read_json(wf.ws / "route_plan_manifest.json") or {}
    routes = {}
    for row in route_manifest.get("plans") or []:
        plan = read_json(PILOT / row["route_plan_path"]) if row.get("route_plan_path") else {}
        prof = collections.Counter(r.get("profile_id") for r in (plan or {}).get("routes") or [])
        routes[row.get("document_id")] = {
            "route_count": (plan or {}).get("route_count"),
            "profiles": dict(prof),
            "matched_profile_counts": (plan or {}).get("matched_profile_counts"),
            "expert_relation_tasks": len((plan or {}).get("expert_relation_tasks") or []),
            "knowledge_driven_rule_count": (plan or {}).get("knowledge_driven_rule_count"),
            "registry_terms_indexed": (plan or {}).get("registry_term_count_indexed_locally"),
            "schema_version": (plan or {}).get("schema_version"),
            "runtime_registry_version": (plan or {}).get("runtime_registry_version"),
            "routing_method": (plan or {}).get("routing_method"),
            "plan": row.get("route_plan_path")}

    exit_dir = wf.ws / "final_knowledge"
    notes, rc = [], 0
    fresh_done = False
    if "P02" not in wf.args.reuse:
        if not wf.args.allow_llm and not wf.args.dry_run:
            wf.record("P02", status="BLOCKED",
                      detail="P02 需要真实抽取但未给 --allow-llm，且未列入 --reuse。付费阶段不由入口自行开启。")
            return False
        gate = auth_gate(wf)
        if not gate.get("reachable"):
            wf.record("P02", status="BLOCKED", auth_gate=gate,
                      detail="同栈认证闸未通过，未发起任何批量调用。")
            return False
        notes.append({"auth_gate": gate})
        argv = ["--stage", "preflight"]
        wf.call("P02", "pilot_llm_workflow.py", argv)
        argv = ["--stage", "extract", "--document-id", doc]
        if wf.args.max_chunks:
            argv += ["--max-chunks", str(wf.args.max_chunks)]
        t_ext = time.perf_counter()
        rc, tail = wf.call("P02", "pilot_llm_workflow.py", argv, paid=True, log_name="extract")
        first_wall = round(time.perf_counter() - t_ext, 1)
        pointer = read_json(wf.ws / "latest_llm_run.json") or {}
        run_id = pointer.get("run_id")
        first_manifest = read_json(wf.ws / "llm_extractions" / str(run_id) / "run_manifest.json") or {}
        fresh_done = True
        recovery = run_recovery(wf, run_id, doc)
        exp = build_strict_exit(wf, run_id, recovery.get("run_id"))
    else:
        # 复用首抽产物不等于跳过严格出口：工作区有本阶段 run 时离线重算（0 付费调用），
        # 否则出口读数只是历史批次的投影，与本工作区血缘脱节。
        layers = local_layers(wf)
        run_id = layers["first"]
        first_manifest = (read_json(wf.ws / "llm_extractions" / str(run_id) / "run_manifest.json") or {}
                          if run_id else {})
        rec_man = (read_json(wf.ws / "auto_recovery" / str(layers["repair"]) / "run_manifest.json") or {}
                   if layers["repair"] else {})
        recovery = ({"status": "REUSED", "run_id": layers["repair"],
                     "calls": (rec_man.get("totals") or {}).get("llm_calls", 0),
                     "prompt_tokens": (rec_man.get("totals") or {}).get("prompt_tokens", 0),
                     "completion_tokens": (rec_man.get("totals") or {}).get("completion_tokens", 0),
                     "wall_seconds": 0.0}
                    if layers["repair"] else {"status": "SKIPPED_FOR_REUSE"})
        exp = build_strict_exit(wf, run_id, layers["repair"]) if run_id else {
            "status": "SKIPPED_FOR_REUSE",
            "detail": "工作区没有本阶段的首抽 run 可重算；严格出口行全部来自 --reuse-exit 供回。"}
        first_wall = 0.0
    # 追加式并入：既有严格出口的本篇（含 SI）行逐条供回，字段与行身份原样保留，不整块覆盖。
    attach = attach_reused_rows(wf, fam) if wf.args.reuse_exit else []
    exit_rows = load_exit(wf, fam)
    statuses = collections.Counter()
    run_root = wf.ws / "llm_extractions" / str(run_id) if run_id else None
    if run_root and run_root.exists():
        for p in sorted(run_root.glob("*/*/chunk_*.json")):
            statuses[read_json(p).get("status")] += 1
    counts = {"records": len(exit_rows["records"]), "relations": len(exit_rows["relations"]),
              "evidence_rows": len(exit_rows["evidence"]), "unresolved": len(exit_rows["unresolved"]),
              "first_pass_chunks": dict(statuses) or "REUSED_ONLY"}
    run_calls = (first_manifest.get("llm_calls") or 0) + (recovery.get("calls") or 0)
    wf.add_cost("P02", calls=run_calls if fresh_done else 0,
                prompt=((first_manifest.get("prompt_tokens") or 0) + (recovery.get("prompt_tokens") or 0)) if fresh_done else 0,
                completion=((first_manifest.get("completion_tokens") or 0) + (recovery.get("completion_tokens") or 0)) if fresh_done else 0,
                wall=first_wall + (recovery.get("wall_seconds") or 0),
                cached_calls=0 if fresh_done else run_calls,
                cached_note=("本轮未发起调用：首抽/恢复产物来自工作区已有 run，此次只重算严格出口"
                             if not fresh_done and run_calls else
                             "供回的严格出口行自带的历史调用数，属 CACHE_REUSE，不计入本轮花费"))
    provenance = "CACHE_REUSE" if "P02" in wf.args.reuse else ("FRESH" if fresh_done else "BLOCKED")
    status = "PASS" if exit_rows["records"] else ("REUSED" if attach else "FAILED")
    anchor_check = anchor_consistency(wf, fam, exit_rows["records"])
    wf.record("P02", status=status if rc_route == 0 else "FAILED", provenance=provenance,
              module="pilot_workflow.py --stage route; pilot_llm_workflow.py --stage preflight,extract; "
                     "auto_recovery_engine.build_recovery_run; pilot_final_export.py",
              first_pass_run=run_id, recovery=recovery, strict_export=exp,
              reused_rows_attached=attach, anchor_consistency_vs_workspace_ir=anchor_check,
              routes=routes,
              artifacts={"final_knowledge_dir": rel(exit_dir), "records": file_ref(exit_dir / "records.jsonl"),
                         "relations": file_ref(exit_dir / "relations.jsonl"),
                         "evidence": file_ref(exit_dir / "evidence.jsonl"),
                         "unresolved": file_ref(exit_dir / "unresolved.jsonl")},
              counts=counts, notes=notes)
    return bool(exit_rows["records"])


def run_recovery(wf: Workflow, run_id: str | None, doc: str) -> dict:
    """状态修复轮：调用既有恢复引擎，写进本工作区，血缘由 run 清单自己声明。"""
    if not run_id:
        return {"status": "BLOCKED", "detail": "首抽没有 run id，恢复轮无从挂血缘。"}
    import pilot_llm_workflow as plw
    import auto_recovery_engine as arc
    import pilot_epistemic_extraction as pee
    cfg = plw.config()
    cfg["llm"]["max_tokens"] = wf.args.max_tokens
    t0 = time.perf_counter()
    try:
        summary = arc.build_recovery_run(cfg, run_id, document_filter=doc, params=pee.RECOVERY_PARAMS,
                                         recovery_root=wf.ws.name)
    except Exception as exc:  # 失败必须可见，不做静默降级
        key = os.environ.get("LLM_API_KEY", "")
        return {"status": "FAILED", "error_class": type(exc).__name__,
                "error": pee.redact(str(exc), key)[:400]}
    chunks = summary.get("chunks") or []
    return {"status": "PASS", "run_id": summary.get("run_id"), "pass_kind": summary.get("pass_kind"),
            "recoverable_statuses": summary.get("recoverable_statuses"),
            "chunks": [{"chunk": f"{c.get('document_id')}/{c.get('profile_id')}/{c.get('chunk_id')}",
                        "status": c.get("status"), "llm_calls": c.get("llm_calls"),
                        "recovery_rounds": c.get("recovery_rounds"),
                        "error_classes": c.get("error_classes")} for c in chunks],
            "calls": (summary.get("totals") or {}).get("llm_calls", 0),
            "prompt_tokens": (summary.get("totals") or {}).get("prompt_tokens", 0),
            "completion_tokens": (summary.get("totals") or {}).get("completion_tokens", 0),
            "wall_seconds": round(time.perf_counter() - t0, 1),
            "manifest": rel(PILOT / cfg["output_dir"] / "auto_recovery" / str(summary.get("run_id"))
                            / "run_manifest.json")}


def recovers_key(manifest: dict) -> str:
    return str(manifest.get("recovers_run") or "").replace("\\", "/").rstrip("/").split("/")[-1]


def local_layers(wf: Workflow) -> dict:
    """从工作区自己的 run 清单认血缘（首抽没有 recovers_run，恢复轮声明 recovers_run）。

    歧义时不猜：candidates 如实登记，交给 pilot_final_export 的「报错点名候选」处理。
    """
    bases = [d.name for d in sorted((wf.ws / "llm_extractions").glob("llm_run_*"))
             if not (read_json(d / "run_manifest.json") or {}).get("recovers_run")]
    out = {"first": bases[0] if len(bases) == 1 else None, "repair": None, "candidates": {"first": bases}}
    if out["first"]:
        repairs = [d.name for d in sorted((wf.ws / "auto_recovery").glob("recovery_run_*"))
                   if recovers_key(read_json(d / "run_manifest.json") or {}) == out["first"]]
        out["repair"] = repairs[0] if len(repairs) == 1 else None
        out["candidates"]["repair"] = repairs
    return out


def build_strict_exit(wf: Workflow, run_id: str | None = None, repair_run_id: str | None = None) -> dict:
    """严格出口：未改动的 validate_payload 对 base∪增量再判一次，产物只写进工作区（不 install）。

    层选择和落点都由 P5_U12C_* 决定；不传就用默认值——把历史批次的 run 当血缘、把共享暂存目录
    _work/u12c_stage 当出口，工作区里根本不会生成 final_knowledge。
    """
    layers = local_layers(wf)
    first = run_id or layers["first"]
    repair = repair_run_id or layers["repair"]
    env = {"P5_U12C_SOURCE_ROOT": str(wf.ws), "P5_U12C_STAGE": str(wf.ws / "final_knowledge")}
    if first:
        env["P5_U12C_FIRST"] = first
    if repair:
        env["P5_U12C_REPAIR"] = repair
    rc, tail = wf.call("P02", "pilot_final_export.py", [], log_name="final_export", extra_env=env)
    ref = read_json(wf.ws / "final_knowledge" / "manifest.json") or {}
    return {"rc": rc, "totals": ref.get("totals"), "lineage": env,
            "unpinned_candidates": layers["candidates"] if not (first and repair) else None,
            "tail": tail[-400:]}


def attach_reused_rows(wf: Workflow, fam: list[str]) -> list[dict]:
    """把既有严格出口里属于本篇的行按原字段并入工作区出口（追加，不改写、不删列、不去重历史血缘）。"""
    out = []
    for src_rel in wf.args.reuse_exit:
        src = (PILOT / src_rel) if not pathlib.Path(src_rel).is_absolute() else pathlib.Path(src_rel)
        if not (src / "records.jsonl").exists():
            out.append({"source": rel(src), "status": "BLOCKED", "detail": "找不到 records.jsonl"})
            continue
        entry = {"source": rel(src), "status": "PASS", "documents": [], "files": {}}
        for name in ("records.jsonl", "relations.jsonl", "evidence.jsonl", "unresolved.jsonl"):
            rows = [r for r in read_jsonl(src / name) if r.get("document_id") in fam]
            dst = wf.ws / "final_knowledge" / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            existing = read_jsonl(dst)
            keep = [r for r in rows if r.get("row_uid") not in {x.get("row_uid") for x in existing}]
            with dst.open("a", encoding="utf-8", newline="\n") as fh:
                for row in keep:
                    row.setdefault("reuse", {"source_exit": rel(src), "attached_at": now(),
                                             "mode": "append_rowwise_only"})
                    fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            entry["files"][name] = {"rows_in": len(rows), "rows_appended": len(keep), "file": file_ref(dst)}
            entry["source_sha256_before_append"] = sha(src / name)[:16]
            for r in rows:
                entry["documents"].append(r.get("document_id"))
        entry["by_document"] = dict(collections.Counter(entry.pop("documents")))
        out.append(entry)
        prov = {"document_id": wf.doc, "attached": out, "semantics":
                "append_rowwise_only：并入的是别的工作区已过同一 Validator 的行，字段与 row_uid 原样保留；"
                "没有任何整块覆盖，也没有为了让块通过而删信息。",
                "read_only_sources": [x["source"] for x in out]}
        write_json(wf.ws / "final_knowledge" / "REUSE_PROVENANCE.json", prov)
    return out


def load_exit(wf: Workflow, fam: list[str]) -> dict:
    src = wf.ws / "final_knowledge"
    return {k: [r for r in read_jsonl(src / f"{k}.jsonl") if r.get("document_id") in fam]
            for k in ("records", "relations", "evidence", "unresolved")}


def anchor_consistency(wf: Workflow, fam: list[str], records: list[dict]) -> dict:
    """复用的行绑的是历史 IR 的 element_id；与本工作区重解析出来的 IR 对一次，不一致就报名字而不是假设一致。"""
    ids = set()
    for d in fam:
        ir = read_json(wf.ws / "document_ir" / f"{d}_document_ir.json") or {}
        ids |= {e.get("element_id") for e in ir.get("elements") or []}
    want = collections.Counter()
    for r in records:
        for a in r.get("anchors") or []:
            want[a.get("element_id")] += 1
    missing = {k: v for k, v in want.items() if k not in ids}
    return {"anchors_referenced": sum(want.values()), "distinct": len(want),
            "not_in_workspace_ir": len(missing), "top_missing": dict(list(missing.items())[:8]),
            "verdict": "一致" if not missing else "复用的引文锚点与本工作区重解析 IR 不完全一致（见 top_missing）"}


# ---------------------------------------------------------------- P03 实体归一化与知识图谱
def p03(wf: Workflow):
    fam = doc_family(wf.ws, wf.doc)
    have = {r.get("document_id") for r in read_jsonl(wf.ws / "final_knowledge" / "records.jsonl")}
    present = [d for d in fam if d in have]
    excluded = [d for d in fam if d not in have]
    env_extra = {"P5_CHAIN_DIR": str(wf.ws), "P5_T03_SOURCE_DIR": str(wf.ws / "final_knowledge"),
                 "P5_T03_OUT_DIR": str(wf.ws / "entities"), "P5_PREPROCESSED_DIR": str(wf.ws)}
    rc, tail = wf.call("P03", "pilot_entity_fusion.py", ["--documents", ",".join(present)], extra_env=env_extra)
    ent = [r for r in read_jsonl(wf.ws / "entities" / "unified_entities.jsonl") if r.get("document_id") in fam]
    facts = [r for r in read_jsonl(wf.ws / "entities" / "science_facts.jsonl") if r.get("document_id") in fam]
    wf.record("P03", status="PASS" if rc == 0 else "FAILED", provenance="FRESH",
              module="pilot_entity_fusion.py --documents（0 次 LLM，身份维度全一致才合并）", rc=rc,
              env=env_extra, tail=tail[-300:], members=present, members_without_exit_rows=excluded,
              artifacts={"entities": file_ref(wf.ws / "entities" / "unified_entities.jsonl"),
                         "facts": file_ref(wf.ws / "entities" / "science_facts.jsonl"),
                         "manifest": file_ref(wf.ws / "entities" / "fusion_manifest.json"),
                         "duplicate_links": file_ref(wf.ws / "entities" / "duplicate_candidate_links.jsonl")},
              counts={"entities": len(ent), "facts": len(facts),
                      "entity_layers": dict(collections.Counter(r.get("entity_layer") for r in ent)),
                      "kept_separate": sum(1 for r in ent if r.get("kept_separate_reason")),
                      "possible_duplicates": file_ref(wf.ws / "entities" / "duplicate_candidate_links.jsonl").get("rows")})
    return rc == 0


# ---------------------------------------------------------------- P04 七类科研认知
def seven_cost_totals(dest: Path, run_id: str | None) -> dict:
    """register 清单的 wall_seconds 只量登记；调用数/Token/耗时以 runs/<run_id>/call_ledger.json 为准。"""
    out = {"calls": 0, "prompt": 0, "completion": 0, "wall": 0.0, "detail": {}}
    ledger = read_json(dest / "runs" / run_id / "call_ledger.json") if run_id else None
    if not ledger:
        return out
    out["calls"] = int(ledger.get("llm_calls_made") or 0)
    out["wall"] = float(ledger.get("wall_seconds") or 0)
    for call in ledger.get("calls") or []:
        usage = call.get("usage") or {}
        out["prompt"] += int(usage.get("prompt_tokens") or 0)
        out["completion"] += int(usage.get("completion_tokens") or 0)
        out["detail"][call.get("call_id")] = {"status": call.get("status"),
                                             "prompt_tokens": usage.get("prompt_tokens"),
                                             "completion_tokens": usage.get("completion_tokens"),
                                             "seconds": call.get("elapsed_seconds") or call.get("elapsed_s")}
    return out


def p04(wf: Workflow):
    if not stage_gate(wf, "P04"):
        return False
    fam = doc_family(wf.ws, wf.doc)
    dest = wf.ws / "epistemic_seven"
    extra = {"P5_SEVEN_DOC": wf.doc, "P5_SEVEN_OUT": str(dest), "P5_KNOWLEDGE_ROOT": str(wf.ws),
             "P5_IR_DIR": str(wf.ws / "document_ir")}
    if "P04" in wf.args.reuse:
        src = PILOT / wf.args.reuse_seven
        copied = []
        for name in ("epistemic_seven_items.jsonl", "epistemic_seven_rejected.jsonl",
                     "epistemic_seven_category_status.jsonl", "epistemic_seven_manifest.json"):
            if (src / name).exists():
                (dest).mkdir(parents=True, exist_ok=True)
                (dest / name).write_bytes((src / name).read_bytes())
                copied.append({"from": rel(src / name), "to": rel(dest / name), "sha256_16": sha(src / name)[:16]})
        rc, tail = 0, "REUSED"
        note = f"P04 复用 {rel(src)} 的七类认知产物（CACHE_REUSE，逐件带 sha），本阶段未发起调用：{len(copied)} 件。"
    else:
        gate = auth_gate(wf)
        if not gate.get("reachable"):
            wf.record("P04", status="BLOCKED", auth_gate=gate, detail="同栈认证闸未通过。")
            return False
        rc1, _ = wf.call("P04", "pilot_epistemic_seven_category.py", ["--stage", "plan"], extra_env=extra)
        rc, tail = wf.call("P04", "pilot_epistemic_seven_category.py", ["--stage", "run"], paid=True,
                           extra_env=extra, log_name="seven_run")
        rc3, _ = wf.call("P04", "pilot_epistemic_seven_category.py", ["--stage", "register"],
                         extra_env=extra, log_name="seven_register")
        rc = max(rc1, rc, rc3)
        note = None
    man = read_json(dest / "epistemic_seven_manifest.json") or {}
    items = [r for r in read_jsonl(dest / "epistemic_seven_items.jsonl") if r.get("document_id") in fam]
    status_rows = read_jsonl(dest / "epistemic_seven_category_status.jsonl")
    reused4 = "P04" in wf.args.reuse
    # 复用来源落在本工作区 = 续读本轮已付费批次（花费记本轮），落在别处 = 复用历史批次（记 cached）。
    own_batch = reused4 and wf.ws.resolve() in (PILOT / wf.args.reuse_seven).resolve().parents
    seven_cost = seven_cost_totals(dest, man.get("run_id"))
    if reused4 and not own_batch:
        wf.add_cost("P04", cached_calls=man.get("llm_calls_made") or 0,
                    cached_note=f"七类认知产物来自 {wf.args.reuse_seven} 的历史批次清单，本轮 0 次调用")
    else:
        wf.add_cost("P04", calls=seven_cost["calls"] or man.get("llm_calls_made") or 0,
                    prompt=seven_cost["prompt"], completion=seven_cost["completion"],
                    wall=seven_cost["wall"] or man.get("wall_seconds") or 0,
                    note=("本轮已完成的付费批次，此次只重读产物刷新读数，未再发起调用" if own_batch else None))
    wf.record("P04", status="PASS" if rc == 0 else ("REUSED" if reused4 and items else "FAILED"),
              provenance="CACHE_REUSE" if (reused4 and not own_batch) else "FRESH",
              module="pilot_epistemic_seven_category.py --stage plan,run,register", env=sorted(extra),
              run_id=man.get("run_id"), llm_calls=man.get("llm_calls_made"), gate=man.get("gates"),
              seven_cost=seven_cost["detail"], register_wall_seconds=man.get("wall_seconds"),
              evidence_ruler=man.get("evidence_ruler"), notes=[note] if note else [],
              artifacts={"items": file_ref(dest / "epistemic_seven_items.jsonl"),
                         "rejected": file_ref(dest / "epistemic_seven_rejected.jsonl"),
                         "category_status": file_ref(dest / "epistemic_seven_category_status.jsonl"),
                         "manifest": file_ref(dest / "epistemic_seven_manifest.json")},
              counts={"items": len(items), "valid_items": sum(1 for i in items if i.get("verdict") == "VALID"),
                      "by_category": dict(collections.Counter(i.get("category") for i in items)),
                      "information_status": {r.get("category"): r.get("information_status") for r in status_rows}})
    return bool(items)


def sq_cost_totals(cost: dict) -> dict:
    """SQ 产物的花费记在 extract/compare 子块里，且子块字段名不一致（calls / calls_attempted，llm_seconds）。"""
    out = {"calls": 0, "prompt": 0, "completion": 0, "wall": 0.0, "detail": {}}
    for name, blk in (cost or {}).items():
        if not isinstance(blk, dict):
            out["detail"][name] = blk
            continue
        calls = int(blk.get("calls") or blk.get("calls_attempted") or blk.get("llm_calls") or 0)
        out["calls"] += calls
        out["prompt"] += int(blk.get("prompt_tokens") or 0)
        out["completion"] += int(blk.get("completion_tokens") or 0)
        out["wall"] += float(blk.get("llm_seconds") or blk.get("wall_seconds") or 0)
        out["detail"][name] = {"calls": calls, "prompt_tokens": blk.get("prompt_tokens"),
                               "completion_tokens": blk.get("completion_tokens"),
                               "seconds": blk.get("llm_seconds")}
    return out


def sq_run_cost(sq_dir: Path, doc: str) -> dict:
    """花费的权威面是运行目录的逐调用台账：SQ 产物的 cost 块要 render 成功才落盘，
    按产物读会把已经付费的批次记成 0 次调用。工作区内该篇的每个 run 都是本轮付过的费，逐件累加。"""
    out = {"calls": 0, "prompt": 0, "completion": 0, "wall": 0.0, "runs": [], "detail": {}}
    runs_root = sq_dir / "runs"
    runs = sorted(p for p in runs_root.glob(f"{doc}_*") if p.is_dir()) if runs_root.is_dir() else []
    for run in runs:
        out["runs"].append(run.name)
        for fname in ("call_ledger.json", "compare_call_ledger.json"):
            for row in (read_json(run / fname) or {}).get("calls") or []:
                if row.get("status") == "SKIPPED_ALREADY_ON_DISK":
                    continue
                usage = row.get("usage") or {}
                out["calls"] += 1
                out["prompt"] += int(usage.get("prompt_tokens") or 0)
                out["completion"] += int(usage.get("completion_tokens") or 0)
                out["wall"] += float(row.get("elapsed_seconds") or 0)
                out["detail"][f"{run.name}/{row.get('call_id')}"] = {
                    "status": row.get("status"), "prompt_tokens": usage.get("prompt_tokens"),
                    "completion_tokens": usage.get("completion_tokens"), "seconds": row.get("elapsed_seconds"),
                    "error_class": row.get("error_class")}
    return out


def attach_family_sq(wf: Workflow, fam: list[str], sq_dir: Path) -> list[dict]:
    """SI/附件在历史批次里已有的科学问题卡按件供回工作区，归属主篇任务（PI §4：不作独立论文）。"""
    out = []
    for member in fam[1:]:
        src = PILOT / wf.args.reuse_sq / f"SQ_{member}.json"
        if not src.exists():
            out.append({"member": member, "status": "SOURCE_MISSING", "source": rel(src)})
            continue
        dst = sq_dir / f"SQ_{member}.json"
        dst.write_bytes(src.read_bytes())
        body = read_json(dst) or {}
        cost = sq_cost_totals(body.get("cost") or {})
        out.append({"member": member, "status": "PASS", "source": rel(src), "sha256_16": sha(src)[:16],
                    "cards": len(body.get("cards") or []), "unresolved": len(body.get("unresolved_questions") or []),
                    "carried_llm_calls": cost["calls"],
                    "attribution": "并入主篇输入包，按 supplementary_material 标记；未当作独立论文"})
    return out


# ---------------------------------------------------------------- P05 全文理解（10 字段中文科学问题卡）
def p05(wf: Workflow):
    if not stage_gate(wf, "P05"):
        return False
    fam = doc_family(wf.ws, wf.doc)
    sq_dir = wf.ws / "sq"
    sq_dir.mkdir(parents=True, exist_ok=True)
    frozen = {}
    for name in FROZEN_ASSETS:  # 规程与模板是已冻结资产，复制进工作区供子进程读取（缺文件它自己会报错）
        src = PILOT / DEFAULT_SQ_REUSE / name
        dst = sq_dir / name
        if src.exists() and not dst.exists():
            dst.write_bytes(src.read_bytes())
        frozen[name] = file_ref(dst)
    extra = {"P5_SQ_OUT": str(sq_dir), "P5_SQ_IR_DIR": str(wf.ws / "document_ir"),
             "P5_SQ_FK_EXIT": str(wf.ws / "final_knowledge"),
             "P5_SQ_NORM_EXIT": str(wf.ws / "normalized")}
    reused5 = "P05" in wf.args.reuse
    own_batch5 = reused5 and wf.ws.resolve() in (PILOT / wf.args.reuse_sq).resolve().parents
    check_rc = None
    if reused5:
        # 复用来源落在本工作区 = 重读本轮已付费批次（花费记本轮）；落在别处 = 复用历史批次（记 cached）。
        copied = []
        for name in (f"SQ_{wf.doc}.json", f"{wf.doc}_scientific_questions.md",
                     f"{wf.doc}_scientific_questions_review.html"):
            src = PILOT / wf.args.reuse_sq / name
            if src.exists():
                (sq_dir / name).write_bytes(src.read_bytes())
                copied.append({"from": rel(src), "to": rel(sq_dir / name), "sha256_16": sha(src)[:16]})
        note = f"P05 复用 {rel(PILOT / wf.args.reuse_sq)} 的全文理解产物（CACHE_REUSE，逐件带 sha）：{len(copied)} 件。"
        rc = 0
    else:
        gate = auth_gate(wf)
        if not gate.get("reachable"):
            wf.record("P05", status="BLOCKED", auth_gate=gate, detail="同栈认证闸未通过。")
            return False
        check_rc, _ = wf.call("P05", "pilot_sq_three_docs.py", ["--stage", "check", "--doc", wf.doc],
                              extra_env=extra)
        rc1, _ = wf.call("P05", "pilot_sq_three_docs.py", ["--stage", "extract", "--doc", wf.doc],
                         extra_env=extra, paid=True, log_name="sq_extract")
        rc2, _ = wf.call("P05", "pilot_sq_three_docs.py", ["--stage", "compare", "--doc", wf.doc],
                         extra_env=extra, paid=True, log_name="sq_compare")
        rc, _ = wf.call("P05", "pilot_sq_three_docs.py", ["--stage", "render", "--doc", wf.doc],
                        extra_env=extra, log_name="sq_render")
        rc = max(rc1, rc2, rc)
        note = None
    members = attach_family_sq(wf, fam, sq_dir)
    member_calls = sum(x.get("carried_llm_calls", 0) for x in members if x.get("status") == "PASS")
    data = read_json(sq_dir / f"SQ_{wf.doc}.json") or {}
    cards = data.get("cards") or []
    cost = data.get("cost") or {}
    sq_cost = sq_cost_totals(cost)
    run_cost = sq_run_cost(sq_dir, wf.doc)
    if reused5 and not own_batch5:
        wf.add_cost("P05", cached_calls=sq_cost["calls"] + member_calls,
                    cached_note=f"全文理解产物来自 {wf.args.reuse_sq} 的历史批次清单，本轮 0 次调用")
        cost_face = "产物 cost 块（历史批次自报）"
    else:
        billed = run_cost if run_cost["calls"] else sq_cost
        wf.add_cost("P05", calls=billed["calls"], prompt=billed["prompt"],
                    completion=billed["completion"], wall=billed["wall"],
                    cached_calls=member_calls,
                    cached_note="供回的 SI/附件科学问题卡自带的历史调用数，不计入本轮花费",
                    note=("本轮已完成的付费批次，此次只重读产物刷新读数，未再发起调用" if own_batch5 else None))
        cost_face = "逐调用台账（run 目录）" if run_cost["calls"] else "产物 cost 块"
    read_gaps = [{"call_id": k, "error_class": v.get("error_class")} for k, v in run_cost["detail"].items()
                 if v.get("error_class")]
    wf.record("P05", status="PASS" if rc == 0 and cards else "FAILED",
              provenance="CACHE_REUSE" if (reused5 and not own_batch5) else "FRESH",
              module="pilot_sq_three_docs.py --stage check,extract,compare,render --doc",
              template=data.get("template"), frozen_assets=frozen, notes=[note] if note else [],
              check_rc=check_rc, cost_face=cost_face, sq_cost_detail=sq_cost["detail"],
              run_cost=run_cost["detail"], run_cost_runs=run_cost["runs"],
              read_gaps=read_gaps, independence=(data.get("independence") or {}).get("verdict"),
              supplementary_members=members,
              artifacts={"sq_json": file_ref(sq_dir / f"SQ_{wf.doc}.json"),
                         "sq_md": file_ref(sq_dir / f"{wf.doc}_scientific_questions.md"),
                         "sq_html": file_ref(sq_dir / f"{wf.doc}_scientific_questions_review.html")},
              counts={"cards": len(cards),
                      "member_cards": {x["member"]: x.get("cards") for x in members},
                      "by_kind": dict(collections.Counter(c.get("question_kind") for c in cards)),
                      "unresolved": len(data.get("unresolved_questions") or [])})
    return bool(cards)


# ---------------------------------------------------------------- 阶段门（前置产物 + 付费批准）
def stage_gate(wf: Workflow, stage: str) -> bool:
    """门在入口侧，不改上游模块口径：缺前置产物 → BLOCKED；付费阶段未批准 → BLOCKED。"""
    if wf.args.dry_run:
        return True          # 干跑不执行子进程，产物面必空：此处的目的就是拼装命令，不判产物
    unmet = [d for d in NEEDS.get(stage, ())
             if (wf.ledger["stages"].get(d) or {}).get("status") not in OK_STATES]
    if unmet:
        wf.record(stage, status="BLOCKED", unmet=unmet,
                  detail="前置阶段没有可下游使用的产物：" + "、".join(unmet) +
                         "（状态见台账）。本阶段未运行——不拿空产物冒充已核查。")
        return False
    if stage in PAID and not wf.args.allow_llm and stage not in wf.args.reuse and not wf.args.dry_run:
        wf.record(stage, status="BLOCKED",
                  detail=f"{stage} 需要真实抽取但未给 --allow-llm，且未列入 --reuse。付费阶段不由入口自行开启。")
        return False
    return True


# ---------------------------------------------------------------- P07 全文知识档案（P03.1：K01–K12 逐项实填）
def p031_cost(out_dir: pathlib.Path) -> dict:
    """P03.1 的花费权威面是 runs/<run_id>/call_ledger.json 的逐调用记录。

    续跑会把已落盘的调用重记成 SKIPPED_ALREADY_ON_DISK（无 usage）：那是上一轮付过的费，
    既不能算本轮花费，也不能因此把本轮读成 0 次调用。
    """
    out = {"calls": 0, "prompt": 0, "completion": 0, "wall": 0.0, "detail": {}, "runs": [], "resumed": 0}
    if not (out_dir / "runs").is_dir():
        return out
    for run in sorted(p for p in (out_dir / "runs").glob("run_*") if p.is_dir()):
        out["runs"].append(run.name)
        for row in (read_json(run / "call_ledger.json") or {}).get("calls") or []:
            key = f"{run.name}/{row.get('call_id')}"
            usage = row.get("usage") or {}
            out["detail"][key] = {"status": row.get("status"), "kind": row.get("kind"),
                                  "prompt_tokens": usage.get("prompt_tokens"),
                                  "completion_tokens": usage.get("completion_tokens"),
                                  "seconds": row.get("elapsed_seconds"),
                                  "finish_reason": row.get("finish_reason"),
                                  "usage_unavailable": row.get("usage_unavailable")}
            if row.get("status") == "SKIPPED_ALREADY_ON_DISK":
                out["resumed"] += 1
                continue
            out["calls"] += 1
            out["prompt"] += int(usage.get("prompt_tokens") or 0)
            out["completion"] += int(usage.get("completion_tokens") or 0)
            out["wall"] += float(row.get("elapsed_seconds") or 0)
    out["wall"] = round(out["wall"], 1)
    return out


def p07(wf: Workflow):
    doc = wf.doc
    fam = doc_family(wf.ws, doc)
    if not stage_gate(wf, "P07"):
        return False
    si = fam[1] if len(fam) > 1 else ""
    out = wf.ws / "p031_fulltext"
    strict_stage = wf.ws / "_work" / "p031_stage"
    fusion = wf.ws / "_work" / "p031_fusion_stage"
    roles = role_map(wf.ws)
    extra = {
        "P5_P031_DOC": doc, "P5_P031_SI_DOC": si, "P5_P031_PREFIX": doc,
        "P5_P031_OUT": out, "P5_P031_STAGE": strict_stage, "P5_P031_FUSION_STAGE": fusion,
        "P5_P031_P02_EXIT": wf.ws / "final_knowledge",
        "P5_P031_EPISTEMIC": wf.ws / "epistemic_seven" / "epistemic_seven_items.jsonl",
        "P5_P031_IR_DIR": wf.ws / "document_ir",
        "P5_P031_ROUTE_PLAN": wf.ws / "route_plans" / f"{doc}_route_plan.json",
        "P5_P031_REF_FACTS": PILOT / "input" / "u12a_reference" / f"facts_{doc}.json",
        "P5_P031_OUTPUT_DIR": wf.ws.name,
        # 严格层底块必须来自本篇工作区的 run 清单：不钉就用默认的历史批次，血缘会串篇。
        "P5_U12C_SOURCE_ROOT": wf.ws, "P5_U12C_STAGE": fusion,
    }
    for did, row in roles.items():
        src = row.get("source_file")
        if not src:
            continue
        if did == doc:
            extra["P5_P031_PDF"] = PILOT / src
        elif si and did == si:
            extra["P5_P031_SI_FILE"] = PILOT / src
    layers = local_layers(wf)
    if layers["first"]:
        extra["P5_U12C_FIRST"] = layers["first"]
    if layers["repair"]:
        extra["P5_U12C_REPAIR"] = layers["repair"]

    rc, tail = wf.call("P07", "pilot_p03_fu003_fulltext.py", ["--stage", "inputs"],
                       extra_env=extra, log_name="p031_inputs")
    inputs = read_json(out / "inputs_manifest.json") or {}
    problems = inputs.get("problems") or []
    if rc != 0 and not wf.args.dry_run:
        wf.record("P07", status="FAILED", provenance="FRESH", rc=rc, tail=tail[-500:],
                  detail="P03.1 输入就位核验未通过，付费与收口都不发起（不用缺输入冒充已填充）。",
                  problems=problems, env=sorted(extra))
        return False

    rc2, tail2 = wf.call("P07", "pilot_p03_fu003_fulltext.py", ["--stage", "plan"],
                         extra_env=extra, log_name="p031_plan")
    plan = read_json(out / "plan_manifest.json") or {}
    if not wf.args.dry_run and (rc2 != 0 or plan.get("result") != "PLAN_OK"):
        wf.record("P07", status="FAILED", provenance="FRESH", rc=rc2, tail=tail2[-500:],
                  detail="P03.1 阅读计划未通过自检，停止发真实调用（plan 门在上游模块里，不放宽）。",
                  plan_problems=plan.get("problems") or [], env=sorted(extra))
        return False

    runs_dir = out / "runs"
    prior_runs = sorted(p for p in runs_dir.glob("run_*") if p.is_dir()) if runs_dir.is_dir() else []
    resume_run = None if wf.args.force_new_run else (prior_runs[-1] if prior_runs else None)
    skipped7 = "P07" in wf.args.reuse and not wf.args.allow_llm
    if skipped7 and not resume_run:
        wf.record("P07", status="BLOCKED",
                  detail=f"--reuse P07 要求工作区已有全文抽取 run，{rel(runs_dir)} 为空；不给 --allow-llm 就不新发起付费。")
        return False
    run_rc, run_tail = 0, ""
    if not skipped7:
        gate = auth_gate(wf)
        if not gate.get("reachable"):
            wf.record("P07", status="BLOCKED", auth_gate=gate, detail="同栈认证闸未通过。", env=sorted(extra))
            return False
        argv = ["--stage", "run"] + (["--run-dir", str(resume_run)] if resume_run else [])
        run_rc, run_tail = wf.call("P07", "pilot_p03_fu003_fulltext.py", argv, paid=True,
                                   extra_env=extra, log_name="p031_run")
    rc3, tail3 = wf.call("P07", "pilot_p03_fu003_fulltext.py", ["--stage", "register"],
                         extra_env=extra, log_name="p031_register")

    cost = p031_cost(out)
    wf.add_cost("P07", calls=cost["calls"], prompt=cost["prompt"], completion=cost["completion"],
                wall=cost["wall"],
                note=("续跑：已落盘的 " + str(cost["resumed"]) + " 次调用不重复计费，本轮只发缺的部分"
                      if resume_run else None))
    arch = read_json(out / f"{doc}_complete_knowledge.json") or {}
    facts = arch.get("counts") or {}
    self_check = read_json(out / "_p03_self_check.json") or {}
    red = [c.get("id") for c in self_check.get("checks") or [] if c.get("verdict") == "FAIL"]
    graph_stats = (read_json(out / f"{doc}_knowledge_graph.json") or {}).get("stats") or {}
    ok = rc3 == 0 and bool(arch) and run_rc == 0
    wf.record("P07", status="DRY_RUN" if wf.args.dry_run else ("PASS" if ok else "FAILED"),
              provenance="FRESH", module="pilot_p03_fu003_fulltext.py --stage inputs,plan,run,register",
              rc={"inputs": rc, "plan": rc2, "run": run_rc, "register": rc3},
              env=sorted(extra), pinned_lineage={k: str(v) for k, v in extra.items() if k.startswith("P5_U12C")},
              si_member=si or "NONE（该篇无 SI 交付件，SI 侧读入面按 0 计，不补造）",
              resume_run=str(resume_run.name) if resume_run else None,
              inputs_problems=problems, plan_calls=len(plan.get("calls") or []),
              self_check={"checks": len(self_check.get("checks") or []), "fail": red,
                          "summary": self_check.get("summary")},
              tail=(run_tail + "\n" + tail3)[-500:],
              artifacts={n: file_ref(out / f) for n, f in (
                  ("complete_knowledge", f"{doc}_complete_knowledge.json"),
                  ("coverage_csv", f"{doc}_coverage.csv"),
                  ("knowledge_graph", f"{doc}_knowledge_graph.json"),
                  ("knowledge_tables_xlsx", f"{doc}_knowledge_tables.xlsx"),
                  ("scientific_cognition_md", f"{doc}_scientific_cognition.md"),
                  ("wiki_md", f"{doc}_wiki.md"), ("self_check", "_p03_self_check.json"))},
              strict_layer={n: file_ref(strict_stage / n) for n in
                            ("records.jsonl", "relations.jsonl", "candidate_relations.jsonl",
                             "unresolved.jsonl", "evidence.jsonl", "judgements.jsonl")},
              cost_face="runs/<run_id>/call_ledger.json 逐调用面",
              counts={"judged_items": facts.get("items_total") or facts.get("judged_items"),
                      "items_valid": facts.get("items_valid"), "items_failed": facts.get("items_failed"),
                      "base_records": facts.get("base_records"), "base_relations": facts.get("base_relations"),
                      "fused_records": facts.get("fused_records"), "fused_relations": facts.get("fused_relations"),
                      "p03_strict_nodes": graph_stats.get("p03_nodes"),
                      "p03_strict_relations": facts.get("p03_strict_relations"),
                      "candidate_relations": facts.get("candidate_relations"),
                      "anchors_claimed": facts.get("anchors_claimed"), "anchors_verified": facts.get("anchors_verified"),
                      "not_reported_fields": facts.get("not_reported"),
                      "coverage_rollup": arch.get("coverage_rollup")},
              notes=[(f"付费续跑复用已有 run {resume_run.name}，已落盘调用 {cost['resumed']} 次未重复计费。")
                     if resume_run else "本轮新建全文抽取 run。"])
    return ok


# ---------------------------------------------------------------- P08 最终知识档案合并（P03.3）
P032_FACES = ("p032_sample_linkage", "p032_relation_audit", "p032_cognition_audit",
              "p032_reference_fact_matching", "p032_chain_completeness", "p032_gap_register")


def p08(wf: Workflow):
    doc = wf.doc
    fam = doc_family(wf.ws, doc)
    if not stage_gate(wf, "P08"):
        return False
    si = fam[1] if len(fam) > 1 else ""
    out = wf.ws / "p033_final"
    p032 = wf.ws / "p032_quality"
    extra = {"P5_P033_DOC": doc, "P5_P033_SI_DOC": si, "P5_P033_PREFIX": doc,
             "P5_P033_STAGE": wf.ws / "_work" / "p031_stage",
             "P5_P033_P031_DIR": wf.ws / "p031_fulltext",
             "P5_P033_P032_DIR": p032,
             "P5_P033_EPI_DIR": wf.ws / "epistemic_seven",
             "P5_P033_IR_DIR": wf.ws / "document_ir",
             "P033_OUT_DIR": out}
    if not p032.exists():
        # P03.2 评价面会写受保护的历史工作区且门是按 FU003 写死的分母，本轮未接入：允许缺失，但按面登记 NOT_RUN。
        extra["P5_P033_OPTIONAL"] = ",".join(P032_FACES)
    rc, tail = wf.call("P08", "pilot_p033_fu003_final.py", ["--stage", "all"], extra_env=extra)
    kn = read_json(out / "final_knowledge.json") or {}
    chk = read_json(out / "_p033_self_check.json") or {}
    # 该自检件的红项面是 red 字符串清单（无 checks/id-verdict 结构）：按不存在的键取会把红读成 0。
    red = chk.get("red") or []
    wf.add_cost("P08", note="0 次 LLM 调用：合并/审查页/自检全部离线重算上游产物")
    wf.record("P08", status="DRY_RUN" if wf.args.dry_run else ("PASS" if rc == 0 and kn else "FAILED"),
              provenance="FRESH",
              module="pilot_p033_fu003_final.py --stage all", rc=rc, tail=tail[-500:], env=sorted(extra),
              # 该模块只有 merge/html/check 三阶段，从不写 FINAL_REPORT.md（历史那份出自 pilot_fu003_e2e.py）。
              # 不点名的话 exists=False 会被读成渲染失败或能力缺口，而统一链的报告件其实在 ws/FINAL_REPORT.md。
              final_report_face=("artifacts.final_report=False 是产物归属差异不是失败："
                                 "p033 模块 --stage all 只跑 merge/html/check，不产 FINAL_REPORT.md；"
                                 "统一链的单篇最终报告由 P06 写 "
                                 f"{rel(wf.ws / 'FINAL_REPORT.md')}，P08 三件交付为 "
                                 f"{doc}_final_review.html / _p033_self_check.json / final_knowledge.json+四张 CSV"),
              p032_face=("PRESENT" if p032.exists() else
                         "NOT_RUN（P03.2 科学质量评价未接入统一链：它会写受保护的 output_s027，"
                         "且判据门是 FU003 写死分母）→ 六个评价维度按缺失声明，不当 0 值使用"),
              self_check={"red_rows": len(red), "red": red[:12], "notes": (chk.get("notes") or [])[:6],
                          "judgement_ledger": chk.get("judgement_ledger"),
                          "strict_relations_empty_object_ref": chk.get("strict_relations_empty_object_ref"),
                          "html": chk.get("html")},
              artifacts={n: file_ref(out / f) for n, f in (
                  ("final_knowledge", "final_knowledge.json"), ("final_records_csv", "final_records.csv"),
                  ("final_relations_csv", "final_relations.csv"), ("final_evidence_csv", "final_evidence.csv"),
                  ("final_insights_csv", "final_insights.csv"),
                  ("review_html", f"{doc}_final_review.html"), ("self_check", "_p033_self_check.json"),
                  ("final_report", "FINAL_REPORT.md"))},
              counts=kn.get("counts") or {})
    return rc == 0 and bool(kn)


# ---------------------------------------------------------------- P09 规范化整理（NORM-P01～P04）
def p09(wf: Workflow):
    doc = wf.doc
    fam = doc_family(wf.ws, doc)
    if not stage_gate(wf, "P09"):
        return False
    si = fam[1] if len(fam) > 1 else ""
    out = wf.ws / "normalized"
    extra = {"P5_NORM_DOC": doc, "P5_NORM_SI_DOC": si, "P5_NORM_PREFIX": doc,
             "P5_NORM_ROOT": wf.ws, "P5_NORM_STAGE_DIR": wf.ws / "_work" / "p031_stage",
             "P5_NORM_FULLTEXT_DIR": wf.ws / "p031_fulltext", "P5_NORM_P033_DIR": wf.ws / "p033_final",
             "P5_NORM_P032_DIR": wf.ws / "p032_quality", "P5_NORM_LEGACY_ENT_DIR": wf.ws / "entities",
             "P5_NORM_LEGACY_FK_DIR": wf.ws / "final_knowledge",
             "P5_NORM_SEVEN_DIR": wf.ws / "epistemic_seven", "P5_NORM_IR_DIR": wf.ws / "document_ir",
             "P5_NORM_OUT_DIR": out}
    per = {}
    for st in ("p01", "p02", "p03", "p04"):
        rc, tail = wf.call("P09", "pilot_norm_fu003.py", ["--stage", st], extra_env=extra,
                           log_name=f"norm_{st}")
        per[st] = {"rc": rc, "tail": tail[-400:]}
    wf.add_cost("P09", note="0 次 LLM 调用：规范化/归并/分类复核/关系链条整理都是离线规则与回盘核对")
    red = [k for k, v in per.items() if v["rc"] != 0]
    wf.record("P09", status="DRY_RUN" if wf.args.dry_run else ("PASS" if not red else "PASS_WITH_FINDINGS"),
              provenance="FRESH",
              module="pilot_norm_fu003.py --stage p01,p02,p03,p04（每阶段内部重算前序，产物逐件落盘）",
              env=sorted(extra), per_stage=per, gate_red=red,
              detail=("干跑：只拼装 norm 命令，未执行，四阶段闸门结论未观测" if wf.args.dry_run else
                      ("闸门报红阶段：" + "、".join(red) + "（红因留在 runs/P09_norm_*.log，"
                       "不放宽判据、不改期望值消红）") if red else "四阶段闸门全绿"),
              artifacts={n: file_ref(out / f) for n, f in (
                  ("entity_registry", "entity_registry.json"), ("entity_mapping_csv", "entity_mapping.csv"),
                  ("canonical_facts", "canonical_facts.jsonl"), ("canonical_relations", "canonical_relations.jsonl"),
                  ("cognition_knowledge", "cognition_knowledge.jsonl"),
                  ("fact_conflicts", "fact_conflicts.csv"), ("sample_chains", "sample_experiment_chains.csv"),
                  ("relation_candidates", "relation_candidates.csv"),
                  ("final_knowledge_v2", "final_knowledge_v2.json"),
                  ("final_report_v2", "FINAL_NORMALIZATION_REPORT.md"))},
              counts={"entity_mapping_rows": csv_rows(out / "entity_mapping.csv"),
                      "canonical_facts": file_ref(out / "canonical_facts.jsonl").get("rows"),
                      "canonical_relations": file_ref(out / "canonical_relations.jsonl").get("rows"),
                      "cognition_items": file_ref(out / "cognition_knowledge.jsonl").get("rows"),
                      "fact_conflicts": csv_rows(out / "fact_conflicts.csv"),
                      "sample_chains": csv_rows(out / "sample_experiment_chains.csv"),
                      "relation_candidates": csv_rows(out / "relation_candidates.csv")})
    return bool(read_json(out / "final_knowledge_v2.json"))


# ---------------------------------------------------------------- P10 候选关系分层与开放关系准入
def p10(wf: Workflow):
    doc = wf.doc
    if not stage_gate(wf, "P10"):
        return False
    dest = wf.ws / "open_knowledge"
    layers = local_layers(wf)
    extra = {"P5_ORA_ROOT": wf.ws, "P5_ORA_DEST": dest,
             "P5_ORA_FACT_DIR": PILOT / "s027_real_objects"}
    if layers["first"]:
        extra["P5_ORA_FIRST_RUN"] = wf.ws / "llm_extractions" / layers["first"]
    if layers["repair"]:
        extra["P5_ORA_REPAIR_RUNS"] = wf.ws / "auto_recovery" / layers["repair"]
    payload_present = bool(layers["first"])
    if not payload_present and not wf.args.dry_run:
        wf.record("P10", status="BLOCKED",
                  detail="工作区里没有可认血缘的首抽 run 目录（llm_extractions/llm_run_*），"
                         "分层需要一个明确的关系来源面，不拿历史批次冒充本篇。")
        return False
    rc, tail = wf.call("P10", "pilot_open_relation_admission.py", [], extra_env=extra)
    man = read_json(dest / "open_knowledge_manifest.json") or {}
    wf.add_cost("P10", note="0 次 LLM 调用：分层与准入是对已有 payload/严格出口的离线重放")
    self_checks = man.get("self_checks") or {}
    wf.record("P10", status="DRY_RUN" if wf.args.dry_run else ("PASS" if rc == 0 else "FAILED"), provenance="FRESH",
              module="pilot_open_relation_admission.py（无 CLI，靠 P5_ORA_* 定位本篇）",
              rc=rc, tail=tail[-500:], env=sorted(extra),
              payload_face={"first": layers["first"], "repair": layers["repair"]},
              controls={"阳性对照（无依据同现不得成边）": self_checks.get("positive_control_no_cooccurrence"),
                        "阴性对照（出口合法关系不得打成 OPEN）": self_checks.get("negative_control_existing_exit_relation"),
                        "IR 装载失败": self_checks.get("ir_load_failures"),
                        "自称 EXPLICIT 但端点未逐字回盘": self_checks.get(
                            "explicit_without_verbatim_endpoint_quote")},
              artifacts={n: file_ref(dest / f) for n, f in (
                  ("open_relations", "open_relations.jsonl"), ("candidate_links", "candidate_links.jsonl"),
                  ("admission_ledger", "relation_admission_ledger.jsonl"),
                  ("manifest", "open_knowledge_manifest.json"))},
              counts={"before": man.get("before"), "after": man.get("after")})
    return rc == 0 and bool(man)


# ------------------------------------------- P06 读入面：新接入三层从本篇盘上现算
def archive_face(wf: Workflow) -> dict:
    """P03.1 全文知识档案面（K01–K12 逐项实填）：条数/判定/锚点一律回档案 JSON 重算。"""
    out = wf.ws / "p031_fulltext"
    arch = read_json(out / f"{wf.doc}_complete_knowledge.json")
    if not arch:
        return {"present": False, "dir": rel(out),
                "detail": "P07 未在本工作区产出全文档案（状态与原因见 runs/workflow_ledger.json 的 P07）"}
    items, field_status, mods, rej_ids = [], collections.Counter(), [], set()
    for mod in arch.get("modules") or []:
        fields = mod.get("fields") or []
        mods.append({"id": mod.get("id"), "name": mod.get("name"), "fields": len(fields),
                     "filled_by_p03": sum(1 for f in fields if f.get("p03_status") == "FILLED_BY_P03"),
                     "not_reported_notes": sum(len(f.get("not_reported") or []) for f in fields)})
        for fld in fields:
            field_status[fld.get("p03_status") or "UNSET"] += 1
            for it in fld.get("p03_items") or []:
                items.append(dict(it, k_module=mod.get("id"), k_field=fld.get("field")))
            rej_ids.update(it.get("item_id") for it in fld.get("p03_rejected") or [] if it.get("item_id"))
    open_rows = arch.get("not_in_strict_layer") or []
    chk = read_json(out / "_p03_self_check.json") or {}
    # 条目守恒：判定面 = 字段内嵌卡片 + 字段剔除行 + 只在未进严格层开放行登记的条目（三者互斥）
    emb_ids = {i.get("item_id") for i in items if i.get("item_id")}
    open_only = [r for r in open_rows
                 if r.get("item_id") and r.get("item_id") not in emb_ids and r.get("item_id") not in rej_ids]
    judged = (arch.get("counts") or {}).get("items_judged")
    reconcile = {"items_judged": judged, "embedded": len(items), "rejected_rows": len(rej_ids),
                 "open_row_only": len(open_only),
                 "open_row_only_reasons": dict(collections.Counter(
                     str(r.get("reason") or "NO_REASON_RECORDED") for r in open_only)),
                 "sum_three_faces": len(items) + len(rej_ids) + len(open_only)}
    reconcile["conserves"] = isinstance(judged, int) and reconcile["sum_three_faces"] == judged
    return {"present": True, "dir": rel(out), "template_id": arch.get("template_id"),
            "template_sha16": arch.get("template_sha16"), "schema_version": arch.get("schema_version"),
            "fusion_semantics": arch.get("fusion_semantics"), "modules": mods,
            "field_status": dict(field_status), "items": items,
            "items_total": len(items), "reconcile": reconcile,
            "verdicts": dict(collections.Counter(i.get("verdict") for i in items)),
            "by_origin": dict(collections.Counter(i.get("origin") for i in items)),
            "anchors_claimed": sum(int(i.get("elements_claimed") or 0) for i in items),
            "anchors_verified": sum(int(i.get("elements_verified") or 0) for i in items),
            "open_rows": len(open_rows), "open_row_list": open_rows,
            "open_reasons": dict(collections.Counter(
                str(r.get("reason") or r.get("strict_gate") or "NO_REASON_RECORDED") for r in open_rows)),
            "candidate_relations": len(arch.get("candidate_relations") or []),
            "candidate_list": arch.get("candidate_relations") or [],
            "coverage_rollup": arch.get("coverage_rollup") or {},
            "counts": arch.get("counts") or {},
            "self_check_fail": [c.get("id") for c in chk.get("checks") or [] if c.get("verdict") == "FAIL"],
            "artifacts": {n: file_ref(out / f) for n, f in (
                ("complete_knowledge", f"{wf.doc}_complete_knowledge.json"),
                ("knowledge_tables_xlsx", f"{wf.doc}_knowledge_tables.xlsx"),
                ("knowledge_graph", f"{wf.doc}_knowledge_graph.json"),
                ("scientific_cognition_md", f"{wf.doc}_scientific_cognition.md"),
                ("wiki_md", f"{wf.doc}_wiki.md"), ("coverage_csv", f"{wf.doc}_coverage.csv"))}}


def norm_face(wf: Workflow) -> dict:
    """NORM-P01～P04 规范化面：回 final_knowledge_v2.json 取计数，闸门回 entity_registry.json。"""
    out = wf.ws / "normalized"
    v2 = read_json(out / "final_knowledge_v2.json")
    if not v2:
        return {"present": False, "dir": rel(out),
                "detail": "P09 未产出规范化档案 v2（状态与红因见台账 P09.per_stage 与 runs/P09_norm_*.log）"}
    reg = read_json(out / "entity_registry.json") or {}
    gates = reg.get("gates") or {}
    return {"present": True, "dir": rel(out), "archive_id": v2.get("archive_id"),
            "counts": v2.get("counts") or {}, "rules": sorted((v2.get("rules") or {}).keys()),
            "gate_fail": gates.get("fail") or [],
            "entity_layers": dict(collections.Counter(e.get("canonical_layer") for e in v2.get("entities") or [])),
            "relation_status": dict(collections.Counter(r.get("status") for r in v2.get("relations") or [])),
            "fact_merge_status": dict(collections.Counter(f.get("merge_status") for f in v2.get("facts") or [])),
            "cognition_changes": len(v2.get("cognition_classification_changes") or []),
            "chains": len(v2.get("chains") or []), "conflicts": len(v2.get("fact_conflicts") or []),
            "artifacts": {n: file_ref(out / f) for n, f in (
                ("final_knowledge_v2", "final_knowledge_v2.json"),
                ("final_report_v2", "FINAL_NORMALIZATION_REPORT.md"),
                ("canonical_facts", "canonical_facts.jsonl"),
                ("canonical_relations", "canonical_relations.jsonl"),
                ("cognition_knowledge", "cognition_knowledge.jsonl"),
                ("entity_mapping_csv", "entity_mapping.csv"),
                ("sample_chains_csv", "sample_experiment_chains.csv"),
                ("fact_conflicts_csv", "fact_conflicts.csv"),
                ("relation_candidates_csv", "relation_candidates.csv"))}}


def open_face(wf: Workflow) -> dict:
    """P10 候选关系分层面：回 manifest 取 before/after 与对照，不取台账。"""
    dest = wf.ws / "open_knowledge"
    man = read_json(dest / "open_knowledge_manifest.json")
    if not man:
        return {"present": False, "dir": rel(dest),
                "detail": "P10 未产出分层视图（缺本篇首抽 payload 血缘时按 BLOCKED 记录，不拿历史批次冒充）"}
    return {"present": True, "dir": rel(dest), "before": man.get("before") or {},
            "after": man.get("after") or {}, "rules": man.get("rules") or {},
            "inputs": {k: v for k, v in (man.get("inputs") or {}).items() if k != "document_ir"},
            "controls": (man.get("self_checks") or {}),
            "artifacts": {n: file_ref(dest / f) for n, f in (
                ("open_relations", "open_relations.jsonl"), ("candidate_links", "candidate_links.jsonl"),
                ("admission_ledger", "relation_admission_ledger.jsonl"),
                ("manifest", "open_knowledge_manifest.json"))}}


# ---------------------------------------------------------------- P06 统一档案 + 审查 HTML
def p06(wf: Workflow):
    doc = wf.doc
    fam = doc_family(wf.ws, doc)
    roles = role_map(wf.ws)
    exit_rows = load_exit(wf, fam)
    ent = [r for r in read_jsonl(wf.ws / "entities" / "unified_entities.jsonl") if r.get("document_id") in fam]
    facts = [r for r in read_jsonl(wf.ws / "entities" / "science_facts.jsonl") if r.get("document_id") in fam]
    seven = [r for r in read_jsonl(wf.ws / "epistemic_seven" / "epistemic_seven_items.jsonl")
             if r.get("document_id") in fam]
    seven_status = read_jsonl(wf.ws / "epistemic_seven" / "epistemic_seven_category_status.jsonl")
    seven_rejected = read_jsonl(wf.ws / "epistemic_seven" / "epistemic_seven_rejected.jsonl")
    sq = read_json(wf.ws / "sq" / f"SQ_{doc}.json") or {}
    sq_pkg = []
    for member in fam[1:]:
        body = read_json(wf.ws / "sq" / f"SQ_{member}.json") or {}
        if not body.get("cards"):
            continue
        sq_pkg.append({"member": member,
                       "source_role": (roles.get(member) or {}).get("role") or "supplementary_material",
                       "source_file": (roles.get(member) or {}).get("source_file"),
                       "template": body.get("template"), "cards": body["cards"],
                       "unresolved_questions": body.get("unresolved_questions") or [],
                       "attribution": "归属本输入包，不作为独立论文；产物为历史批次供回"})
    sq = {**sq, "package_member_cards": sq_pkg}
    member_card_total = sum(len(x["cards"]) for x in sq_pkg)
    inp = read_json(wf.ws / "p01_input_report.json") or {}
    arc, nrm, opn = archive_face(wf), norm_face(wf), open_face(wf)

    def stage_face(*stages) -> str:
        return " · ".join(f"{s} {(wf.ledger['stages'].get(s) or {}).get('status') or '未执行'}"
                          f"/{(wf.ledger['stages'].get(s) or {}).get('provenance') or '-'}" for s in stages)

    def tag(row):
        d = row.get("document_id")
        out = dict(row)
        out["package_document_id"] = doc
        out["source_role"] = (roles.get(d) or {}).get("role") or ("supplementary_material"
                                                                  if str(d or "").endswith("SI1") else "main")
        out["source_file"] = (roles.get(d) or {}).get("source_file")
        return out

    def tag_anchor_row(row):
        d = row.get("document_id") or next((a.get("document_id") for a in (row.get("anchors") or [])
                                           if isinstance(a, dict) and a.get("document_id")), None)
        if not d:
            for el in (row.get("elements") or []):
                head = str(el).split("_")[0]
                if head in fam:
                    d = head
                    break
        return tag({**row, "document_id": d or doc})

    refs = {
        "final_entities.jsonl": write_jsonl(wf.ws / "final_entities.jsonl", [tag(r) for r in ent]),
        "final_facts.jsonl": write_jsonl(wf.ws / "final_facts.jsonl", [tag(r) for r in facts]),
        "final_relations.jsonl": write_jsonl(wf.ws / "final_relations.jsonl", [tag(r) for r in exit_rows["relations"]]),
        "final_evidence.jsonl": write_jsonl(wf.ws / "final_evidence.jsonl", [tag(r) for r in exit_rows["evidence"]]),
        "final_cognition.jsonl": write_jsonl(wf.ws / "final_cognition.jsonl", [tag(r) for r in seven]),
        "final_scientific_questions.json": write_json(wf.ws / "final_scientific_questions.json", {
            "document_id": doc, "template": sq.get("template"), "cards": sq.get("cards") or [],
            "unresolved_questions": sq.get("unresolved_questions") or [],
            "observations_by_kind": sq.get("observations_by_kind"), "counts": sq.get("counts"),
            "independence": sq.get("independence"), "comparison": sq.get("comparison"),
            "cost": sq.get("cost"), "self_checks": sq.get("self_checks"),
            "package_member_cards": sq_pkg,
            "provenance": (wf.ledger["stages"].get("P05") or {}).get("provenance")}),
    }
    if arc.get("present"):
        refs["final_fulltext_items.jsonl"] = write_jsonl(wf.ws / "final_fulltext_items.jsonl",
                                                         [tag_anchor_row(r) for r in arc["items"]])
        refs["final_fulltext_open_rows.jsonl"] = write_jsonl(wf.ws / "final_fulltext_open_rows.jsonl",
                                                             [tag_anchor_row(r) for r in arc["open_row_list"]])
        refs["final_candidate_relations.jsonl"] = write_jsonl(wf.ws / "final_candidate_relations.jsonl",
                                                              arc["candidate_list"])
    if nrm.get("present"):
        refs["final_canonical_facts.jsonl"] = write_jsonl(
            wf.ws / "final_canonical_facts.jsonl",
            read_jsonl(wf.ws / "normalized" / "canonical_facts.jsonl"))
        refs["final_canonical_relations.jsonl"] = write_jsonl(
            wf.ws / "final_canonical_relations.jsonl",
            read_jsonl(wf.ws / "normalized" / "canonical_relations.jsonl"))
    if opn.get("present"):
        refs["final_open_relations.jsonl"] = write_jsonl(
            wf.ws / "final_open_relations.jsonl", read_jsonl(wf.ws / "open_knowledge" / "open_relations.jsonl"))

    categories = {
        "A_结构化科研知识": {
            "records": len(exit_rows["records"]),
            "record_type_census": dict(collections.Counter(r.get("record_type") for r in exit_rows["records"])),
            "information_status": dict(collections.Counter(r.get("information_status") or "UNSET"
                                                           for r in exit_rows["records"])),
            "values_with_unit_and_evidence": sum(1 for r in exit_rows["records"] if (r.get("fields") or {}) and r.get("anchors")),
            "provenance": (wf.ledger["stages"].get("P02") or {}).get("provenance")},
        "B_科学知识图谱": {
            "entities": len(ent), "facts": len(facts), "strict_relations": len(exit_rows["relations"]),
            "entity_layers": dict(collections.Counter(r.get("entity_layer") for r in ent)),
            "sample_preparation_characterisation_performance_chains": sample_chain_counts(ent, facts, exit_rows["relations"]),
            "possible_duplicate_links": file_ref(wf.ws / "entities" / "duplicate_candidate_links.jsonl").get("rows"),
            "relation_layers": {"明确（严格出口）": len(exit_rows["relations"]),
                                "上下文/候选": ({"开放关系文件行（STANDARD+OPEN 全量）": opn["artifacts"]["open_relations"].get("rows"),
                                                "其中 OPEN 层（Schema 无法表达）": (opn.get("after") or {}).get("open_relations"),
                                                "其中标准恢复但不在出口": (opn.get("after") or {}).get("standard_recovered_not_yet_in_exit"),
                                                "候选关联边": opn["artifacts"]["candidate_links"].get("rows"),
                                                "准入台账": opn["artifacts"]["admission_ledger"].get("rows")}
                                               if opn.get("present") else
                                               "NOT_PRODUCED：" + str(opn.get("detail"))),
                                "未解决": len(exit_rows["unresolved"])},
            "provenance": "P03 pilot_entity_fusion（0 次 LLM）"},
        "C_七类科研认知": {
            "items": len(seven), "valid": sum(1 for i in seven if i.get("verdict") == "VALID"),
            "rejected": len(seven_rejected),
            "by_category": dict(collections.Counter(i.get("category") for i in seven)),
            "information_status": {r.get("category"): r.get("information_status") for r in seven_status},
            "provenance": (wf.ledger["stages"].get("P04") or {}).get("provenance")},
        "D_大模型全文理解": {
            "cards": len(sq.get("cards") or []),
            "by_kind": dict(collections.Counter(c.get("question_kind") for c in sq.get("cards") or [])),
            "unresolved": len(sq.get("unresolved_questions") or []),
            "member_cards": {x["member"]: {"cards": len(x["cards"]),
                                           "unresolved": len(x["unresolved_questions"]),
                                           "source_role": x["source_role"]} for x in sq_pkg},
            "template": sq.get("template"),
            "provenance": (wf.ledger["stages"].get("P05") or {}).get("provenance")},
        "E_证据与知识缺口": {
            "evidence_rows": len(exit_rows["evidence"]),
            "anchor_found_in_ir": sum(1 for e in exit_rows["evidence"] if e.get("element_found_in_ir")),
            "anchor_citable_in_chunk": sum(1 for e in exit_rows["evidence"] if e.get("element_in_chunk_citable_set")),
            "unresolved_rows": len(exit_rows["unresolved"]),
            "unresolved_reasons": dict(collections.Counter(
                str((r.get("row") or {}).get("reason") or (r.get("strict_gate") if isinstance(r.get("strict_gate"), str)
                                                         else None) or "NO_REASON_RECORDED")
                for r in exit_rows["unresolved"])),
            "source_gaps": [k for k, v in (inp.get("source_status") or {}).items() if v == "SOURCE_MISSING"],
            "table_gap": inp.get("table_gap_diagnosis"),
            "provenance": stage_face("P02", "P03", "P05") + "（严格出口层投影）"},
        "F_全文知识档案_K01-K12": ({**{k: v for k, v in arc.items()
                                       if k not in ("items", "open_row_list", "candidate_list")},
                                  "provenance": stage_face("P07")}
                                  if arc.get("present") else
                                  {"present": False, "detail": arc.get("detail"),
                                   "provenance": stage_face("P07")}),
        "G_规范化与候选分层": {
            "normalization": (nrm if nrm.get("present") else {"present": False, "detail": nrm.get("detail")}),
            "open_relations": (opn if opn.get("present") else {"present": False, "detail": opn.get("detail")}),
            "merged_archive": file_ref(wf.ws / "p033_final" / "final_knowledge.json"),
            "provenance": stage_face("P08", "P09", "P10")},
    }
    profile = {
        "profile_id": f"{doc}-single-doc-v1", "document_id": doc, "generated_at": now(),
        "workflow": {"entry": rel(SCRIPT), "workspace": rel(wf.ws), "stages": {
            s: {"title": STAGE_TITLES[s], "status": (wf.ledger["stages"].get(s) or {}).get("status"),
                "provenance": (wf.ledger["stages"].get(s) or {}).get("provenance"),
                "llm_calls": (wf.ledger.get("cost_by_stage") or {}).get(s, {}).get("llm_calls"),
                "cached_llm_calls": (wf.ledger.get("cost_by_stage") or {}).get(s, {}).get("cached_llm_calls")}
            for s in STAGES}},
        "input_package": inp, "knowledge_categories": categories,
        "cost": wf.ledger["cost"],
        "limitations": limitations(wf, inp, categories),
        "artifacts": refs,
        "counts": {"records": len(exit_rows["records"]), "relations": len(exit_rows["relations"]),
                   "entities": len(ent), "facts": len(facts), "cognition_items": len(seven),
                   "scientific_question_cards": len(sq.get("cards") or []) + member_card_total,
                   "cards_main_text": len(sq.get("cards") or []),
                   "evidence_rows": len(exit_rows["evidence"]), "unresolved_rows": len(exit_rows["unresolved"]),
                   "fulltext_items_embedded": arc.get("items_total"),
                   "fulltext_items_embedded_valid": (arc.get("verdicts") or {}).get("VALID"),
                   "fulltext_items_judged": (arc.get("counts") or {}).get("items_judged"),
                   "fulltext_items_judged_valid": (arc.get("counts") or {}).get("items_valid"),
                   "fulltext_items_judged_failed": (arc.get("counts") or {}).get("items_failed"),
                   "fulltext_fields_filled": (arc.get("field_status") or {}).get("FILLED_BY_P03"),
                   "fulltext_open_rows": arc.get("open_rows"),
                   "p03_new_strict_records": (arc.get("counts") or {}).get("p03_strict_records"),
                   "candidate_relations": arc.get("candidate_relations"),
                   "canonical_entities": (nrm.get("counts") or {}).get("entities"),
                   "canonical_facts": (nrm.get("counts") or {}).get("facts"),
                   "canonical_relations": (nrm.get("counts") or {}).get("relations"),
                   "sample_experiment_chains": nrm.get("chains"),
                   "open_relation_rows_tier_open": (opn.get("after", {}).get("open_relations")
                                                    if opn.get("present") else None),
                   "open_relation_rows_exported": ((opn.get("artifacts") or {}).get("open_relations") or {}).get("rows")
                                                  if opn.get("present") else None},
    }
    refs["final_knowledge.json"] = write_json(wf.ws / "final_knowledge.json", profile)
    refs["final_review.html"] = file_ref(write_review_html(wf, profile, categories, ent, facts, seven,
                                                           seven_status, sq, exit_rows, inp, arc, nrm, opn))
    refs["FINAL_REPORT.md"] = file_ref(write_final_report(wf, profile, categories, inp))
    wf.record("P06", status="PASS", provenance="FRESH",
              module=f"{rel(SCRIPT)} --stage P06",
              artifacts=refs, counts=profile["counts"],
              notes=["档案按篇独立生成，三篇不合并到一个 HTML。"])
    return True


def sample_chain_counts(ent, facts, relations) -> dict:
    layers = collections.Counter(r.get("entity_layer") for r in ent)
    return {"SAMPLE": layers.get("SAMPLE", 0), "COMPONENT": layers.get("COMPONENT", 0),
            "PREPARATION": layers.get("PREPARATION", 0), "CHARACTERISATION": layers.get("CHARACTERISATION", 0),
            "PERFORMANCE": layers.get("PERFORMANCE", 0), "facts_per_entity": round(len(facts) / max(1, len(ent)), 2),
            "relations": len(relations)}


def limitations(wf, inp, categories) -> list[str]:
    out = []
    for k, v in (inp.get("source_status") or {}).items():
        if v == "SOURCE_MISSING":
            out.append(f"{k} 缺失（SOURCE_MISSING）：正文里对该材料的引用不算已读取，相关类别记 NOT_EXTRACTED。")
    for gap in inp.get("table_gap_diagnosis") or []:
        if gap.get("verdict", "").startswith("解析到正文引用"):
            survive = gap.get("numeric_paragraphs_on_caption_pages") or 0
            out.append(f"{gap['document_id']}：正文出现 {gap['table_citations_in_parsed_text']} 处 Table/表 引用"
                       f"（题注元素 {', '.join(gap.get('caption_element_ids') or []) or '未定位'}），"
                       f"IR 表格元素 {gap['tables_in_workspace_ir']} 个 → 表格线未被解析识别。"
                       + (f"表格内文字仍以 {survive} 个题注同页段落进入抽取输入，"
                          f"缺的是行列结构与表格级证据锚点（TABLE 元素），不是数值本身。"
                          if survive else "IR 内题注同页没有承载数值的段落，表格内容确实缺失。")
                       + "现有解析器（PyMuPDF lines 策略）对该无表格线版面检出为 0，"
                         "text 策略会把整页误判成表；恢复需无表格线版面检测能力，列为后续工程项。")
    f = categories.get("F_全文知识档案_K01-K12") or {}
    if not f.get("present"):
        out.append("K01–K12 全文知识档案缺失：" + str(f.get("detail")) + "（缺层不等于已核查，不用空值冒充填充）。")
    else:
        if f.get("self_check_fail"):
            out.append("全文档案自检报红项：" + "、".join(map(str, f["self_check_fail"])) + "（红因与证据在 "
                       + str(f.get("dir")) + "/_p03_self_check.json，未放宽判据消红）。")
        rc = f.get("reconcile") or {}
        judged, embedded = rc.get("items_judged"), rc.get("embedded")
        if not rc.get("conserves"):
            out.append(f"全文档案两个条目口径未闭合：判定面 {plain(judged)} 条 vs 字段内嵌卡片 "
                       f"{plain(embedded)} 条 + 字段剔除 {plain(rc.get('rejected_rows'))} 条 + "
                       f"仅在未进严格层开放行登记 {plain(rc.get('open_row_only'))} 条"
                       f"（三面相加 {plain(rc.get('sum_three_faces'))}）。差额未归因前，两面分别如实呈报、"
                       "不做解释性合并，卡片数不当作判定总数使用。")
    g = categories.get("G_规范化与候选分层") or {}
    nrm_g = g.get("normalization") or {}
    if not nrm_g.get("present"):
        out.append("规范化整理层缺失：" + str(nrm_g.get("detail")))
    elif nrm_g.get("gate_fail"):
        out.append("规范化闸门报红：" + "、".join(map(str, nrm_g["gate_fail"])) + "（保持报红，不改期望值）。")
    cand = categories["B_科学知识图谱"]["relation_layers"].get("上下文/候选")
    if isinstance(cand, str):
        out.append("候选关系分层未产出：" + str(cand) + "，已如实标注而非以空值冒充已核查。")
    p08 = (wf.ledger["stages"].get("P08") or {})
    if isinstance(p08.get("p032_face"), str) and p08["p032_face"].startswith("NOT_RUN"):
        out.append("评价层缺口（沿用 P08 台账原文）：" + p08["p032_face"] + "。")
    p08_red = ((p08.get("self_check") or {}).get("red")) or []
    if p08_red:
        out.append("P03.3 最终档案自检报红 " + str((p08.get("self_check") or {}).get("red_rows")) + " 项："
                   + "、".join(map(str, p08_red)) + "（红因与证据在 p033_final/_p033_self_check.json，"
                     "未放宽判据消红）。")
    for cat, st in categories["C_七类科研认知"]["information_status"].items():
        if st and st != "REPORTED":
            out.append(f"七类认知 {cat}：information_status={st}（按原文与抽取能力如实记录，不是补造后的『有』）。")
    return out


# ---------------------------------------------------------------- 审查 HTML
CSS = """
:root{--bg:#f6f7f9;--card:#fff;--line:#dfe3e8;--tx:#1c2430;--mut:#5b6675;--ok:#1a7f4b;--warn:#a8690b;--bad:#a52a2a;--chip:#eef2f7}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.6 "Segoe UI","Microsoft YaHei",sans-serif}
header{background:#12233b;color:#fff;padding:22px 28px}header h1{margin:0 0 6px;font-size:21px}header .sub{color:#b9c6d8;font-size:13px}
.badges{margin-top:10px}.badge{display:inline-block;margin-right:8px;padding:3px 9px;border-radius:11px;background:#20406b;font-size:12px}
nav{position:sticky;top:0;background:#fff;border-bottom:1px solid var(--line);padding:9px 28px;font-size:13px}
nav a{color:#22508a;margin-right:15px;text-decoration:none}main{padding:20px 28px;max-width:1280px}
section{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:16px 18px;margin-bottom:16px}
h2{font-size:17px;margin:0 0 4px;border-left:4px solid #22508a;padding-left:9px}h3{font-size:14px;margin:16px 0 7px;color:#2b3b52}
.lead{color:var(--mut);font-size:13px;margin:0 0 12px}
table{width:100%;border-collapse:collapse;font-size:13px;margin:6px 0}th,td{border:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top;overflow-wrap:anywhere}
th{background:#f0f3f8}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:11px}
.card{border:1px solid var(--line);border-radius:7px;padding:11px 12px;background:#fcfdfe}
.card h4{margin:0 0 6px;font-size:14px}.kv{font-size:12.5px;color:#33414f;margin:2px 0;overflow-wrap:anywhere}.k{color:var(--mut)}
.chip{display:inline-block;background:var(--chip);border:1px solid var(--line);border-radius:9px;padding:1px 7px;font-size:11.5px;margin:2px 4px 0 0;color:#38506f;overflow-wrap:anywhere;max-width:100%}
.quote{font-size:12px;color:#41505f;border-left:3px solid #c8d3e0;padding:5px 8px;margin-top:6px;background:#f9fbfd;word-break:break-word}
.mono{font-family:ui-monospace,Consolas,monospace;font-size:11.5px;color:#4b5a6b}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
ul{margin:6px 0 0 18px;padding:0}li{margin:3px 0}.num{font-size:19px;font-weight:600;color:#1c2430}
.stats{display:flex;flex-wrap:wrap;gap:14px;margin:4px 0 12px}.stat{min-width:110px;border:1px solid var(--line);border-radius:7px;padding:8px 10px;background:#fbfcfe}
.stat .l{font-size:12px;color:var(--mut)}footer{padding:16px 28px;color:var(--mut);font-size:12px}
"""


def esc(x) -> str:
    if isinstance(x, (dict, list, tuple, set, bool)):  # 容器一律走 plain，页面永不出现 Python repr
        return html_mod.escape(plain(x), quote=True)
    return html_mod.escape("" if x is None else str(x), quote=True)


def plain(x) -> str:
    """页面只打人读文本：None→未报告，布尔→是/否，容器递归展开，绝不把 Python repr 泄进正文。"""
    if x is None:
        return "未报告"
    if isinstance(x, bool):
        return "是" if x else "否"
    if isinstance(x, (int, float, str)):
        return str(x)
    if isinstance(x, (list, tuple)):
        return "、".join(plain(i) for i in x) if len(x) else "无"
    if isinstance(x, dict):
        return "；".join(f"{k}：{plain(v)}" for k, v in x.items())
    return str(x)


def face(x, keys) -> str:
    """按字段顺序投影结构化对象；缺值跳过，整项为空时写未报告。"""
    if not isinstance(x, dict):
        return plain(x)
    picked = " ｜ ".join(plain(x[k]) for k in keys if x.get(k) not in (None, "", [], {}, ()) )
    return picked or "未报告"


def anchor_chip(e: dict) -> str:
    eid = plain(e.get("element_id")) if e.get("element_id") else "无元素号"
    page = e.get("page")
    return chip(f"{eid} 第{page}页" if page is not None else f"{eid}（SI 元素无页码）", "mono")


def chip(text, cls=None) -> str:
    return f'<span class="chip{" " + cls if cls else ""}">{esc(text)}</span>'


def stats(pairs) -> str:
    return ('<div class=stats>' + "".join(
        f'<div class=stat><div class="num">{esc(plain(v))}</div><div class=l>{esc(k)}</div></div>'
        for k, v in pairs) + "</div>")


def art_table(arts: dict, title="产物清单（字节/哈希/行数回盘重算）") -> str:
    buf = [f"<tr><th>产物</th><th>路径</th><th>字节</th><th>SHA256 前 16</th><th>行</th></tr>"]
    for name, r in (arts or {}).items():
        head = f"<td>{esc(name)}</td><td class=mono>{esc((r or {}).get('path'))}</td>"
        if not (r or {}).get("exists"):
            buf.append("<tr>" + head + '<td colspan=3 class=bad>NOT_ON_DISK</td></tr>')
            continue
        buf.append("<tr>" + head + f"<td>{esc(r.get('bytes'))}</td>"
                   f"<td class=mono>{esc(r.get('sha256_16'))}</td>"
                   f"<td>{esc(plain(r.get('rows')))}</td></tr>")
    return f"<details><summary>{esc(title)}</summary><table>" + "".join(buf) + "</table></details>"


def kv_chips(data: dict, prefix="") -> str:
    return "".join(chip(f"{prefix}{k}: {plain(v)}") for k, v in (data or {}).items())


def write_review_html(wf, profile, categories, ent, facts, seven, seven_status, sq, exit_rows, inp,
                      arc, nrm, opn):
    doc = wf.doc
    st = wf.ledger["stages"]
    parts = [f"<!DOCTYPE html><html lang=zh-CN><head><meta charset=utf-8>",
             f"<title>{esc(doc)} 科研知识审查档案</title><style>{CSS}</style></head><body>"]
    badges = "".join(f'<span class="badge">{s} {esc((st.get(s) or {}).get("status") or "未执行")}·'
                     f'{esc((st.get(s) or {}).get("provenance") or "-")}</span>' for s in STAGES)
    parts.append(f"<header><h1>{esc(doc)} · 单篇文献科研知识审查档案</h1>"
                 f"<div class=sub>工作区 {esc(rel(wf.ws))} ｜ 生成 {esc(profile['generated_at'])} ｜ "
                 f"统一入口 {esc(rel(SCRIPT))}</div><div class=badges>{badges}</div></header>")
    parts.append("<nav>" + "".join(f'<a href="#{i}">{t}</a>' for i, t in
                 [("inputs", "输入与来源"), ("assets", "专家知识资产"), ("graph", "科学知识图谱"), ("records", "结构化记录"),
                  ("cognition", "七类科研认知"),
                  ("fulltext", "全文理解"), ("archive", "全文知识档案"),
                  ("norm", "规范化与候选分层"), ("evidence", "证据与缺口"),
                  ("ledger", "阶段与成本"), ("limits", "科研质量限制")]) + "</nav><main>")

    # 输入
    parts.append('<section id=inputs><h2>输入与来源</h2><p class=lead>正文与其 SI/附件算一个文献包；缺失的按 SOURCE_MISSING 标记，不当作已读取。</p>')
    rows = ["<tr><th>文件</th><th>角色</th><th>字节</th><th>SHA256 前 16</th><th>哈希一致</th></tr>"]
    for key in ("main_files", "supplementary_files"):
        for f in inp.get(key) or []:
            rows.append(f"<tr><td class=mono>{esc(f['path'])}</td><td>{esc(f['role'])}</td>"
                        f"<td>{esc(f['bytes_on_disk'])}</td><td class=mono>{esc((f.get('sha256_recomputed') or '')[:16])}</td>"
                        f"<td>{'<span class=ok>是</span>' if f.get('hash_match') else '<span class=bad>否/缺</span>'}</td></tr>")
    parts.append("<table>" + "".join(rows) + "</table>")
    parts.append('<table><tr><th>文献成员</th><th>解析状态</th><th>元素</th><th>元素类型分布</th><th>页</th></tr>')
    for d, c in (inp.get("element_census") or {}).items():
        parts.append(f"<tr><td>{esc(d)}</td><td>{esc(c.get('status'))}</td><td>{esc(c.get('elements'))}</td>"
                     f"<td class=mono>{esc(plain(c.get('element_types')))}</td>"
                     f"<td>{esc(plain(c.get('page_count')))}</td></tr>")
    parts.append("</table>")
    for g in inp.get("table_gap_diagnosis") or []:
        cls = "warn" if str(g.get("verdict", "")).startswith("解析到正文引用") else "ok"
        parts.append(f'<div class="kv"><span class=k>表格判定</span> <span class={cls}>{esc(g["document_id"])}：{esc(g["verdict"])}</span> '
                     f'<span class=mono>(IR 表格 {esc(g["tables_in_workspace_ir"])}，历史 IR {esc(g["tables_in_historical_ir"])}，'
                     f'文字引用 {esc(g["table_citations_in_parsed_text"])} 处)</span></div>')
    parts.append("</section>")

    # 实际使用的专家知识资产（取自 P02 台账，非写死文案）
    rt = (st.get("P02") or {}).get("routes") or {}
    parts.append('<section id=assets><h2>实际使用的专家知识资产</h2>'
                 '<p class=lead>路由计划由 pilot_workflow.py --stage route 依最新 Schema/Profile/词条库生成，本页数字从台账重算。</p>')
    parts.append("<table><tr><th>文献成员</th><th>Schema</th><th>Runtime</th><th>索引词条</th>"
                 "<th>路由数</th><th>知识档案命中分布</th><th>专家关系任务</th><th>知识驱动规则</th></tr>")
    for d, v in rt.items():
        parts.append(f"<tr><td>{esc(d)}</td><td>{esc(v.get('schema_version'))}</td>"
                     f"<td>{esc(v.get('runtime_registry_version'))}</td><td>{esc(v.get('registry_terms_indexed'))}</td>"
                     f"<td>{esc(v.get('route_count'))}</td>"
                     f"<td class=mono>{esc(plain(v.get('profiles')))}</td>"
                     f"<td>{esc(v.get('expert_relation_tasks'))}</td><td>{esc(v.get('knowledge_driven_rule_count'))}</td></tr>")
    parts.append("</table></section>")
    b = categories["B_科学知识图谱"]
    parts.append('<section id=graph><h2>科学知识图谱</h2><p class=lead>原始抽取记录 → 统一科学实体 → 独立科学事实及关系。合并只在身份维度全部一致时发生，名称相同不构成合并理由。</p>')
    parts.append('<div class=stats>' + "".join(
        f'<div class=stat><div class="num">{esc(v)}</div><div class=l>{esc(k)}</div></div>' for k, v in
        [("实体", b["entities"]), ("事实", b["facts"]), ("严格关系", b["strict_relations"]),
         ("未解决", len(exit_rows["unresolved"])), ("疑似重复待审", b.get("possible_duplicate_links") or 0)]) + "</div>")
    parts.append('<h3>实体（按概念层，样本层优先）</h3><div class=grid>')
    for e in sorted(ent, key=lambda x: (x.get("entity_layer") or "Z", x.get("normalized_surface_form") or ""))[:60]:
        anchors = e.get("evidence_anchors_distinct") or []
        members = len(e.get("member_record_ids") or [])
        basis = e.get("merge_basis")
        parts.append(f'<div class=card><h4>{esc(e.get("normalized_surface_form") or e.get("surface_form"))}</h4>'
                     f'<div class=kv><span class=k>概念层</span> {esc(plain(e.get("entity_layer")))} ｜ '
                     f'<span class=k>角色</span> {esc(plain(e.get("role_class")))}</div>'
                     f'<div class=kv><span class=k>成员记录</span> {members} 条 ｜ '
                     f'<span class=k>合并依据</span> {esc(plain(basis) if basis else ("单成员，未合并" if members <= 1 else "未记录"))}</div>'
                     f'<div class=kv><span class=k>保持独立原因</span> {esc(e.get("kept_separate_reason") or "身份维度一致")}</div>'
                     + "".join(anchor_chip(a) for a in anchors[:4] if isinstance(a, dict)) + "</div>")
    parts.append("</div><h3>科学事实（同实体不同条件/结果保持为不同事实）</h3><div class=grid>")
    for f in facts[:60]:
        parts.append(f'<div class=card><h4>{esc(f.get("entity_surface"))} · {esc(f.get("property_key"))}</h4>'
                     f'<div class=kv><span class=k>数值写法</span> {esc(plain(f.get("value_writings")))}</div>'
                     f'<div class=kv><span class=k>标准化量</span> {esc(f.get("canonical_quantity"))}</div>'
                     f'<div class=kv><span class=k>条件签名</span> <span class=mono>{esc(f.get("condition_signature"))}</span></div>'
                     f'<div class=kv><span class=k>归并状态</span> {esc(f.get("dedup_status"))} ｜ '
                     f'<span class=k>锚点状态</span> {esc(f.get("anchor_status"))}</div></div>')
    parts.append("</div><h3>关系（四层如实呈报）</h3><table><tr><th>层</th><th>数量 / 状态</th></tr>")
    for k, v in b["relation_layers"].items():
        cls = "warn" if isinstance(v, str) else ""
        parts.append(f"<tr><td>{esc(k)}</td><td class='{cls}'>{esc(v)}</td></tr>")
    parts.append("</table><h3>严格关系样例</h3><div class=grid>")
    for r in exit_rows["relations"][:40]:
        parts.append(f'<div class=card><h4>{esc(r.get("subject_surface"))} → {esc(r.get("predicate"))} → {esc(r.get("object_surface"))}</h4>'
                     f'<div class=kv><span class=k>端点映射</span> {esc(r.get("mapping_status"))} ｜ '
                     f'<span class=k>来源</span> {esc(r.get("origin"))}</div>'
                     f'<div class=kv><span class=k>限定条件</span> {esc(plain(r.get("qualifiers")))}</div>'
                     + "".join(anchor_chip(a) for a in (r.get('anchors') or [])[:3] if isinstance(a, dict)) + "</div>")
    parts.append("</div></section>")

    # 结构化记录
    a = categories["A_结构化科研知识"]
    parts.append('<section id=records style="background:transparent;border:none;padding:0">'
                 '<h2 style="margin-bottom:8px">结构化科研知识（记录面）</h2>'
                 + "".join(chip(f"{k}: {v}") for k, v in sorted((a["record_type_census"] or {}).items(),
                                                               key=lambda x: -x[1]))
                 + "<div style='height:6px'></div>"
                 + "".join(chip(f"状态 {k}: {v}") for k, v in sorted((a["information_status"] or {}).items(),
                                                                   key=lambda x: -x[1]))
                 + "</section>")

    # 七类认知
    c = categories["C_七类科研认知"]
    parts.append('<section id=cognition><h2>七类作者观点与科研认知</h2>'
                 '<p class=lead>每类都给出三态 information_status；未抽到写成 NOT_EXTRACTED，不把空白写成"没有"。</p>')
    parts.append("<table><tr><th>类别</th><th>有效条数</th><th>information_status</th><th>既有档案扫描</th></tr>")
    have = collections.Counter(i.get("category") for i in seven)
    for cat in SEVEN_CATEGORIES:
        row = next((r for r in seven_status if r.get("category") == cat), {})
        parts.append(f"<tr><td>{esc(cat)}</td><td>{esc(have.get(cat, 0))}</td>"
                     f"<td>{esc(row.get('information_status') or 'NOT_ASSESSED')}</td>"
                     f"<td>{esc(row.get('prior_scan_status') or '-')}</td></tr>")
    parts.append("</table><div class=grid>")
    for i in seven[:70]:
        parts.append(f'<div class=card><h4>{esc(i.get("category"))}</h4>'
                     f'<div class=kv>{esc(i.get("statement"))}</div>'
                     f'<div class=kv><span class=k>判定</span> {esc(i.get("verdict"))} ｜ '
                     f'<span class=k>作者确定性</span> {esc(i.get("author_certainty"))} ｜ '
                     f'<span class=k>范围依据</span> {esc(i.get("scope_basis"))}</div>'
                     f'<div class=quote>原文证据（{esc(i.get("evidence_section"))} · {esc(i.get("evidence_element_id"))}）：'
                     f'{esc(i.get("evidence_quote"))}</div></div>')
    parts.append("</div></section>")

    # 全文理解
    d = categories["D_大模型全文理解"]
    parts.append(f'<section id=fulltext><h2>大模型全文理解 · 中文科学问题卡</h2>'
                 f'<p class=lead>模板 {esc((d.get("template") or {}).get("template_id") if isinstance(d.get("template"), dict) else d.get("template"))}，'
                 f'每卡固定 10 字段；无原文依据时按 EMPTY_NOT_REPORTED 记录，不补值。</p>')
    parts.append('<div class=stats>' + "".join(
        f'<div class=stat><div class="num">{esc(v)}</div><div class=l>{esc(k)}</div></div>' for k, v in
        [("科学问题卡", d["cards"]), ("未解决提问", d["unresolved"])]) + "</div><div class=grid>")
    def card_html(card: dict) -> str:
        buf = [f'<div class=card><h4>{esc(card.get("question_id"))} · {esc(card.get("question_kind"))}</h4>'
               f'<div class=kv>{esc(card.get("question_statement"))}</div>']
        for s in (card.get("catalyst_samples") or [])[:4]:
            buf.append('<div class=kv><span class=k>涉及样品</span> '
                       + esc(face(s, ("sample_id", "surface_form", "role"))) + "</div>")
        for e in (card.get("evidence_experiments") or [])[:4]:
            buf.append('<div class=kv><span class=k>证据实验</span> '
                       + esc(face(e, ("experiment", "technique", "conditions", "result"))) + "</div>")
        for v in (card.get("key_values_conditions") or [])[:4]:
            if isinstance(v, dict):
                raw, nrm = v.get("raw_expression"), v.get("normalized_expression")
                txt = f"{plain(v.get('quantity') or '数值')}：{plain(raw)}"
                if nrm and nrm != raw:
                    txt += f" → {plain(nrm)}"
                if v.get("sample"):
                    txt += f"（样品 {plain(v['sample'])}）"
            else:
                txt = plain(v)
            buf.append(f'<div class=kv><span class=k>关键数值/条件</span> {esc(txt)}</div>')
        ae = card.get("author_explanation")
        buf.append('<div class=kv><span class=k>作者解释</span> '
                   + esc(face(ae, ("statement", "category", "origin_note")) if isinstance(ae, dict) else plain(ae))
                   + "</div>")
        rs = card.get("review_status") or {}
        buf.append(f'<div class=kv><span class=k>来源层</span> {esc(card.get("origin_layer"))} ｜ '
                   f'<span class=k>审查状态</span> 填充 {esc(plain(rs.get("fill_state")))} ｜ '
                   f'需专家确认 {esc(plain(rs.get("needs_expert_confirm")))} ｜ '
                   f'待办 {esc(plain(rs.get("open_issues")))} ｜ 备注 {esc(plain(rs.get("notes")))}</div>'
                   + "".join(anchor_chip(e) for e in (card.get("source_evidence") or [])[:4] if isinstance(e, dict))
                   + "</div>")
        return "".join(buf)

    for card in sq.get("cards") or []:
        parts.append(card_html(card))
    for member in sq.get("package_member_cards") or []:
        parts.append(f'<h4 class=lead>补充材料成员 {esc(member.get("member"))} 的卡片'
                     f'（来源层 {esc(member.get("source_role"))}，历史批次供回）</h4>')
        for card in member.get("cards") or []:
            parts.append(card_html(card))
    parts.append("</div>")
    cmp_ = sq.get("comparison") or {}
    if cmp_:
        parts.append("<h3>与既有知识档案的对照</h3><ul>")
        for k, v in list(cmp_.items())[:12]:
            parts.append(f"<li><span class=k>{esc(k)}</span> {esc(plain(v))[:260]}</li>")
        parts.append("</ul>")
    parts.append("</section>")

    # P03.1 全文知识档案（K01–K12 逐项实填）
    parts.append('<section id=archive><h2>全文知识档案 · K01–K12 逐项实填（P03.1）</h2>'
                 '<p class=lead>模板按字段向大模型提问，条目须逐字锚点在 IR 磁盘回盘命中才记 VALID。'
                 '判定面取档案自记 counts（其守恒由本目录 _p03_self_check.json 的 counts_conserve 项把关），'
                 '条目卡片由档案 JSON 的 modules/fields 逐项重算——两个口径分开呈报，不互相冒充。</p>')
    if not arc.get("present"):
        parts.append('<div class="kv bad">本层未产出：' + esc(plain(arc.get("detail"))) + "</div>"
                     '<div class=kv>缺层不等于已核查：本页不以空值冒充模板填充。</div></section>')
    else:
        ct, fs = arc.get("counts") or {}, arc.get("field_status") or {}
        parts.append(stats([
            ("判定条目", ct.get("items_judged")), ("VALID", ct.get("items_valid")),
            ("FAILED", ct.get("items_failed")), ("未报告注记", ct.get("not_reported")),
            ("字段实填", f"{fs.get('FILLED_BY_P03', 0)}/{sum(fs.values())}"),
            ("锚点回盘", f"{ct.get('anchors_verified')}/{ct.get('anchors_claimed')}"),
            ("严格层新增记录", ct.get("p03_strict_records")),
            ("候选关系", arc.get("candidate_relations")),
            ("未进严格层", arc.get("open_rows"))]))
        parts.append(f'<div class=kv><span class=k>模板</span> {esc(arc.get("template_id"))} · '
                     f'sha16 <span class=mono>{esc(arc.get("template_sha16"))}</span> ｜ '
                     f'<span class=k>Schema</span> {esc(arc.get("schema_version"))} ｜ '
                     f'<span class=k>融合语义</span> {esc(arc.get("fusion_semantics"))}</div>')
        rc_ = arc.get("reconcile") or {}
        why = "，".join(f"{k} {v} 条" for k, v in (rc_.get("open_row_only_reasons") or {}).items()) or "无"
        parts.append(f'<div class="kv {"ok" if rc_.get("conserves") else "bad"}">'
                     f'条目守恒（本档案 JSON 回盘重算）：判定面 {plain(rc_.get("items_judged"))} 条 = '
                     f'字段内嵌卡片 {plain(rc_.get("embedded"))} + 字段剔除 {plain(rc_.get("rejected_rows"))} + '
                     f'仅在未进严格层开放行登记 {plain(rc_.get("open_row_only"))}（归因：{why}）'
                     + ("；三面互斥且相加等于判定面，故卡片数不是判定总数。" if rc_.get("conserves")
                        else f'；三面相加 {plain(rc_.get("sum_three_faces"))} ≠ 判定面，差额未归因，见限制项。')
                     + "</div>")
        parts.append('<h3>K01–K12 模块实填</h3>'
                     '<table><tr><th>模块</th><th>名称</th><th>字段</th><th>P03 实填</th><th>未报告注记</th></tr>')
        for m in arc.get("modules") or []:
            cls = "warn" if not m.get("filled_by_p03") else ""
            parts.append(f"<tr><td class=mono>{esc(m.get('id'))}</td><td class={cls}>{esc(m.get('name'))}</td>"
                         f"<td>{esc(m.get('fields'))}</td><td>{esc(m.get('filled_by_p03'))}</td>"
                         f"<td>{esc(m.get('not_reported_notes'))}</td></tr>")
        parts.append("</table>")
        parts.append("<h3>字段状态与条目来源</h3>"
                     + kv_chips(fs, "字段 ") + kv_chips(arc.get("by_origin"), "来源 ")
                     + kv_chips(arc.get("verdicts"), "判定 "))
        parts.append("<h3>未进严格层的归因（信息保留，未丢弃）</h3><ul>"
                     + "".join(f'<li><span class=mono>{esc(k)}</span>：{esc(v)} 行</li>'
                               for k, v in sorted((arc.get("open_reasons") or {}).items(),
                                                  key=lambda x: -(x[1] or 0))) + "</ul>")
        parts.append('<h3>条目卡片（档案内嵌面条目，抽读前 40 条）</h3><div class=grid>')
        for it in (arc.get("items") or [])[:40]:
            val = " ｜ ".join(plain(it[k]) for k in ("value", "unit", "sample_label", "condition")
                              if it.get(k) not in (None, "", [], {}))
            parts.append(f'<div class=card><h4>{esc(it.get("k_module"))}·{esc(it.get("k_field"))} '
                         f'— {esc(it.get("kind"))}</h4>'
                         f'<div class=kv>{esc(it.get("statement") or it.get("surface_form"))}</div>'
                         + (f'<div class=kv><span class=k>取值</span> {esc(val)}</div>' if val else "")
                         + f'<div class=kv><span class=k>判定</span> {esc(it.get("verdict"))} ｜ '
                           f'<span class=k>来源</span> {esc(it.get("origin"))} ｜ '
                           f'<span class=k>认知类</span> {esc(it.get("epistemic_class"))}</div>'
                           f'<div class=kv><span class=k>严格记录</span> '
                           f'<span class=mono>{esc(it.get("strict_record_id") or "无")}</span> ｜ '
                           f'<span class=k>严格关系</span> '
                           f'<span class=mono>{esc(it.get("strict_relation_id") or "无")}</span></div>'
                         + (f'<div class=kv bad><span class=k>失败码</span> {esc(plain(it.get("failure_codes")))}</div>'
                            if it.get("failure_codes") else "")
                         + "".join(anchor_chip(a) for a in (it.get("anchors") or [])[:4] if isinstance(a, dict))
                         + "</div>")
        parts.append("</div>")
        if arc.get("self_check_fail"):
            parts.append('<div class="kv bad">档案自检报红项：' + esc(plain(arc["self_check_fail"]))
                         + "（红因与证据在 " + esc(rel(wf.ws / "p031_fulltext" / "_p03_self_check.json"))
                         + "，保持报红未放宽判据）</div>")
        parts.append(art_table(arc.get("artifacts") or {}))
        parts.append("</section>")

    # NORM-P01～P04 规范化面 + P10 候选关系分层
    parts.append('<section id=norm><h2>规范化整理（NORM-P01～P04）与候选关系分层（P10）</h2>'
                 '<p class=lead>规范化把统一实体、科学事实、七类认知与关系整理成档案 v2，并跑它自己的闸门；'
                 '候选关系分层把严格出口之外的关系按 STANDARD／OPEN／AUDIT_ONLY 分层，逐行留准入台账。'
                 '本页计数全部回盘重算，不取台账文案。</p>')
    if nrm.get("present"):
        nc = nrm.get("counts") or {}
        parts.append(stats([
            ("规范化实体", nc.get("entities")), ("规范样本", nc.get("canonical_samples")),
            ("科学事实", nc.get("facts")), ("关系", nc.get("relations")),
            ("样品—实验链条", nrm.get("chains")), ("事实冲突组", nc.get("fact_conflict_groups")),
            ("认知分类改判", nrm.get("cognition_changes")), ("待专家确认关系", nc.get("relations_pending_expert"))]))
        parts.append('<div class=kv><span class=k>档案 v2</span> <span class=mono>'
                     + esc(nrm.get("archive_id")) + "</span> ｜ <span class=k>规则</span> "
                     + kv_chips({k: "已登记" for k in nrm.get("rules") or []}))
        if nrm.get("gate_fail"):
            parts.append('<div class="kv bad">规范化闸门报红：' + esc(plain(nrm["gate_fail"]))
                         + "（红因留在 " + esc(rel(wf.ws / "normalized" / "entity_registry.json"))
                         + "，不改期望值消红）</div>")
        else:
            parts.append('<div class="kv ok">规范化闸门：entity_registry.json 的 gates.fail 为空（该结论只覆盖规范化自身闸门，不等于科学准确）。</div>')
        parts.append("<h3>分布面</h3>"
                     + kv_chips(nrm.get("entity_layers"), "概念层 ")
                     + kv_chips(nrm.get("relation_status"), "关系状态 ")
                     + kv_chips(nrm.get("fact_merge_status"), "事实归并 "))
        parts.append('<details><summary>档案 v2 完整计数面（回盘重算）</summary><div>'
                     + kv_chips(nc) + "</div></details>")
        parts.append(art_table(nrm.get("artifacts") or {}))
    else:
        parts.append('<div class="kv bad">规范化层未产出：' + esc(plain(nrm.get("detail"))) + "</div>")
    parts.append("<h3>候选关系分层：严格出口前 → 后</h3>")
    if not opn.get("present"):
        parts.append('<div class="kv bad">本层未产出：' + esc(plain(opn.get("detail")))
                     + "（已如实标注，不以空值冒充已核查）</div></section>")
    else:
        before, after = opn.get("before") or {}, opn.get("after") or {}
        keys = list(before) + [k for k in after if k not in before]
        parts.append('<table><tr><th>读数</th><th>分层前</th><th>分层后 / 增量</th></tr>')
        for k in keys:
            parts.append(f"<tr><td class=mono>{esc(k)}</td><td>{esc(plain(before.get(k)))}</td>"
                         f"<td>{esc(plain(after.get(k)))}</td></tr>")
        parts.append("</table>")
        parts.append("<h3>分层自检与对照</h3><ul>"
                     + "".join(f'<li><span class=mono>{esc(k)}</span> {esc(plain(v))}</li>'
                               for k, v in (opn.get("controls") or {}).items()) + "</ul>")
        parts.append("<details><summary>分层规则原文</summary><ul>"
                     + "".join(f"<li><span class=mono>{esc(k)}</span> {esc(plain(v))}</li>"
                               for k, v in (opn.get("rules") or {}).items()) + "</ul></details>")
        parts.append(art_table(opn.get("artifacts") or {}))
        parts.append("</section>")

    # 证据与缺口
    e = categories["E_证据与知识缺口"]
    parts.append('<section id=evidence><h2>证据与知识缺口</h2>'
                 f'<div class=stats>' + "".join(
                     f'<div class=stat><div class="num">{esc(v)}</div><div class=l>{esc(k)}</div></div>' for k, v in
                     [("证据行", e["evidence_rows"]), ("锚点命中 IR", e["anchor_found_in_ir"]),
                      ("块内可引", e["anchor_citable_in_chunk"]), ("未解决行", e["unresolved_rows"])]) + "</div>")
    parts.append("<h3>原文证据（行 → 元素 → 页 → 原文摘录）</h3><table><tr><th>文献</th><th>元素</th><th>页/定位</th><th>行身份</th><th>原文摘录</th></tr>")
    for ev in exit_rows["evidence"][:120]:
        parts.append(f"<tr><td>{esc(ev.get('document_id'))}</td><td class=mono>{esc(ev.get('element_id'))}</td>"
                     f"<td class=mono>{esc(plain(ev.get('page')))} / {esc(plain(ev.get('locator')))}</td>"
                     f"<td class=mono>{esc(ev.get('row_uid'))}</td>"
                     f"<td>{esc((ev.get('element_text_excerpt') or '')[:180])}</td></tr>")
    parts.append("</table><h3>未解决与缺口</h3><ul>")
    for k, v in (e["unresolved_reasons"] or {}).items():
        parts.append(f"<li>未解决原因 <span class=mono>{esc(k)}</span>：{esc(v)} 行</li>")
    for g in e["source_gaps"] or []:
        parts.append(f"<li>输入缺口：{esc(g)} = SOURCE_MISSING</li>")
    parts.append("</ul></section>")

    # 台账
    parts.append('<section id=ledger><h2>阶段与成本台账</h2><table><tr><th>阶段</th><th>名称</th><th>状态</th>'
                 '<th>来源</th><th>本轮调用</th><th>复用产物自带历史调用</th><th>关键读数</th></tr>')
    for s in STAGES:
        rec = st.get(s) or {}
        cost = (wf.ledger.get("cost_by_stage") or {}).get(s, {})
        parts.append(f"<tr><td>{s}</td><td>{esc(rec.get('title'))}</td><td>{esc(rec.get('status') or '未执行')}</td>"
                     f"<td>{esc(rec.get('provenance') or '-')}</td><td>{esc(cost.get('llm_calls', 0))}</td>"
                     f"<td>{esc(cost.get('cached_llm_calls') or '-')}</td>"
                     f"<td class=mono>{esc(json.dumps(rec.get('counts') or {}, ensure_ascii=False))[:220]}</td></tr>")
    parts.append(f"<tr><td colspan=4>合计</td><td>{esc(wf.ledger['cost']['llm_calls'])}</td>"
                 f"<td>{esc(wf.ledger['cost'].get('cached_llm_calls', 0))}</td>"
                 f"<td class=mono>prompt {esc(wf.ledger['cost']['prompt_tokens'])} / "
                 f"completion {esc(wf.ledger['cost']['completion_tokens'])} / "
                 f"墙钟 {esc(wf.ledger['cost']['wall_seconds'])}s / credits {esc(wf.ledger['cost']['credits'])}</td></tr>")
    parts.append("</table></section>")

    parts.append('<section id=limits><h2>科研质量限制（受原始材料与抽取能力约束）</h2><ul>')
    for x in profile["limitations"]:
        parts.append(f"<li>{esc(x)}</li>")
    parts.append("</ul></section></main>")
    parts.append(f"<footer>本页只描述 {esc(doc)} 一个文献包；三篇各自独立成页，不合并。"
                 f"产物清单见 {esc(rel(wf.ws / 'FINAL_REPORT.md'))}。</footer></body></html>")
    out = wf.ws / "final_review.html"
    out.write_text("".join(parts), encoding="utf-8", newline="\n")
    return out


def write_final_report(wf, profile, categories, inp):
    doc = wf.doc

    def f_face(c):
        if not c.get("present"):
            return "未产出：" + plain(c.get("detail"))
        ct, fs, rc = c.get("counts") or {}, c.get("field_status") or {}, c.get("reconcile") or {}
        return (f"判定 {plain(ct.get('items_judged'))} 条（VALID {plain(ct.get('items_valid'))}／"
                f"FAILED {plain(ct.get('items_failed'))}／未报告注记 {plain(ct.get('not_reported'))}）；"
                f"K01–K12 字段实填 {fs.get('FILLED_BY_P03', 0)}/{sum(fs.values())}；"
                f"锚点回盘 {plain(ct.get('anchors_verified'))}/{plain(ct.get('anchors_claimed'))}；"
                f"严格层新增记录 {plain(ct.get('p03_strict_records'))}／关系 {plain(ct.get('p03_strict_relations'))}；"
                f"候选关系 {plain(c.get('candidate_relations'))}／未进严格层 {plain(c.get('open_rows'))}；"
                f"条目守恒：判定 {plain(rc.get('items_judged'))} = 内嵌卡片 {plain(rc.get('embedded'))}"
                f" + 字段剔除 {plain(rc.get('rejected_rows'))} + 仅在开放行登记 {plain(rc.get('open_row_only'))}"
                f"（{'闭合' if rc.get('conserves') else '未闭合'}）")

    def g_face(c):
        n, o = c.get("normalization") or {}, c.get("open_relations") or {}
        bits = []
        if not n.get("present"):
            bits.append("规范化层未产出：" + plain(n.get("detail")))
        else:
            nc = n.get("counts") or {}
            bits.append(f"实体 {plain(nc.get('entities'))}（规范样本 {plain(nc.get('canonical_samples'))}）／"
                        f"事实 {plain(nc.get('facts'))}／关系 {plain(nc.get('relations'))}／"
                        f"样品—实验链条 {plain(n.get('chains'))}／冲突组 {plain(nc.get('fact_conflict_groups'))}／"
                        f"认知分类改判 {plain(n.get('cognition_changes'))}；规范化闸门红项 {plain(n.get('gate_fail'))}")
        if not o.get("present"):
            bits.append("候选关系分层未产出：" + plain(o.get("detail")))
        else:
            b, a = o.get("before") or {}, o.get("after") or {}
            bits.append(f"严格层关系 {plain(b.get('strict_relations_in_exit'))}（分层后不变）→ "
                        f"开放关系文件 {plain(((o.get('artifacts') or {}).get('open_relations') or {}).get('rows'))} 行"
                        f"（其中 OPEN 层 {plain(a.get('open_relations'))}／标准恢复未进出口 "
                        f"{plain(a.get('standard_recovered_not_yet_in_exit'))}）／"
                        f"候选边 {plain(a.get('candidate_edges'))}／"
                        f"净新增不在出口 {plain(a.get('net_new_absent_from_exit'))}")
        return "；".join(bits)

    lines = [f"# {doc} · 单篇文献科研工作流最终报告", "",
             f"- 生成时间：{profile['generated_at']}",
             f"- 统一入口：`{rel(SCRIPT)}`，工作区：`{rel(wf.ws)}`",
             f"- 文献包成员：{'、'.join(sorted({r.get('document_id') for r in (read_json(wf.ws / 'preprocessing_manifest.json') or {}).get('documents') or []})) or doc}",
             "", "## 各知识类别实际数量", "",
             "| 类别 | 读数 | 来源 |", "| --- | --- | --- |"]
    faces = {"A_结构化科研知识": lambda c: f"记录 {c['records']} 条（含数值/单位/证据 {c['values_with_unit_and_evidence']} 条）",
             "B_科学知识图谱": lambda c: f"实体 {c['entities']} / 事实 {c['facts']} / 严格关系 {c['strict_relations']}",
             "C_七类科研认知": lambda c: f"认知条目 {c['items']}（有效 {c['valid']}，剔除 {c['rejected']}）",
             "D_大模型全文理解": lambda c: f"科学问题卡 {c['cards']}（未解决提问 {c['unresolved']}）"
                                          + (f" + 附件供回 {sum(v['cards'] for v in (c.get('member_cards') or {}).values())}"
                                             if c.get("member_cards") else ""),
             "E_证据与知识缺口": lambda c: f"证据行 {c['evidence_rows']}（锚点命中 {c['anchor_found_in_ir']}）/ 未解决 {c['unresolved_rows']}",
             "F_全文知识档案_K01-K12": f_face,
             "G_规范化与候选分层": g_face}
    for key, face in faces.items():
        c = categories[key]
        lines.append(f"| {key} | {face(c)} | {esc(c.get('provenance'))} |")
    lines += ["", "## 阶段执行", "",
              "| 阶段 | 名称 | 状态 | 来源 | 本轮调用 | 复用产物自带历史调用 |",
              "| --- | --- | --- | --- | --- | --- |"]
    for s in STAGES:
        rec = wf.ledger["stages"].get(s) or {}
        cost = (wf.ledger.get("cost_by_stage") or {}).get(s, {})
        lines.append(f"| {s} | {rec.get('title')} | {rec.get('status') or '未执行'} | "
                     f"{rec.get('provenance') or '-'} | {cost.get('llm_calls', 0)} | "
                     f"{cost.get('cached_llm_calls') or '-'} |")
    cost = wf.ledger["cost"]
    lines += ["", f"合计：本轮真实发起 {cost['llm_calls']} 次调用，prompt {cost['prompt_tokens']} / "
                  f"completion {cost['completion_tokens']} tokens，墙钟 {cost['wall_seconds']}s；"
                  f"另有 {cost.get('cached_llm_calls', 0)} 次为被复用产物自带的历史批次调用（不计入本轮）；"
                  f"Credits：{cost['credits']}。", "", "## 产物", ""]
    for name in ("final_knowledge.json", "final_entities.jsonl", "final_facts.jsonl", "final_relations.jsonl",
                 "final_evidence.jsonl", "final_cognition.jsonl", "final_scientific_questions.json",
                 "final_review.html", "FINAL_REPORT.md"):
        lines.append(f"- `{rel(wf.ws / name)}`")
    for name in ("final_fulltext_items.jsonl", "final_fulltext_open_rows.jsonl", "final_candidate_relations.jsonl",
                 "final_canonical_facts.jsonl", "final_canonical_relations.jsonl", "final_open_relations.jsonl"):
        if (wf.ws / name).exists():
            lines.append(f"- `{rel(wf.ws / name)}`（本轮接入层行级导出）")
    layer_faces = [("F 全文档案", categories["F_全文知识档案_K01-K12"]),
                   ("G 规范化", categories["G_规范化与候选分层"].get("normalization") or {}),
                   ("G 候选分层", categories["G_规范化与候选分层"].get("open_relations") or {})]
    for label, face in layer_faces:
        arts = face.get("artifacts")
        if not arts:
            lines.append(f"- {label}：无产物面（{plain(face.get('detail'))}）")
            continue
        for name, r in arts.items():
            lines.append(f"- {label} {'在盘' if r.get('exists') else '缺件'} `{r.get('path')}`"
                         + (f"（{r.get('bytes')} 字节，sha16 {r.get('sha256_16')}"
                            + (f"，{r.get('rows')} 行）" if r.get("rows") is not None else "）")
                            if r.get("exists") else ""))
    lines += ["", "## 受原始材料缺失或抽取能力限制的内容", ""]
    for x in profile["limitations"]:
        lines.append(f"- {x}")
    lines += ["", "## 记录口径", "",
              "- 只统计知识本体行（records/relations/entities/facts/cognition/SQ 卡）；路由词条、计划任务与定位行单列，不计入事实总数。",
              "- 融合语义 append_rowwise_only：没有整块覆盖路径，恢复层不会抹掉其它层的行。",
              "- 数值与单位保留原文写法，标准化表达并列记录；等价按物理量判断（40 bar = 4 MPa 不算冲突）。",
              "- 同一标签不同来源/条件的样品不自动合并；疑似重复只发待审链接。", ""]
    out = wf.ws / "FINAL_REPORT.md"
    out.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8", newline="")
    return out


# ---------------------------------------------------------------- 统一索引（T04）
def build_index(wf=None, index_roots=None) -> dict:
    roots = [x for x in (index_roots or [WORKSPACE_ROOT]) if x]
    root = PILOT / roots[0]                  # 索引页落点
    root.mkdir(parents=True, exist_ok=True)
    rows, seen = [], {}
    # 工作区与索引目录同级，都在 PILOT 下：output_s029_DOC009/、output_s030_DOC009/…
    workspaces = [ws for g in roots for ws in sorted(PILOT.glob(f"{g}_*"))]
    for ws in workspaces:
        prof = read_json(ws / "final_knowledge.json")
        if not prof:
            rows.append({"workspace": rel(ws), "status": "NO_PROFILE"})
            continue
        doc = prof.get("document_id")
        stamp = str((prof.get("workflow") or {}).get("updated_at") or prof.get("generated_at") or "")
        if doc in seen and stamp <= seen[doc][0]:
            rows.append({"workspace": rel(ws), "status": "SUPERSEDED_BY", "document_id": doc,
                         "superseded_by": rel(seen[doc][1])})
            continue
        if doc in seen:
            rows = [r for r in rows if r.get("workspace") != rel(seen[doc][1])]
            rows.append({"workspace": rel(seen[doc][1]), "status": "SUPERSEDED_BY",
                         "document_id": doc, "superseded_by": rel(ws)})
        seen[doc] = (stamp, ws)
        c = prof.get("counts") or {}
        rows.append({"document_id": doc, "workspace": rel(ws),
                     "html": rel(ws / "final_review.html"), "report": rel(ws / "FINAL_REPORT.md"),
                     "counts": c, "cost": (prof.get("cost") or {}),
                     "stages": {k: v.get("status") for k, v in (prof.get("workflow", {}).get("stages") or {}).items()},
                     "limitations": len(prof.get("limitations") or [])})
    good = [r for r in rows if r.get("html")]
    html = [f"<!DOCTYPE html><html lang=zh-CN><head><meta charset=utf-8><title>单篇文献专家审查入口</title>"
            f"<style>{CSS}</style></head><body><header><h1>单篇文献专家审查入口</h1>"
            f"<div class=sub>生成 {now()} ｜ 每篇独立成页，互不合并</div></header><main><section>"
            "<table><tr><th>文献</th><th>阶段状态</th><th>记录</th><th>实体</th><th>事实</th><th>关系</th>"
            "<th>认知条目</th><th>科学问题卡</th><th>证据行</th><th>本轮调用（复用历史）</th><th>审查页</th></tr>"]
    for r in good:
        stages = " ".join(chip(f"{k}:{v}") for k, v in (r["stages"] or {}).items())
        href = urllib.parse.quote(os.path.relpath(PILOT / r["html"], root).replace("\\", "/"))
        html.append(f"<tr><td>{esc(r['document_id'])}</td><td>{stages}</td>"
                    + "".join(f"<td>{esc((r['counts'] or {}).get(k, 0))}</td>"
                              for k in ("records", "entities", "facts", "relations", "cognition_items",
                                         "scientific_question_cards", "evidence_rows"))
                    + "<td>" + esc((r['cost'] or {}).get('llm_calls'))
                    + (f"（复用 {esc((r['cost'] or {}).get('cached_llm_calls'))}）"
                       if (r['cost'] or {}).get('cached_llm_calls') else "") + "</td>"
                    + f"<td><a href='{href}'>打开 final_review.html</a></td></tr>")
    html.append("</table></section></main></body></html>")
    out = root / "EXPERT_REVIEW_INDEX.html"
    out.write_text("".join(html), encoding="utf-8", newline="\n")
    return {"path": rel(out), "documents": len(good), "rows": rows}


# ---------------------------------------------------------------- CLI
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--document-id", help="正文文献编号；其 SI/附件按清单自动并入同一文献包")
    ap.add_argument("--stage", default="all", help="all 或 P01,P02,... 逗号分隔；index 只重建统一入口")
    ap.add_argument("--allow-llm", action="store_true", help="显式批准本轮付费抽取")
    ap.add_argument("--reuse", default="", help="用历史产物作阶段缓存的编号，如 P02,P05（登记为 CACHE_REUSE，不重跑）")
    ap.add_argument("--reuse-exit", action="append", default=[],
                    help="既有严格出口目录（相对 pilot），把其中本篇的行追加供回工作区出口；可重复")
    ap.add_argument("--reuse-seven", default="output_s027/epistemic_seven",
                    help="P04 复用时的七类认知产物来源目录")
    ap.add_argument("--reuse-sq", default=DEFAULT_SQ_REUSE, help="P05 复用时的科学问题产物来源目录")
    ap.add_argument("--workspace-root", default=WORKSPACE_ROOT,
                    help="工作区前缀（实际目录为 <前缀>_<DOC>）；必须以 output 开头，严格出口按 output*/ 认血缘")
    ap.add_argument("--index-roots", default="", help="统一入口页扫描的工作区前缀，逗号分隔；缺省用 --workspace-root")
    ap.add_argument("--force-new-run", action="store_true",
                    help="P07 强制新起一个付费 run（默认续跑：工作区里已落盘的调用不重复计费）")
    ap.add_argument("--fresh-si", action="store_true",
                    help="P05 对本篇 SI/附件也重新付费提取，而不是从历史批次供回科学问题卡")
    ap.add_argument("--max-chunks", type=int, default=0, help="控制性试跑：限制本篇分块数")
    ap.add_argument("--max-tokens", type=int, default=48000,
                    help="抽取/恢复调用的生成上限（历史批次实测 24000 会把长答案截断）")
    ap.add_argument("--dry-run", action="store_true", help="只拼装命令并写进 runs/，不执行、不调用模型")
    args = ap.parse_args()

    if not args.workspace_root.startswith("output"):
        ap.error(f"--workspace-root 必须以 output 开头（当前 {args.workspace_root}）："
                 "严格出口 pilot_final_export.discover_layers() 只认 PILOT/output*/... 的血缘")
    args.index_roots = [x.strip() for x in (args.index_roots or args.workspace_root).split(",") if x.strip()]
    if args.stage == "index":
        info = build_index(index_roots=args.index_roots)
        print(json.dumps(info, ensure_ascii=False, indent=1)[:1500])
        return 0
    if not args.document_id:
        ap.error("--stage 需要 --document-id（index 除外）")
    if not paper_of(args.document_id):
        print(json.dumps({"status": "BLOCKED", "detail": f"{args.document_id} 不在 reports/test_set_manifest.json 的论文清单里",
                          "available": [p.get("document_id") for p in master_manifest().get("papers", [])]},
                         ensure_ascii=False, indent=1))
        return 2

    args.reuse = {x.strip().upper() for x in args.reuse.split(",") if x.strip()}
    if args.reuse and not args.reuse_exit and ("P02" in args.reuse):
        args.reuse_exit = [DEFAULT_EXIT_REUSE]
    want = list(STAGES) if args.stage == "all" else [x.strip().upper() for x in args.stage.split(",") if x.strip()]
    bad = [s for s in want if s not in STAGES]
    if bad:
        ap.error(f"未知阶段 {bad}；可用 {list(STAGES)}")

    wf = Workflow(args.document_id, args)
    handlers = {"P01": p01, "P02": p02, "P03": p03, "P04": p04, "P07": p07, "P08": p08,
                "P09": p09, "P10": p10, "P05": p05, "P06": p06}
    ran = []
    for s in want:
        ok = handlers[s](wf)
        ran.append((s, ok))
        if not ok and s in {"P01", "P02", "P06"}:
            print(json.dumps({"stopped_at": s, "detail": "前置阶段没有产出可下游使用的知识，链在此停止并把原因留在台账，"
                                                          "不用空产物伪造后续阶段。"}, ensure_ascii=False), flush=True)
            break
    index = build_index(wf, getattr(wf.args, "index_roots", None))
    wf.ledger["index"] = index
    wf.save()
    print(json.dumps({"document_id": wf.doc, "workspace": rel(wf.ws),
                      "stages": ran, "cost": wf.ledger["cost"],
                      "ledger": rel(wf.ledger_path),
                      "review_html": rel(wf.ws / "final_review.html"),
                      "index": index["path"]}, ensure_ascii=False, indent=1))
    return 0 if all(ok for _, ok in ran) and len(ran) == len(want) else 1


if __name__ == "__main__":
    raise SystemExit(main())
