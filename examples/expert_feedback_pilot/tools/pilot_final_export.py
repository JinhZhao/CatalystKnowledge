"""U12c: build the single final data出口 for S02.6 (staged; installed into output_s026 only after checks pass).

Why a new出口 is needed rather than reading a run: the S02.6 state lives in four places with different scopes —
the copied U10b first pass, the U10b repair recovery, and two directed supplement rounds that are *siblings* (each
merged onto the first pass, not onto the previous round). Reading any one of them under-counts, and summing them
double-counts. So this pass takes, per chunk, the newest strictly-gated base payload and adds each adopted round's
increment rows, then re-gates that union through the unchanged `validate_payload`. Nothing is dropped to make a
chunk pass: a union that still fails after the engine's own endpoint demotion keeps its individually-gated base and
its increments are exported to a rejected file with the validator's error codes.

Counting rules are enforced in code, not asserted in prose:
  * only payload records/relations count as extracted knowledge (registry terms, planned tasks and locator rows are
    counted separately and never added to the fact totals);
  * merging is append-only rowwise fusion: since P5-S02 FAST-P02 there is no block-replacement execution path and no
    environment switch for it, so an adopted repair layer never erases another layer's rows wholesale;
  * a relation whose endpoints are empty or cannot be pinned to exactly one surviving record is not emitted as
    strict knowledge — the whole row (anchors and raw refs included) goes to the unresolved gap register;
  * dedup collapses rows identical in type, surface, label, fields, origin and information status, and it unions
    their anchors — a differing value, unit, condition, sample label or field is never merged;
  * every surviving row carries its chunk lineage, so a number in a table can be traced to the pass that produced it.
"""
from __future__ import annotations

import collections
import hashlib
import json
import os
import pathlib
import re
import sys
from datetime import datetime, timezone

PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or pathlib.Path(__file__).resolve().parents[1])
REPO = PILOT.parents[1]
sys.path.insert(0, str(PILOT / "tools"))

import auto_recovery_engine as are  # noqa: E402
import knowledge_coverage_checker as kcc  # noqa: E402
import pilot_llm_workflow as workflow  # noqa: E402

SOURCE_ROOT = pathlib.Path(os.environ.get("P5_U12C_SOURCE_ROOT") or PILOT / "output_s026_u11e")
STAGE = pathlib.Path(os.environ.get("P5_U12C_STAGE") or PILOT / "_work" / "u12c_stage")
OUT_DIR_NAME = "final_knowledge"
PROTECTED = {"output": PILOT / "output", "output_s025": PILOT / "output_s025",
             "output_s026": PILOT / "output_s026", "output_s026_u10b": PILOT / "output_s026_u10b",
             "output_s026_u11e": SOURCE_ROOT}


def recovers_key(manifest: dict) -> str:
    """run 清单里的 recovers_run 可能是 run id，也可能是相对路径；只取末段做匹配。"""
    raw = str(manifest.get("recovers_run") or "").replace("\\", "/").rstrip("/")
    return raw.split("/")[-1]


def _root_first(matches: list) -> list:
    """同名 run 在工作区里可能另有副本：本工作区有自己的那份时只认自己那份。

    否则按名钉 P5_U12C_FIRST 会同时命中历史批次与本篇工作区，判成「候选不唯一」死锁，
    而报错里两个候选名字一模一样，点名也无法消歧。
    """
    in_root = [x for x in matches if x[0].parent.parent == SOURCE_ROOT]
    return in_root or matches


def discover_layers() -> dict:
    """按各 run 清单自己声明的血缘挑层，而不是在代码里写死历史 run id。

    历史 run id 一旦写死，换一批文献就会静默复用旧 run：出口看着是 PASS，内容却是上一批的。
    所以这里只认清单字段——首抽没有 recovers_run，恢复轮声明自己恢复哪个 run、属于哪一类 pass。
    有歧义时报错点名候选，不做「挑最新的那个」这种猜测。
    """
    candidates, evidence = {"base": [], "repair": [], "all_repair": [], "directed": []}, []
    pinned_base = os.environ.get("P5_U12C_FIRST")
    pinned_repair = os.environ.get("P5_U12C_REPAIR")
    for run_dir in sorted(PILOT.glob("output*/llm_extractions/llm_run_*")):
        manifest = run_dir / "run_manifest.json"
        if not manifest.exists():
            continue
        body = load(manifest)
        if body.get("recovers_run"):
            continue
        if pinned_base and run_dir.name != pinned_base:
            continue
        if not pinned_base and run_dir.parent.parent != SOURCE_ROOT:
            continue
        candidates["base"].append((run_dir, body))
    if pinned_base:
        candidates["base"] = _root_first(candidates["base"])
    if not candidates["base"]:
        raise SystemExit(f"没有找到首抽 run（{SOURCE_ROOT}/llm_extractions/llm_run_*，"
                         f"可用 P5_U12C_FIRST 指定 run 目录名）。")
    base_dir, base_manifest = candidates["base"][0]
    if len(candidates["base"]) > 1:
        raise SystemExit("首抽候选不唯一，请用 P5_U12C_FIRST 点名："
                         f"{[str(d) for d, _ in candidates['base']]}")
    base_id = str(base_manifest.get("run_id") or base_dir.name)

    for run_dir in sorted(PILOT.glob("output*/auto_recovery/recovery_run_*")):
        manifest = run_dir / "run_manifest.json"
        if not manifest.exists():
            continue
        body = load(manifest)
        if recovers_key(body) != base_id:
            continue
        kind = str(body.get("pass_kind") or "")
        bucket = "directed" if kind == "directed_supplement" else "repair"
        if bucket == "repair":
            candidates["all_repair"].append((run_dir, body))
        if bucket == "repair" and pinned_repair and run_dir.name != pinned_repair:
            continue
        if not (run_dir / "characterization_measurement").exists() and not list(run_dir.glob("*/*/chunk_*.json")):
            evidence.append(f"{run_dir}: 无分块产物，跳过")
            continue
        candidates[bucket].append((run_dir, body))
    for key in ("repair", "all_repair", "directed"):
        candidates[key] = _root_first(candidates[key])
    if not candidates["repair"]:
        raise SystemExit(f"没有任何恢复 run 声明恢复 {base_id}（P5_U12C_REPAIR 可点名）。")
    if len(candidates["repair"]) > 1:
        raise SystemExit("自动恢复候选不唯一，请用 P5_U12C_REPAIR 点名："
                         f"{[str(d) for d, _ in candidates['repair']]}")
    return {"base_dir": base_dir, "base_manifest": base_manifest, "base_run_id": base_id,
            "repair_dir": candidates["repair"][0][0],
            "all_repair_dirs": [d for d, _ in candidates["all_repair"]],
            "round_dirs": [d for d, _ in sorted(candidates["directed"])],
            "skipped": evidence,
            "selection_basis": {"首抽": "run 清单无 recovers_run 且位于 P5_U12C_SOURCE_ROOT 之下",
                                "自动恢复": "recovers_run 指向首抽且 pass_kind 非 directed_supplement",
                                "定向补充": "recovers_run 指向首抽且 pass_kind=directed_supplement",
                                "同名重复处理": "钉名命中多个工作区时只取 P5_U12C_SOURCE_ROOT 之下的那份；"
                                                "本工作区没有才跨工作区放行",
                                "钉名": {"P5_U12C_FIRST": os.environ.get("P5_U12C_FIRST"),
                                         "P5_U12C_REPAIR": os.environ.get("P5_U12C_REPAIR")},
                                "首抽候选数": len(candidates["base"]),
                                "恢复候选数": len(candidates["repair"]),
                                "同一首抽的恢复轮总数": len(candidates["all_repair"]),
                                "补充轮候选数": len(candidates["directed"])}}


def load(path: pathlib.Path):
    return json.loads(path.read_text(encoding="utf-8"))


LAYERS = discover_layers()
FIRST_RUN = str(LAYERS["base_run_id"])
FIRST = LAYERS["base_dir"]
REPAIR = LAYERS["repair_dir"]
ROUND_DIRS = LAYERS["round_dirs"]
# 同一首抽的其它历史恢复轮：被采纳轮之外的 run 不再整块参与，而是逐条供回复核（追加式融合的唯一路径）。
HIST_DIRS = [d for d in LAYERS.get("all_repair_dirs", []) if d != REPAIR]
# 文献范围来自首抽 run 实际产出的分块，而不是代码里写死的编号。
DOCS = tuple(sorted({p.parent.parent.name for p in FIRST.glob("*/*/chunk_*.json")}))
if not DOCS:
    raise SystemExit(f"首抽 run {FIRST} 里没有分块产物，无法确定文献范围。")


def sha(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree(root: pathlib.Path) -> dict:
    if not root.exists():
        return {}
    return {str(p.relative_to(root)).replace("\\", "/"): sha(p) for p in sorted(root.rglob("*")) if p.is_file()}


def chunk_rows(root: pathlib.Path) -> dict:
    rows = {}
    for path in sorted(root.glob("*/*/chunk_*.json")):
        data = load(path)
        rows[(path.parent.parent.name, path.parent.name, path.stem.replace("chunk_", ""))] = data
    return rows


def payload_of(artifact: dict) -> dict:
    """A first-pass artifact keeps rows at the top level; recovery artifacts carry a `payload`."""
    body = artifact.get("payload") if isinstance(artifact.get("payload"), dict) else artifact
    return {"document_id": artifact["document_id"], "profile_id": artifact["profile_id"],
            "records": [dict(r) for r in (body.get("records") or []) if isinstance(r, dict)],
            "relations": [dict(r) for r in (body.get("relations") or []) if isinstance(r, dict)],
            "unresolved": [dict(r) for r in (body.get("unresolved") or []) if isinstance(r, dict)],
            "warnings": [dict(r) for r in (body.get("warnings") or []) if isinstance(r, dict)]}


def increment_rows(payload: dict) -> dict:
    """The rows a directed round added on top of the first pass are exactly the `S1_`-namespaced ones."""
    return {"records": [r for r in payload["records"] if str(r.get("record_id", "")).startswith("S1_")],
            "relations": [r for r in payload["relations"] if str(r.get("relation_id", "")).startswith("S1_")],
            "unresolved": payload["unresolved"]}


def namespace_batch(records: list[dict], relations: list[dict], tag: str) -> tuple[list[dict], list[dict]]:
    """Namespace one round's increments so layers cannot overwrite each other.

    Records and relations must be renamed in a single pass: relation endpoints point at record ids, so renaming
    the records without the matching endpoint rewrite leaves the batch dangling against itself.
    """
    rename = {}
    for rows, key in ((records, "record_id"), (relations, "relation_id")):
        for row in rows:
            value = row.get(key)
            if isinstance(value, str) and value:
                rename[value] = f"{tag}_{value}"
                row[key] = rename[value]
    for relation in relations:
        for key in ("subject_ref", "object_ref"):
            value = relation.get(key)
            if isinstance(value, str) and value in rename:
                relation[key] = rename[value]
    return records, relations


def norm(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def lineage_of(entry: dict, prefixed_id) -> list[str]:
    """Deterministic provenance label: which base payload and which directed round(s) carry this row."""
    match = re.match(r"^(R\d+)_", str(prefixed_id or ""))
    layers = list(entry["base_layers"])
    if match:
        layers.append(f"directed_{match.group(1)}")
    return sorted(set(layers))


def record_identity(row: dict) -> tuple:
    return (row.get("record_type"), norm(row.get("surface_form")), norm(row.get("canonical_label")),
            json.dumps(row.get("fields") or {}, sort_keys=True, ensure_ascii=False, default=str),
            row.get("origin"), row.get("information_status"))


def anchors_of(row: dict) -> list[dict]:
    seen, out = set(), []
    for anchor in row.get("source_anchors") or []:
        if not isinstance(anchor, dict):
            continue
        key = (anchor.get("element_id"), anchor.get("page"), anchor.get("locator"))
        if key not in seen:
            seen.add(key)
            out.append(anchor)
    return sorted(out, key=lambda a: (str(a.get("element_id")), str(a.get("locator"))))


# P5-S02 FAST-P02：出口只有一种合并语义——追加式逐条融合。整块替换（block_replace）已从生产路径移除，
# 不再提供环境变量开关；恢复轮被采纳只意味着它的行成为底块，其余层的行仍逐条供回复核而不是被覆盖。
FUSION_SEMANTICS = "append_rowwise_only"


def rel_identity(payload: dict, rel: dict) -> tuple:
    """与出口装配同一套关系语义身份，避免融合层和装配层用两套判据。"""
    index = {row.get("record_id"): row for row in payload["records"]}
    subject = index.get(rel.get("subject_ref")) or {}
    obj = index.get(rel.get("object_ref")) or {}
    return (rel.get("predicate"),
            record_identity(subject) if subject else rel.get("subject_ref"),
            record_identity(obj) if obj else (rel.get("object_ref") or rel.get("unresolved_target_type")),
            rel.get("directionality"))


def fuse_rows(doc: str, profile: str, base: dict, offered: list[tuple[str, dict]],
              citable: set[str]) -> tuple[dict, dict]:
    """知识级增量融合：整块替换改成逐行供回，正确知识不因某一层被采纳而丢失。

    本函数是出口唯一的合并路径（P5-S02 FAST-P02 起不再有整块替换分支）。
    `offered` 是 (命名空间标签, payload) 列表——首抽层与被采纳轮丢弃的历史恢复轮都逐条供回。
    判据不变：每条行都过未改动的 `validate_payload`，端点非法先走引擎自带的降级；
    一条行不合格只排除这一行（局部排除），不删 Schema 要求的字段，也不放宽契约。
    """
    union = {"document_id": doc, "profile_id": profile,
             "records": [dict(r) for r in base["records"]],
             "relations": [dict(r) for r in base["relations"]],
             "unresolved": [dict(r) for r in base["unresolved"]], "warnings": list(base["warnings"])}
    cand_records, cand_relations, per_tag = [], [], {}
    for tag, payload in offered:
        tagged_r, tagged_rel = namespace_batch([dict(r) for r in payload["records"]],
                                               [dict(r) for r in payload["relations"]], tag)
        cand_records += tagged_r
        cand_relations += tagged_rel
        per_tag[tag] = {"records": len(tagged_r), "relations": len(tagged_rel)}
    ident_in_union = {record_identity(r) for r in union["records"]}
    rel_in_union = {rel_identity(union, r) for r in union["relations"]}

    def errors_of(payload: dict) -> list[str]:
        return workflow.validate_payload(payload, citable, doc, profile, schema)

    admitted = {"records": 0, "relations": 0}
    # 降级行也计入 admitted_relations，但它们落在 unresolved 里，不是新增严格关系
    demoted_rows = 0
    admitted_by_layer = collections.defaultdict(lambda: {"records": 0, "relations": 0})
    excluded: list[dict] = []
    duplicate_identities = 0

    def layer_of(row_id) -> str:
        return str(row_id or "").split("_", 1)[0] or "?"

    for row in cand_records:
        if record_identity(row) in ident_in_union:
            # 同语义身份的行照样供回：出口装配折叠时会把两层的锚点并起来，证据不会只剩一块。
            duplicate_identities += 1
        trial = {**union, "records": union["records"] + [row]}
        if errors_of(trial):
            excluded.append({"kind": "record", "layer": layer_of(row.get("record_id")),
                             "row_id": row.get("record_id"),
                             "record_type": row.get("record_type"),
                             "surface_form": row.get("surface_form"),
                             "reason": "ROW_FAILED_STRICT_GATE",
                             "errors": [str(e) for e in errors_of(trial)][:4]})
            continue
        union = trial
        ident_in_union.add(record_identity(row))
        admitted["records"] += 1
        admitted_by_layer[layer_of(row.get("record_id"))]["records"] += 1

    by_id = {r.get("record_id"): r for r in union["records"]}
    for row in cand_relations:
        ident = rel_identity(union, row)
        if ident in rel_in_union:
            continue
        trial = {**union, "relations": union["relations"] + [row]}
        errs = errors_of(trial)
        if errs:
            demoted = {**trial, "records": [dict(r) for r in trial["records"]],
                       "relations": [dict(r) for r in trial["relations"]],
                       "unresolved": [dict(r) for r in trial["unresolved"]]}
            are.demote_invalid_relations(demoted, errs)
            if errors_of(demoted):
                endpoints = [row.get("subject_ref"), row.get("object_ref")]
                missing = [e for e in endpoints if e not in by_id]
                excluded.append({"kind": "relation", "layer": layer_of(row.get("relation_id")),
                                 "row_id": row.get("relation_id"),
                                 "predicate": row.get("predicate"),
                                 "subject_ref": row.get("subject_ref"),
                                 "object_ref": row.get("object_ref"),
                                 "endpoints_in_union": [bool(e) and e in by_id for e in endpoints],
                                 "reason": "RELATION_ENDPOINT_ABSENT" if missing else "ROW_FAILED_STRICT_GATE",
                                 "errors": [str(e) for e in errors_of(demoted)][:4]})
                continue
            union = demoted
            demoted_rows += 1
        else:
            union = trial
        rel_in_union.add(rel_identity(union, row))
        admitted["relations"] += 1
        admitted_by_layer[layer_of(row.get("relation_id"))]["relations"] += 1
    return union, {"admitted_records": admitted["records"], "admitted_relations": admitted["relations"],
                   "relations_demoted": demoted_rows,
                   "admitted_by_layer": {k: dict(v) for k, v in admitted_by_layer.items()},
                   "offered_by_layer": per_tag,
                   "excluded": excluded, "offered_records": len(cand_records),
                   "offered_relations": len(cand_relations),
                   "same_identity_rows_reoffered": duplicate_identities}


# ---------------------------------------------------------------- layers per chunk
cfg = workflow.config()
schema, runtime, terms, by_ref, crosswalk = workflow.load_prompt_material(cfg)
first = chunk_rows(FIRST)
repair = chunk_rows(REPAIR) if REPAIR.exists() else {}
rounds = [(path.name, chunk_rows(path)) for path in ROUND_DIRS]
hist_layers = [(f"HR{i}", path.name, chunk_rows(path)) for i, path in enumerate(HIST_DIRS, start=1)]

ir_texts: dict[str, dict] = {}
prep = load(SOURCE_ROOT / "preprocessing_manifest.json")
for row in prep.get("documents", []):
    if row["document_id"] in DOCS:
        ir_texts[row["document_id"]] = kcc.ir_element_texts(load(PILOT / pathlib.PureWindowsPath(row["document_ir"])))

routes = load(SOURCE_ROOT / "route_plan_manifest.json")
planned: dict[str, dict[str, list]] = collections.defaultdict(dict)
for row in routes["plans"]:
    path = row.get("route_plan_path")
    if not path or row["document_id"] not in DOCS:
        continue
    doc_plan = load(PILOT / pathlib.PureWindowsPath(path))
    grouped: dict[str, list] = collections.defaultdict(list)
    for task in (doc_plan.get("extraction_task_plan") or {}).get("extraction_tasks") or []:
        grouped[task.get("profile_id")].append(task)
    planned[row["document_id"]] = dict(grouped)

chunks, gate_ledger = [], []
for key in sorted(first):
    doc, profile, chunk = key
    if doc not in DOCS:
        continue
    first_artifact = first[key]
    base_payload = payload_of(first_artifact)
    lineage = [{"layer": "first_pass", "source": f"{FIRST_RUN}", "status": first_artifact.get("status"),
                "records": len(base_payload["records"]), "relations": len(base_payload["relations"]),
                "strict_pass": first_artifact.get("status") == "VALID"}]
    citable = set(first_artifact.get("citable_element_ids") or first_artifact.get("source_element_ids") or [])

    repair_artifact = repair.get(key)
    non_strict_base_rows: list[dict] = []
    if repair_artifact is not None:
        repair_payload = payload_of(repair_artifact)
        # 修复轮自己重新过闸，所以它的行成为底块；但底块不覆盖其他层——首抽与被采纳轮丢弃的历史轮逐条供回。
        if repair_artifact.get("status") == "VALID":
            strict_keys = {record_identity(row) for row in repair_payload["records"]}
            non_strict_base_rows = [row for row in base_payload["records"] if record_identity(row) not in strict_keys]
            first_payload = base_payload
            base_payload = repair_payload
            citable |= set(repair_artifact.get("citable_element_ids") or [])
            offered: list[tuple[str, dict]] = [("FP", first_payload)]
            for tag, run_name, artifacts in hist_layers:
                artifact = artifacts.get(key)
                if artifact is None:
                    continue
                citable |= set(artifact.get("citable_element_ids")
                               or artifact.get("source_element_ids") or [])
                offered.append((tag, payload_of(artifact)))
            base_payload, fusion = fuse_rows(doc, profile, repair_payload, offered, citable)
            strict_after = {record_identity(row) for row in base_payload["records"]}
            non_strict_base_rows = [row for row in first_payload["records"]
                                    if record_identity(row) not in strict_after]
            role = (f"row-level incremental fusion on the repair payload: offered "
                    f"{fusion['offered_records']}R/{fusion['offered_relations']}Rel "
                    f"{fusion['offered_by_layer']}, admitted "
                    f"{fusion['admitted_records']}R/{fusion['admitted_relations']}Rel "
                    f"(demoted {fusion['relations_demoted']}), excluded "
                    f"{len(fusion['excluded'])}")
            lineage.append({"layer": "repair_recovery", "source": REPAIR.name,
                            "status": repair_artifact.get("status"),
                            "records": len(base_payload["records"]),
                            "relations": len(base_payload["relations"]), "strict_pass": True,
                            "fusion_semantics": FUSION_SEMANTICS, "role": role, "fusion": fusion,
                            "first_pass_rows_not_in_strict_payload": len(non_strict_base_rows)})
        else:
            lineage.append({"layer": "repair_recovery", "source": REPAIR.name,
                            "status": repair_artifact.get("status"), "strict_pass": False,
                            "role": "repair did not reach VALID, first-pass payload retained as non-strict"})
        citable |= set(repair_artifact.get("citable_element_ids") or [])

    union = {"document_id": doc, "profile_id": profile,
             "records": list(base_payload["records"]), "relations": list(base_payload["relations"]),
             "unresolved": list(base_payload["unresolved"]), "warnings": list(base_payload["warnings"])}
    batches = []
    for index, (run_id, artifacts) in enumerate(rounds, start=1):
        artifact = artifacts.get(key)
        if artifact is None:
            continue
        merge = artifact.get("directed_merge") or {}
        citable |= set(merge.get("citable_element_ids") or []) | set(artifact.get("citable_element_ids") or [])
        added = increment_rows(payload_of(artifact)) if merge.get("adopted") else {"records": [], "relations": [],
                                                                                    "unresolved": []}
        tag = f"R{index}"
        round_records, round_relations = namespace_batch([dict(r) for r in added["records"]],
                                                         [dict(r) for r in added["relations"]], tag)
        batches.append({"tag": tag, "run_id": run_id, "index": index,
                        "records": round_records,
                        "relations": round_relations,
                        "unresolved": [dict(row) for row in added["unresolved"]],
                        "adopted_by_engine": bool(merge.get("adopted")),
                        "supplement_status": merge.get("supplement_status"),
                        "merged_errors_when_rejected": merge.get("merged_errors") or []})

    # Per-round gating: a batch the engine adopted is offered to the出口 on its own merits, so one incompatible
    # round cannot erase the knowledge another round added. Bigger batches go first (fewer arbitrary choices).
    parked_rows, rejected_batches = [], []
    for batch in sorted(batches, key=lambda b: -(len(b["records"]) + len(b["relations"]))):
        if not (batch["records"] or batch["relations"]):
            rejected_batches.append({"round": batch["tag"], "reason": "engine did not adopt this round",
                                     "supplement_status": batch["supplement_status"]})
            continue
        trial = {"document_id": doc, "profile_id": profile,
                 "records": union["records"] + list(batch["records"]),
                 "relations": union["relations"] + list(batch["relations"]),
                 "unresolved": union["unresolved"] + list(batch["unresolved"]),
                 "warnings": union["warnings"]}
        trial_errors = workflow.validate_payload(trial, citable, doc, profile, schema)
        demoted_now = []
        if trial_errors:
            demoted_now = are.demote_invalid_relations(trial, trial_errors)
            trial_errors = workflow.validate_payload(trial, citable, doc, profile, schema)
        if trial_errors:
            parked_rows += list(batch["records"]) + list(batch["relations"])
            rejected_batches.append({"round": batch["tag"], "reason": "batch could not pass the unchanged Validator "
                                     "against the already accepted payload", "errors": [str(e) for e in trial_errors][:8]})
            continue
        union = trial
        lineage.append({"layer": f"directed_round_{batch['index']}", "source": batch["run_id"],
                        "status": batch["supplement_status"], "adopted": True, "retained_in出口": True,
                        "added_records": len(batch["records"]), "added_relations": len(batch["relations"]),
                        "relations_demoted": len(demoted_now)})
    for batch in rejected_batches:
        batch.setdefault("retained_in出口", False)
        batch.setdefault("added_records", 0)
        batch.setdefault("added_relations", 0)
        if batch.get("round"):
            index = int(str(batch["round"])[1:])
            source = next((b["run_id"] for b in batches if b["index"] == index), None)
            lineage.append({"layer": f"directed_round_{index}", "source": source, "adopted": False,
                            "retained_in出口": False, "reason": batch["reason"]})

    errors = workflow.validate_payload(union, citable, doc, profile, schema)
    base_layers = ["repair_recovery"] if any(row["layer"] == "repair_recovery" and row.get("strict_pass")
                                             for row in lineage) else ["first_pass"]
    demoted_total = sum(row.get("relations_demoted", 0) for row in lineage)
    retained = [row for row in lineage if row.get("retained_in出口")]
    # The only way the accepted union can still fail is a base that never passed strictly, because each batch was
    # gated as it was admitted. Such a chunk stays visible as non-strict instead of being pushed through the出口.
    strict_pass = not errors
    row_bearing = [b for b in batches if b["records"] or b["relations"]]
    if not strict_pass:
        gate_step = "base_failed_strict_gate"
    elif not retained:
        gate_step = "no_round_increments_produced" if not row_bearing else "base_only_no_round_survived"
    else:
        gate_step = "base_and_rounds_all_strict"
    if not strict_pass:
        parked_rows += list(union["records"]) + list(union["relations"])

    # Coverage is measured against the full planned task set, which only the non-directed carrier holds: a directed
    # artifact's channels were cut down to its asked tasks and would score every other task as never sent.
    gated = dict(repair_artifact if repair_artifact is not None else first_artifact)
    gated["payload"] = union
    gated["chunk_id"] = chunk

    gate_ledger.append({"chunk": f"{doc}/{profile}/{chunk}", "first_pass_status": first_artifact.get("status"),
                        "layers": len(lineage), "records_in_union": len(union["records"]),
                        "relations_in_union": len(union["relations"]),
                        "unresolved_in_union": len(union["unresolved"]),
                        "citable_elements": len(citable), "strict_gate": "PASS" if strict_pass else "FAIL",
                        "gate_step": gate_step, "relations_demoted_to_unresolved": demoted_total,
                        "rounds_with_increments": len(row_bearing), "rounds_retained": len(retained),
                        "rejected_rounds": len(rejected_batches),
                        "validator_errors": [str(e) for e in errors][:30]})
    chunks.append({"key": key, "doc": doc, "profile": profile, "chunk": chunk, "payload": union,
                   "artifact": gated, "citable": citable, "lineage": lineage, "parked_rows": parked_rows,
                   "non_strict_base_rows": non_strict_base_rows,
                   "parked_errors": [e for row in rejected_batches for e in row.get("errors") or []],
                   "gate_step": gate_step,
                   "base_layers": base_layers, "strict_pass": strict_pass})

# Increments the union gate could not absorb are exported with the assembly pass below.

# ---------------------------------------------------------------- document assembly + dedup
records_out, relations_out, rejected_rows = [], [], []
# 端点无法唯一定位的关系不进严格出口，但整行（含锚点）保留在这里，随后进 unresolved 缺口登记
endpoint_gap_rows: list[dict] = []
endpoint_gap_report = collections.Counter()
for entry in chunks:
    for row in entry["parked_rows"]:
        identifier = row.get("record_id") or row.get("relation_id")
        rejected_rows.append({"document_id": entry["doc"], "profile_id": entry["profile"],
                              "chunk_id": entry["chunk"],
                              "row_uid": f"{entry['doc']}|{entry['profile']}|{entry['chunk']}|{identifier}",
                              "row": row, "gate_step": entry["gate_step"], "reason": "UNION_FAILED_STRICT_GATE",
                              "union_validator_errors": entry["parked_errors"][:8]})
dedup_report = collections.Counter()
for entry in chunks:
    for row in entry["non_strict_base_rows"]:
        rejected_rows.append({"document_id": entry["doc"], "profile_id": entry["profile"],
                              "chunk_id": entry["chunk"],
                              "row_uid": f"{entry['doc']}|{entry['profile']}|{entry['chunk']}|"
                                         f"{row.get('record_id')}",
                              "row": row, "gate_step": entry["gate_step"],
                              "reason": "FIRST_PASS_ROW_NOT_CARRIED_BY_STRICT_REPAIR_PAYLOAD",
                              "strict_pass_lineage": False})
for doc in DOCS:
    doc_chunks = [row for row in chunks if row["doc"] == doc]
    survivors: dict[tuple, dict] = {}
    # 语义身份 → 存活出口行：关系端点靠身份解析，而不是靠只有 record_id 的文档级映射
    identity_uid: dict[tuple, str] = {}
    for entry in doc_chunks:
        for record in entry["payload"]["records"]:
            identity = record_identity(record)
            uid = f"{doc}|{entry['profile']}|{entry['chunk']}|{record.get('record_id')}"
            row = {"row_uid": uid, "document_id": doc, "record_id": record.get("record_id"),
                   "record_type": record.get("record_type"), "surface_form": record.get("surface_form"),
                   "canonical_label": record.get("canonical_label"),
                   "vocabulary_ref": record.get("vocabulary_ref"),
                   "mapping_status": record.get("mapping_status"),
                   "information_status": record.get("information_status"), "origin": record.get("origin"),
                   "fields": record.get("fields") or {},
                   "provenance": record.get("provenance") or {},
                   "anchors": anchors_of(record),
                   "profile_id": entry["profile"], "chunk_id": entry["chunk"],
                   "strict_gate": "PASS" if entry["strict_pass"] else "FAIL",
                   "lineage": lineage_of(entry, record.get("record_id"))}
            if not entry["strict_pass"]:
                rejected_rows.append({**row, "reason": "CHUNK_UNION_FAILED_STRICT_GATE"})
                continue
            if identity in survivors:
                keep = survivors[identity]
                identity_uid[identity] = keep["row_uid"]
                for anchor in row["anchors"]:
                    if anchor not in keep["anchors"]:
                        keep["anchors"].append(anchor)
                keep["duplicate_of"] = keep.get("duplicate_of", []) + [uid]
                keep["source_chunks"] = keep.get("source_chunks", []) + [f"{entry['profile']}/{entry['chunk']}"]
                keep["lineage"] = sorted(set(keep["lineage"]) | set(row["lineage"]))
                dedup_report["records_collapsed"] += 1
                continue
            survivors[identity] = row
            identity_uid[identity] = uid
            records_out.append(row)

    # 同名 record_id 会在不同分块被重复使用：按 id 收集全部候选记录，端点再靠语义身份定到唯一存活行。
    doc_records: dict[str, list[dict]] = collections.defaultdict(list)
    for entry in doc_chunks:
        for record in entry["payload"]["records"]:
            doc_records[str(record.get("record_id"))].append(record)

    def resolve_endpoint(ref, local_index: dict):
        """Return (surviving_row_uid, endpoint_record, status) for one relation endpoint reference."""
        if not ref:
            return None, None, "EMPTY_REF"
        record = local_index.get(str(ref))
        if record is not None:
            uid = identity_uid.get(record_identity(record))
            if uid is None:
                return None, record, "RECORD_NOT_IN_STRICT_EXIT"
            return uid, record, ("SAME_CHUNK_ROW" if uid.split("|")[-1] == str(ref) else "DEDUP_COLLAPSED")
        candidates = doc_records.get(str(ref)) or []
        if not candidates:
            return None, None, "NO_RECORD_WITH_REF"
        located = {identity_uid[record_identity(c)] for c in candidates if record_identity(c) in identity_uid}
        if len(located) == 1:
            uid = next(iter(located))
            return uid, next(c for c in candidates if identity_uid.get(record_identity(c)) == uid), "OTHER_CHUNK"
        return None, None, ("AMBIGUOUS_ID_MULTIPLE_IDENTITIES" if located else "NO_SURVIVING_RECORD")

    seen_rel: dict[tuple, dict] = {}
    for entry in doc_chunks:
        local_index = {row.get("record_id"): row for row in entry["payload"]["records"]}
        for relation in entry["payload"]["relations"]:
            subject_uid, subject, subject_status = resolve_endpoint(relation.get("subject_ref"), local_index)
            object_uid, obj, object_status = resolve_endpoint(relation.get("object_ref"), local_index)
            subject = subject or {}
            obj = obj or {}
            identity = (relation.get("predicate"),
                        record_identity(subject) if subject else relation.get("subject_ref"),
                        record_identity(obj) if obj else (relation.get("object_ref")
                                                          or relation.get("unresolved_target_type")),
                        relation.get("directionality"))
            uid = f"{doc}|{entry['profile']}|{entry['chunk']}|{relation.get('relation_id')}"
            row = {"row_uid": uid, "document_id": doc, "relation_id": relation.get("relation_id"),
                   "predicate": relation.get("predicate"), "subject_ref": relation.get("subject_ref"),
                   "object_ref": relation.get("object_ref"),
                   "subject_row_uid": subject_uid, "object_row_uid": object_uid,
                   "endpoint_resolution": {"subject": subject_status, "object": object_status},
                   "subject_surface": subject.get("surface_form") or relation.get("subject_ref"),
                   "subject_type": subject.get("record_type"),
                   "object_surface": obj.get("surface_form") or relation.get("object_ref"),
                   "object_type": obj.get("record_type") or relation.get("unresolved_target_type"),
                   "qualifiers": relation.get("qualifiers") or {},
                   "mapping_status": relation.get("mapping_status"),
                   "origin": relation.get("origin"), "anchors": anchors_of(relation),
                   "profile_id": entry["profile"], "chunk_id": entry["chunk"],
                   "strict_gate": "PASS" if entry["strict_pass"] else "FAIL",
                   "lineage": lineage_of(entry, relation.get("relation_id"))}
            if not entry["strict_pass"]:
                rejected_rows.append({**row, "reason": "CHUNK_UNION_FAILED_STRICT_GATE"})
                continue
            # 端点无法唯一定位到一条出口记录时，这条关系不作为有效严格关系输出（PI FAST-P02 §4）。
            # 原始科学信息与证据不删：整行连同锚点进 unresolved 缺口登记，等人/后续轮补。
            if not subject_uid or not object_uid:
                failed_status = object_status if object_uid is None else subject_status
                if not relation.get("object_ref"):
                    reason = "RELATION_OBJECT_REF_EMPTY"
                elif not relation.get("subject_ref"):
                    reason = "RELATION_SUBJECT_REF_EMPTY"
                else:
                    reason = f"RELATION_ENDPOINT_{failed_status}"
                endpoint_gap_rows.append({**row, "reason": reason,
                                          "knowledge_disposition": "OPEN_RELATION_PENDING_ENDPOINT",
                                          "raw_relation_fields": {k: relation.get(k) for k in
                                                                  ("subject_ref", "object_ref",
                                                                   "unresolved_target_type", "source_relation_ref")}})
                endpoint_gap_report[reason] += 1
                continue
            if identity in seen_rel:
                keep = seen_rel[identity]
                for anchor in row["anchors"]:
                    if anchor not in keep["anchors"]:
                        keep["anchors"].append(anchor)
                keep["duplicate_of"] = keep.get("duplicate_of", []) + [uid]
                keep["lineage"] = sorted(set(keep["lineage"]) | set(row["lineage"]))
                dedup_report["relations_collapsed"] += 1
                continue
            seen_rel[identity] = row
            relations_out.append(row)

# 端点存活行的 record_id：原始 ref 字符串在去重折叠后会指向别称，按 id 连接时需要这一列
uid_to_record_id = {row["row_uid"]: row["record_id"] for row in records_out}
for row in relations_out + endpoint_gap_rows:
    for side in ("subject", "object"):
        row[f"{side}_record_id"] = uid_to_record_id.get(row[f"{side}_row_uid"])

endpoint_resolution_census = collections.Counter()
for row in relations_out:
    for side in ("subject", "object"):
        endpoint_resolution_census[f"{side}:{row['endpoint_resolution'][side]}"] += 1

# 出口自检（宁可不产出，也不产出带悬空端点的严格关系）：每条严格关系两端都要能落到记录表的行上
surviving_uids = {row["row_uid"] for row in records_out}
broken = [row["row_uid"] for row in relations_out
          if not row["subject_row_uid"] or not row["object_row_uid"]
          or not row["subject_ref"] or not row["object_ref"]
          or row["subject_row_uid"] not in surviving_uids
          or row["object_row_uid"] not in surviving_uids]
if broken:
    raise SystemExit(f"严格关系表仍有悬空端点，出口不予签发：{broken[:10]}")

# unresolved rows (the explicit gap register) are knowledge-channel output, not facts: kept, never counted as facts
unresolved_out = []
for entry in chunks:
    for row in entry["payload"]["unresolved"]:
        unresolved_out.append({"document_id": entry["doc"], "profile_id": entry["profile"],
                               "chunk_id": entry["chunk"], "strict_gate": "PASS" if entry["strict_pass"] else "FAIL",
                               "row": row})
# 端点待补的关系整行进同一个缺口登记：不作为严格关系输出，但科学信息、证据和原始字段都留得住
for row in endpoint_gap_rows:
    unresolved_out.append({"document_id": row["document_id"], "profile_id": row["profile_id"],
                           "chunk_id": row["chunk_id"], "strict_gate": "PASS",
                           "gap_class": "RELATION_ENDPOINT_INCOMPLETE",
                           "row": {**row, "next_step": "定位/补全另一端记录后按同一 Validator 重新过闸"}})

# evidence rows: every anchor joined to the IR element it cites
citable_by_key = {(entry["doc"], entry["profile"], entry["chunk"]): entry["citable"] for entry in chunks}
gap_uids = {row["row_uid"] for row in endpoint_gap_rows}
evidence_out = []
for row in records_out + relations_out + endpoint_gap_rows:
    kind = ("record" if "record_id" in row
            else "relation_endpoint_gap" if row["row_uid"] in gap_uids else "relation")
    citable = citable_by_key.get((row["document_id"], row["profile_id"], row["chunk_id"]), set())
    for anchor in row["anchors"]:
        element_id = anchor.get("element_id")
        text = ir_texts.get(row["document_id"], {}).get(element_id, "")
        evidence_out.append({"row_uid": row["row_uid"], "row_kind": kind,
                             "row_identity": row.get("surface_form") or row.get("predicate"),
                             "document_id": row["document_id"], "profile_id": row["profile_id"],
                             "chunk_id": row["chunk_id"], "element_id": element_id,
                             "element_type": anchor.get("element_type"), "page": anchor.get("page"),
                             "locator": anchor.get("locator"),
                             "element_found_in_ir": bool(text),
                             "element_in_chunk_citable_set": element_id in citable,
                             "element_text_excerpt": kcc.norm_text(text)[:220]})

# ---------------------------------------------------------------- coverage on the final gated state
reports = []
for entry in chunks:
    report = kcc.classify_chunk(planned_tasks=planned.get(entry["doc"], {}).get(entry["profile"], []),
                                 artifact=entry["artifact"], stage="final_merged",
                                 ir_texts=ir_texts.get(entry["doc"], {}))
    report["first_pass_status"] = next(row["status"] for row in entry["lineage"] if row["layer"] == "first_pass")
    reports.append(report)
coverage_final = {"rollup": kcc.rollup(reports),
                  "chunks": reports,
                  "rule": "the ruler is re-run on the union payload that the strict gate passed, against the "
                          "planned task set held by the non-directed carrier artifact, so these figures are "
                          "comparable with the U10b baseline rollup instead of a directed pass's narrowed channel"}

# ---------------------------------------------------------------- write (staging)
STAGE.mkdir(parents=True, exist_ok=True)


def write_jsonl(name: str, rows: list[dict]) -> dict:
    path = STAGE / name
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    return {"path": str(path), "rows": len(rows), "bytes": path.stat().st_size, "sha256": sha(path)}


def write_json(name: str, payload) -> dict:
    path = STAGE / name
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": sha(path)}


fusion_stats = [row["fusion"] for entry in chunks for row in entry["lineage"] if row.get("fusion")]
fusion_excluded = [{"chunk": f"{entry['doc']}/{entry['profile']}/{entry['chunk']}", **x}
                   for entry in chunks for row in entry["lineage"]
                   for x in (row.get("fusion") or {}).get("excluded") or []]
def _merge_layer_stats(key: str) -> dict:
    out: dict = collections.defaultdict(int)
    for f in fusion_stats:
        for tag, stat in (f.get(key) or {}).items():
            for kind, n in (stat.items() if isinstance(stat, dict) else []):
                out[f"{tag}.{kind}"] += n
    return dict(out)


# 历史恢复轮里，所在块以首抽为底（未被整块替换）时无需供回；如实登记而不是静默跳过。
fused_keys = {(entry["doc"], entry["profile"], entry["chunk"])
              for entry in chunks for row in entry["lineage"] if row.get("fusion")}
hist_not_offered = []
for _tag, _run, _artifacts in hist_layers:
    for key, artifact in _artifacts.items():
        if key in fused_keys or key not in first:
            continue
        body = payload_of(artifact)
        hist_not_offered.append({"chunk": "/".join(key), "layer": _tag, "run": _run,
                                 "records": len(body["records"]), "relations": len(body["relations"])})
fusion_summary = {
    "mode": FUSION_SEMANTICS, "chunks_fused": len(fusion_stats),
    "offered_records": sum(f["offered_records"] for f in fusion_stats),
    "offered_relations": sum(f["offered_relations"] for f in fusion_stats),
    "records_admitted": sum(f["admitted_records"] for f in fusion_stats),
    "relations_admitted": sum(f["admitted_relations"] for f in fusion_stats),
    "relations_demoted_to_unresolved": sum(f.get("relations_demoted", 0) for f in fusion_stats),
    "offered_by_layer": _merge_layer_stats("offered_by_layer"),
    "admitted_by_layer": _merge_layer_stats("admitted_by_layer"),
    "historical_recovery_runs": [d.name for d in HIST_DIRS],
    "historical_rows_not_offered": hist_not_offered,
    "same_identity_rows_reoffered": sum(f["same_identity_rows_reoffered"] for f in fusion_stats),
    "rows_excluded_locally": len(fusion_excluded),
    "exclusion_reasons": dict(collections.Counter(x["reason"] for x in fusion_excluded)),
}

artifacts = {
    "records.jsonl": write_jsonl("records.jsonl", records_out),
    "relations.jsonl": write_jsonl("relations.jsonl", relations_out),
    "evidence.jsonl": write_jsonl("evidence.jsonl", evidence_out),
    "unresolved.jsonl": write_jsonl("unresolved.jsonl", unresolved_out),
    "rejected_union_rows.jsonl": write_jsonl("rejected_union_rows.jsonl", rejected_rows),
    "fusion_excluded_rows.jsonl": write_jsonl("fusion_excluded_rows.jsonl", fusion_excluded),
    "chunk_gate.json": write_json("chunk_gate.json", gate_ledger),
    "coverage_final.json": write_json("coverage_final.json", coverage_final),
}

origin_census = collections.Counter(row["origin"] for row in records_out)
information_census = collections.Counter(row["information_status"] for row in records_out)
type_census = collections.Counter(row["record_type"] for row in records_out)
predicate_census = collections.Counter(row["predicate"] for row in relations_out)
lineage_census = collections.Counter()
for row in records_out:
    lineage_census["+".join(row["lineage"])] += 1

manifest = {
    "unit": "P5-S02.6-U12c single final data出口",
    "created_at": datetime.now(timezone.utc).isoformat(),
    "sources": {
        "documents_derived_from_first_pass": list(DOCS),
        "layer_discovery": {"basis": LAYERS["selection_basis"], "skipped": LAYERS["skipped"],
                            "source_root": str(SOURCE_ROOT),
                            "pinned": {"P5_U12C_FIRST": os.environ.get("P5_U12C_FIRST"),
                                       "P5_U12C_REPAIR": os.environ.get("P5_U12C_REPAIR")}},
        "first_pass": {"dir": str(FIRST), "run": FIRST_RUN,
                       "manifest_sha256": sha(FIRST / "run_manifest.json")},
        "repair_recovery": {"dir": str(REPAIR), "present": REPAIR.exists(),
                            "artifacts": len(repair),
                            "manifest_sha256": sha(REPAIR / "run_manifest.json") if REPAIR.exists() else None},
        "directed_rounds": [{"dir": str(path), "manifest_sha256": sha(path / "run_manifest.json")}
                            for path in ROUND_DIRS],
        "document_ir": {row["document_id"]: str(PILOT / pathlib.PureWindowsPath(row["document_ir"]))
                        for row in prep.get("documents", []) if row["document_id"] in DOCS},
        "schema_version": schema["schema_metadata"]["version"],
        "validator": "pilot_llm_workflow.validate_payload (unchanged)",
    },
    "construction_rules": {
        "base_fusion": "追加式逐条融合（无生产开关）：以被采纳的修复块为底，把被整块替换会丢掉的首抽行与被采纳轮"
                       "丢弃的历史恢复轮行逐条重新过同一 Validator 后增量合并（重复行也供回以便折叠时并入锚点），"
                       "单条不合格只局部排除",
        "endpoint_resolution": "关系端点先在所属分块内按 record_id 找到记录，再按该记录的语义身份定位去重后的存活行"
                               "（record_id 会在分块间重复使用，只按 id 建文档级映射会后写覆盖）；空 ref 或无法唯一"
                               "定位的关系整行改记入 unresolved，并计入 totals.relation_endpoint_integrity",
        "base_per_chunk": "the newest strictly-gated payload for that chunk (repair recovery if it passed, else "
                          "the first pass)",
        "rounds": "each adopted round contributes only its `S1_` increment rows; rounds are unioned, never summed "
                  "onto each other, because they are siblings on the first pass",
        "re_gate": "the union is re-gated through the unchanged validate_payload; an illegal edge first goes through "
                   "the engine's own demote_invalid_relations (sentence kept in unresolved), and a union that still "
                   "fails exports its increments to rejected_union_rows.jsonl instead of deleting content",
        "dedup": "collapse only rows identical in record_type/surface_form/canonical_label/fields/origin/"
                 "information_status (or predicate + both endpoint identities + directionality); anchors and "
                 "lineage are unioned, so distinct samples/conditions/values/semantics stay separate rows",
        "not_counted_as_facts": ["expert registry terms and assertion profiles", "planned extraction tasks",
                                 "targeted-evidence locator rows", "unresolved gap rows"],
    },
    "totals": {
        "chunks_in出口": len(chunks),
        "chunks_strict_pass": sum(1 for row in gate_ledger if row["strict_gate"] == "PASS"),
        "chunks_strict_fail": sum(1 for row in gate_ledger if row["strict_gate"] == "FAIL"),
        "records": len(records_out), "relations": len(relations_out), "evidence_rows": len(evidence_out),
        "unresolved_rows": len(unresolved_out), "rejected_rows": len(rejected_rows),
        "per_document": {doc: {"records": sum(1 for r in records_out if r["document_id"] == doc),
                               "relations": sum(1 for r in relations_out if r["document_id"] == doc),
                               "evidence": sum(1 for r in evidence_out if r["document_id"] == doc),
                               "unresolved": sum(1 for r in unresolved_out if r["document_id"] == doc)}
                         for doc in DOCS},
        "dedup_collapsed": dict(dedup_report),
        "relation_endpoint_integrity": {
            "strict_relations": len(relations_out),
            "endpoint_resolution_census": dict(endpoint_resolution_census),
            "routed_out_of_strict_to_unresolved": len(endpoint_gap_rows),
            "reasons": dict(endpoint_gap_report),
            "row_uids": [row["row_uid"] for row in endpoint_gap_rows],
            "strict_relations_still_dangling": len(broken),
            "rule": "端点为空或无法唯一定位到一条出口记录的关系不进 relations.jsonl；整行（含锚点与原始 ref 字段）"
                    "写入 unresolved.jsonl 并标 gap_class=RELATION_ENDPOINT_INCOMPLETE",
        },
        "fusion": fusion_summary,
        "rows_by_lineage": dict(lineage_census),
        "rows_by_origin": dict(origin_census),
        "rows_by_information_status": dict(information_census),
        "records_by_type": dict(type_census),
        "relations_by_predicate": dict(predicate_census),
        "anchors_not_in_ir": sum(1 for row in evidence_out if not row["element_found_in_ir"]),
        "anchors_outside_chunk_citable_set": sum(1 for row in evidence_out
                                                 if not row["element_in_chunk_citable_set"]),
        "not_counted_as_extracted_facts": {
            "planned_extraction_tasks_in_scope": sum(len(rows) for doc in DOCS for rows in planned.get(doc, {}).values()),
            "unique_planned_task_ids": len({task.get("task_id") for doc in DOCS
                                            for rows in planned.get(doc, {}).values() for task in rows}),
            "evidence_locator_rows_chunk_sum": (load(FIRST / "run_manifest.json").get("evidence_localization") or {})
            .get("evidence_rows_verified_verbatim_chunk_sum"),
            "evidence_locator_rows_note": f"sum over the {len(chunks)} chunk reports; a document's endpoint evidence repeats "
            "across its own chunks, so this is a chunk total and not a count of distinct source rows",
            "planned_directives_with_located_evidence": (load(FIRST / "run_manifest.json")
                                                          .get("knowledge_channels") or {})
            .get("directives_with_located_evidence"),
            "expert_registry_terms_in_runtime": len(terms) if hasattr(terms, "__len__") else None,
            "unresolved_gap_rows": len(unresolved_out),
            "note": "these are pipeline scaffolding: they prove a task was asked and where its evidence sits, but "
                    "none of them is a statement the extractor asserted, so none is in the record/relation totals.",
        },
    },
    "coverage": {"final_rollup_state_totals": coverage_final["rollup"]["state_totals"],
                 "baseline_u10b_state_totals": {"COVERED_IN_CHUNK_EVIDENCE": 20, "COVERED_BY_OFF_CHUNK_EVIDENCE": 3,
                                                "EXPLICIT_UNRESOLVED_WITH_REASON": 65, "SENT_BUT_NOT_ADDRESSED": 7,
                                                "SENT_BUT_CHUNK_OUTPUT_EMPTY": 0, "NOT_SENT_TO_REQUEST": 45}},
    "artifacts": artifacts,
    "protected_tree_before_install": {name: len(tree(root)) for name, root in PROTECTED.items()},
}
manifest["artifacts"]["manifest_self"] = "(this file)"
(STAGE / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1, default=str),
                                     encoding="utf-8")

print(json.dumps({"chunks": len(chunks),
                  "fusion_semantics": FUSION_SEMANTICS,
                  "relation_endpoint_gap_rows": len(endpoint_gap_rows),
                  "relation_endpoint_gap_reasons": dict(endpoint_gap_report),
                  "strict_pass": manifest["totals"]["chunks_strict_pass"],
                  "strict_fail": manifest["totals"]["chunks_strict_fail"],
                  "records": len(records_out), "relations": len(relations_out),
                  "evidence": len(evidence_out), "unresolved": len(unresolved_out),
                  "rejected": len(rejected_rows), "collapsed": dict(dedup_report),
                  "coverage": coverage_final["rollup"]["state_totals"]},
                 ensure_ascii=False, indent=1))
print("== staged in", STAGE)
