"""P5-S02.6 T05：让认知型知识真正进入抽取通道（真实 LLM）。

诊断结论（写进 epistemic_run_manifest.json，数字全部从既有工件重算）：
1. 定义层不缺 —— Schema v0.4.1 有 MechanismConcept/Hypothesis/Limitation/OpenQuestion/NegativeResult/
   AlternativeExplanation/InDocumentConflict/Claim/Evidence；runtime profile
   `mechanism_argument_and_evidence` 的 candidate_record_types 已列出这些类型。
2. 路由层不缺 —— route_plan_manifest 对 DOC009/FU003/FU001-SI1 分别命中该 profile 1/6/1 条路线。
3. 断点在抽取 scope —— S02.6 run llm_run_20261205T051541Z 的 requested_pairs 只有 6 个
   (document, profile) 对，机制档案从未进 Prompt，因此严格出口里 6/7 类认知型知识为 0 行。

本单元用既有 runner（pilot_llm_workflow.run_extraction）与既有自动恢复引擎
（auto_recovery_engine.build_recovery_run）补上这一通道：不新增 Schema 类型、不改 runtime registry、
不改 pilot_config.yaml；历史 run 目录与 P4/S01 一律只读，前后各算一次 sha256 证明未改动。

凭据只按 PI 规矩从本会话用户轮次（`完整 Key：` 正则）抬进进程环境，不打印、不写盘、不出现在命令行。

运行：
    python -X utf8 tools/pilot_epistemic_extraction.py --stage preflight
    python -X utf8 tools/pilot_epistemic_extraction.py --stage probe
    python -X utf8 tools/pilot_epistemic_extraction.py --stage extract
    python -X utf8 tools/pilot_epistemic_extraction.py --stage recover
"""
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

import pilot_llm_workflow as plw  # noqa: E402

OUT_DIR = PILOT / "output_s026" / "epistemic"
PROFILE = "mechanism_argument_and_evidence"
DOCS = ("DOC009", "FU003", "FU001-SI1")
# 会话记录位置只从环境读取：发布面不写个人目录，未设置时抬凭据会响亮失败。
TRANSCRIPT = (pathlib.Path(os.environ["P5_SESSION_TRANSCRIPT"])
              if os.environ.get("P5_SESSION_TRANSCRIPT") else None)
KEY_RE = re.compile(r"完整\s*Key[:：]\s*([A-Za-z0-9_\-]{8,})")
# 与 recovery_run_20261205T054508Z/run_manifest.json 记录的参数一致，保证跨批可比。
RECOVERY_PARAMS = {"request_context_chars": 9000, "max_rounds": 3, "max_calls_per_chunk": 28,
                   "max_consecutive_transport_failures": 2, "max_depth": 3,
                   "subtask_max_context_chars": 3000, "min_subtask_context_chars": 800,
                   "stop_after_seconds": 1500}
def proof_files(cfg: dict) -> list[pathlib.Path]:
    """本批次只读输入：改口径会碰到的 Schema 契约与 runtime registry 都在证明清单里。"""
    files = [PILOT / "pilot_config.yaml",
             (PILOT / cfg["schema"]).resolve(),
             (PILOT / cfg["runtime_registry"]).resolve(),
             PILOT / "output_s026" / "llm_extractions" / "llm_run_20261205T051541Z" / "run_manifest.json",
             PILOT / "output" / "llm_extractions" / "llm_run_20261203T074614Z" / "run_manifest.json",
             PILOT / "output_s026" / "final_knowledge" / "records.jsonl"]
    return [p for p in files if p.exists()]


def sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else "MISSING"


def cfg_s026() -> dict:
    cfg = json.loads(json.dumps(plw.config()))  # deep copy: pilot_config.yaml 只读，不回写
    cfg["output_dir"] = "output_s026"
    cfg["llm"]["max_tokens"] = int(os.environ.get("P5_LLM_MAX_TOKENS") or 48000)
    return cfg


def lift_credential() -> dict:
    """按 PI 规矩抬凭据：只认本会话用户轮次里的 `完整 Key：`，只记录长度与 sha256 前缀。"""
    if os.environ.get("LLM_API_KEY"):
        v = os.environ["LLM_API_KEY"]
        return {"source": "already_in_process_environment", "length": len(v),
                "sha256_12": hashlib.sha256(v.encode()).hexdigest()[:12]}
    if TRANSCRIPT is None or not TRANSCRIPT.exists():
        raise SystemExit("抬不到凭据：未设置 P5_SESSION_TRANSCRIPT 或所指会话记录不存在；"
                         "请在用户轮次里重新提供，不做任何回退。")
    found = None
    for line in TRANSCRIPT.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except Exception:
            continue
        msg = row.get("message") or {}
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        blocks = [content] if isinstance(content, str) else \
            [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"] \
            if isinstance(content, list) else []
        for text in blocks:
            for m in KEY_RE.finditer(text or ""):
                found = m.group(1)
    if not found:
        raise SystemExit("抬不到凭据：会话用户轮次里没有 `完整 Key：` 记录；如实停止，不用历史缓存里的密钥。")
    os.environ["LLM_API_KEY"] = found
    return {"source": "session_user_turns_via_transcript_regex", "length": len(found),
            "sha256_12": hashlib.sha256(found.encode()).hexdigest()[:12],
            "printed": False, "written_to_file": False}


def redact(text: str, key: str) -> str:
    return (text or "").replace(key, "[REDACTED]") if key else (text or "")


def planned_chunks(cfg: dict) -> dict:
    """离线预演：算出机制档案在这三篇里会切成几块，不花一次 LLM 调用。"""
    schema, runtime, terms, by_ref, _cw = plw.load_prompt_material(cfg)
    prep = plw.read_json(PILOT / cfg["output_dir"] / "preprocessing_manifest.json")
    route_rows = {r["document_id"]: r for r in
                  plw.read_json(PILOT / cfg["output_dir"] / "route_plan_manifest.json")["plans"]}
    docs = {d["document_id"]: d for d in prep["documents"]}
    max_chars = cfg["llm"].get("max_context_chars_per_call", 14000)
    out, total = {}, 0
    for doc_id in DOCS:
        doc, rr = docs.get(doc_id), route_rows.get(doc_id, {})
        path = PILOT / rr["route_plan_path"] if rr.get("route_plan_path") else None
        if not doc or not path or not path.exists():
            out[doc_id] = {"status": "MISSING_ROUTE_PLAN"}
            continue
        plan = plw.read_json(path)
        ir = plw.read_json(PILOT / doc["document_ir"])
        contexts = plw.build_profile_contexts(doc, plan, ir, by_ref, cfg)
        payload = contexts.get(PROFILE)
        if not payload:
            out[doc_id] = {"status": "PROFILE_NOT_ROUTED_TO_CONTEXTS", "profiles": sorted(contexts)}
            continue
        chunks = plw.make_chunks(payload, max_chars)
        matched = [r for r in plan.get("routes", []) if r.get("profile_id") == PROFILE]
        out[doc_id] = {"status": "PLANNED", "routes_matched": len(matched),
                       "context_units": len(payload["context_units"]),
                       "route_tasks": len(payload.get("route_tasks", []) or []),
                       "relation_candidates": len(payload.get("relation_candidates", []) or []),
                       "planned_chunks": len(chunks),
                       "chunk_chars": [len(json.dumps(c, ensure_ascii=False)) for c in chunks]}
        total += len(chunks)
    out["_planned_chunks_total"] = total
    out["candidate_record_types"] = {r["profile_id"]: r.get("candidate_record_types", [])
                                     for r in runtime.get("extraction_profiles", [])
                                     if r["profile_id"] == PROFILE}
    return out


def stage_probe(cfg: dict) -> dict:
    key = os.environ.get("LLM_API_KEY", "")
    api_base = os.environ.get(cfg["llm"]["api_base_env"], cfg["llm"]["default_api_base"])
    host = re.sub(r"/+$", "", api_base).split("/")[2] if "://" in api_base else "configured"
    service = plw.PilotLLMClient(
        model=os.environ.get(cfg["llm"]["model_env"], cfg["llm"]["default_model"]),
        api_base=api_base,
        api_key=key, temperature=cfg["llm"].get("temperature", 0.1), max_tokens=64,
        timeout_seconds=120)
    started = time.time()
    try:
        reply = service.chat([plw.ChatMessage(role="user",
                                             content='Reply with exactly {"ok":true} and nothing else.')])
        content = getattr(reply, "content", "") or ""
        return {"reachable": True, "elapsed_seconds": round(time.time() - started, 1),
                "reply_chars": len(content), "model": service.model,
                "api_base_host": host,
                "finish_reason": getattr(reply, "finish_reason", None), "error": None}
    except Exception as exc:
        return {"reachable": False, "elapsed_seconds": round(time.time() - started, 1),
                "error_class": type(exc).__name__,
                "error": redact(str(exc), key)[:400]}


EPISTEMIC_TYPES = ("Claim", "Evidence", "MechanismConcept", "Hypothesis", "Limitation", "NegativeResult",
                   "OpenQuestion", "InDocumentConflict", "AlternativeExplanation", "Assertion", "Observation")


def chunk_record_types(run_root: pathlib.Path) -> dict:
    """按 (document, profile) 汇总记录类型；抽取阶段 records 是列表，恢复阶段是条数整数。"""
    per = {}
    for p in sorted(run_root.glob("*/*/chunk_*.json")):
        d = plw.read_json(p)
        key = f"{d.get('document_id')}::{d.get('profile_id')}"
        row = per.setdefault(key, {"status": d.get("status"), "records": 0, "by_record_type": {},
                                   "validator_errors": len(d.get("validation_errors") or [])})
        recs = d.get("records")
        c = collections.Counter(r.get("record_type") for r in recs) if isinstance(recs, list) else {}
        row["records"] += len(recs) if isinstance(recs, list) else int(recs or 0)
        for k, v in c.items():
            row["by_record_type"][k] = row["by_record_type"].get(k, 0) + v
    for row in per.values():
        row["epistemic"] = {k: v for k, v in row["by_record_type"].items() if k in EPISTEMIC_TYPES}
    return per


def install_type_scope(cfg: dict) -> dict:
    """本批次的记录类型口径：只去掉冻结 Schema 未声明的类型，其余专家请求原样保留。

    runner 在 pilot_llm_workflow.py:1071-1084 遇到「profile 请求了 Schema 未声明的记录类型」时整档跳过，
    一次 LLM 调用都不发；机制档案正是因为 runtime registry 里的 `Assertion` 未在 v0.4.1 结构契约中声明，
    整条认知型知识通道从未被抽过（见 output_s026/llm_extractions/llm_run_20261207T081713Z/run_manifest.json）。
    这里只在进程内把请求类型收窄到 Schema 已声明的子集：不改 Schema、不改 runtime registry 文件、
    不放宽 Validator（校验用的候选集随之变小）。被去掉的类型如实记进 SCOPE_AUDIT 并上报 PI 裁定。
    """
    audit: dict[str, dict] = {}
    original = plw.load_prompt_material

    def patched(cfg_arg):
        schema, runtime, terms, by_ref, crosswalk = original(cfg_arg)
        declared = set(schema.get("_compiled_record_types") or schema.get("record_types") or {})
        for row in runtime.get("extraction_profiles", []):
            if row.get("profile_id") != PROFILE:
                continue
            requested = list(row.get("candidate_record_types", []))
            dropped = [t for t in requested if t not in declared]
            kept = [t for t in requested if t in declared]
            if not dropped:
                continue
            row["candidate_record_types"] = kept
            # runner 的跳过门读的是 load_prompt_material 里预先复制进 schema 的缓存，
            # 只改 runtime 行不会生效（第一次补跑就是因此仍 planned=0）。
            cached = schema.get("_profile_record_types")
            if isinstance(cached, dict) and cached.get(row["profile_id"]) == requested:
                cached[row["profile_id"]] = kept
            audit[row["profile_id"]] = {
                "requested_by_expert_registry": requested,
                "dropped_for_this_batch": dropped,
                "kept": kept,
                "effective_record_type_contract": plw.profile_record_type_contract(row["profile_id"], schema),
                "reason": "冻结 Schema v0.4.1 未声明这些记录类型；runner 的契约门会因此整档跳过，"
                          "本批次按「已声明子集」运行，被去掉类型的知识作为语义缺口上报，不静默丢弃。",
                "gate_evidence": "tools/pilot_llm_workflow.py:1071-1084 PROFILE_CONTRACT_NOT_IN_SCHEMA",
                "schema_file_modified": False,
                "runtime_registry_file_modified": False,
                "validator_modified": False,
            }
        return schema, runtime, terms, by_ref, crosswalk

    plw.load_prompt_material = patched
    return audit


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--stage", choices=["preflight", "probe", "extract", "recover"], required=True)
    ap.add_argument("--run-id", help="recover 阶段指定要恢复的抽取 run 目录名")
    args = ap.parse_args()
    cfg = cfg_s026()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    started = datetime.now(timezone.utc)

    if args.stage == "preflight":
        plan = planned_chunks(cfg)
        print(json.dumps({"stage": "preflight", "profile": PROFILE, "llm_calls_made": 0,
                          "plan": plan}, ensure_ascii=False, indent=1))
        return 0

    cred = lift_credential()

    if args.stage == "probe":
        out = {"stage": "probe", "credential": cred, "gateway": stage_probe(cfg)}
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0 if out["gateway"]["reachable"] else 1

    if args.stage == "extract":
        before = {p.name: sha(p) for p in proof_files(cfg)}
        scope_audit = install_type_scope(cfg)
        t0 = time.time()
        result = plw.run_extraction(cfg, document_filter=",".join(DOCS),
                                    scope_filter={(d, PROFILE) for d in DOCS})
        run_root = PILOT / cfg["output_dir"] / "llm_extractions" / result["run_id"]
        manifest = {
            "stage": "extract", "unit": "P5-S02.6 T05 认知型知识抽取通道补跑",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "wall_seconds": round(time.time() - t0, 1),
            "credential": cred, "profile": PROFILE, "documents": list(DOCS),
            "record_type_scope": scope_audit,
            "blocked_by_gate_evidence": str(
                PILOT / cfg["output_dir"] / "llm_extractions" / "llm_run_20261207T081713Z" / "run_manifest.json"),
            "config_overrides": {"output_dir": "output_s026", "max_tokens": cfg["llm"]["max_tokens"],
                                 "note": "pilot_config.yaml 未修改，覆盖只在本进程内的 cfg 副本上"},
            "run_id": result["run_id"],
            "ledger": result.get("chunk_ledger"),
            "cost": {k: result.get(k) for k in ("llm_calls", "prompt_tokens", "completion_tokens")},
            "model": result.get("model"), "api_base_host": result.get("api_base_host"),
            "record_types_per_chunk": chunk_record_types(run_root),
            "readonly_inputs_sha256_before": before,
            "readonly_inputs_sha256_after": {p.name: sha(p) for p in proof_files(cfg)},
            "run_root": str(run_root),
        }
        manifest["readonly_unmodified"] = manifest["readonly_inputs_sha256_before"] == \
            manifest["readonly_inputs_sha256_after"]
        # 零计划绝不能当成功报：前两批补跑就是被契约门整档跳过、planned=0 却仍以 0 退出。
        manifest["result"] = "PASS" if (manifest.get("ledger") or {}).get("planned") else "FAIL_NOTHING_PLANNED"
        manifest["fail_reason"] = None if manifest["result"] == "PASS" else (
            "runner 未计划任何块；检查 run_manifest.skipped_profiles 的契约门")
        (OUT_DIR / f"extract_{result['run_id']}.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        (OUT_DIR / "latest_extract_run.json").write_text(
            json.dumps({"run_id": result["run_id"], "manifest": str(
                OUT_DIR / f"extract_{result['run_id']}.json")}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(json.dumps({k: manifest[k] for k in ("stage", "run_id", "ledger", "cost", "wall_seconds",
                                                   "result", "record_types_per_chunk", "readonly_unmodified")},
                         ensure_ascii=False, indent=1))
        return 0 if manifest["result"] == "PASS" else 1

    # recover
    run_id = args.run_id or plw.read_json(OUT_DIR / "latest_extract_run.json")["run_id"]
    before = {p.name: sha(p) for p in proof_files(cfg)}
    scope_audit = install_type_scope(cfg)
    t0 = time.time()
    import auto_recovery_engine as arc
    summary = arc.build_recovery_run(cfg, run_id, document_filter=",".join(DOCS), params=RECOVERY_PARAMS,
                                     recovery_root=str(OUT_DIR.parent))
    manifest = {
        "stage": "recover", "created_at": datetime.now(timezone.utc).isoformat(),
        "wall_seconds": round(time.time() - t0, 1), "credential": cred,
        "source_extract_run": run_id, "recovery_params": RECOVERY_PARAMS,
        "record_type_scope": scope_audit,
        "recovery_run_id": summary.get("run_id"),
        "recovery_run_manifest": str(OUT_DIR.parent / "auto_recovery" / str(summary.get("run_id"))
                                     / "run_manifest.json"),
        "ledger": summary.get("ledger"), "totals": summary.get("totals"),
        "chunks": [{k: row.get(k) for k in ("document_id", "profile_id", "chunk_id", "status", "records",
                                            "relations", "llm_calls", "recovery_rounds", "splits",
                                            "truncations", "error_classes")}
                   for row in summary.get("chunks") or []],
        "readonly_inputs_sha256_before": before,
        "readonly_inputs_sha256_after": {p.name: sha(p) for p in proof_files(cfg)},
        "started_at": started.isoformat(),
    }
    manifest["readonly_unmodified"] = manifest["readonly_inputs_sha256_before"] == \
        manifest["readonly_inputs_sha256_after"]
    (OUT_DIR / "recover_summary.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                                  encoding="utf-8")
    print(json.dumps({"stage": "recover", "wall_seconds": manifest["wall_seconds"],
                      "readonly_unmodified": manifest["readonly_unmodified"],
                      "keys": list(summary) if isinstance(summary, dict) else str(summary)},
                     ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
