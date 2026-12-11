"""P5-S02.7 FAST-T01: 开放科学关系分层与候选关联（离线重放，0 次 LLM 调用）。

把「关系发现 / 标准化 / 科学可信度」三件事拆开：
  relation_tier   = STANDARD | OPEN | RELATED      （映射状态：Schema/注册表能不能表达）
  evidence_status = EXPLICIT | CONTEXTUAL | CANDIDATE | UNSUPPORTED （可信度：原文支持到哪一层）
Profile 只负责推荐字段与标准关系，不再充当所有科学关系的准入白名单：
  * 谓词在 v0.4 全局 Schema 合法且端点类型落在 domain/range 内 → STANDARD（允许跨 Profile 标准化）；
  * 语义明确但 Schema 端点/谓词表达不了 → OPEN（独立扩展出口，不改核心 Schema，不放宽 Validator）；
  * 原文支持存在联系但关系类型定不下来 → RELATED；
  * 只有术语同现、没有科学依据 → 只进审计台账（UNSUPPORTED），不生成边。
候选样品一律保留为多条候选边并共享 candidate_group_id，不强制选唯一对象，也不计入严格事实。

输出目录 output_s027/open_knowledge/：open_relations.jsonl / candidate_links.jsonl /
relation_admission_ledger.jsonl / open_knowledge_manifest.json。final_knowledge/ 出口只读不改。
"""
from __future__ import annotations

import collections
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import sys
import time

import yaml

PILOT = pathlib.Path(__file__).resolve().parents[1]
STARTED = time.perf_counter()
sys.path.insert(0, str(PILOT / "tools"))
# 复用生产链的 IR 读取器，而不是另写一个解析器：证据核对必须和出口用的是同一份原文视图。
import knowledge_coverage_checker as kcc  # noqa: E402

def _env_path(name: str, default: pathlib.Path) -> pathlib.Path:
    raw = os.environ.get(name)
    return pathlib.Path(raw) if raw else default


OUT = _env_path("P5_ORA_ROOT", PILOT / "output_s027")
DEST = _env_path("P5_ORA_DEST", OUT / "open_knowledge")
SCHEMA_PATH = _env_path("P5_ORA_SCHEMA",
                        PILOT.parents[1] / "proposed_schemas" / "catalysis_expert_feedback_schema_v0_4.yaml")
# 首轮 / 恢复轮的 payload 面：按目录取，首轮取工作区里时间戳最早的 llm_run_*（历史批只有一轮）
_ex_dir = OUT / "llm_extractions"
_ex_runs = sorted(p for p in (_ex_dir.iterdir() if _ex_dir.is_dir() else ()) if p.is_dir())
FIRST_RUN = _env_path("P5_ORA_FIRST_RUN",
                      _ex_runs[0] if _ex_runs else _ex_dir / "llm_run_20261208T060152Z")
_repair = os.environ.get("P5_ORA_REPAIR_RUNS")
if _repair:
    REPAIR_RUNS = [pathlib.Path(x) for x in _repair.split(";") if x.strip()]
elif (OUT / "auto_recovery").exists():
    REPAIR_RUNS = sorted(p for p in (OUT / "auto_recovery").iterdir() if p.is_dir())
else:
    REPAIR_RUNS = [OUT / "auto_recovery" / "recovery_run_20261208T062454Z",
                   OUT / "auto_recovery" / "recovery_run_20261208T072034Z"]
FACT_DIR = _env_path("P5_ORA_FACT_DIR", PILOT / "s027_real_objects")

# OPEN 关系的语义命名：不改 Schema，只在扩展出口里给出一条人可读、可复核的关系语义。
OPEN_SEMANTICS = {
    "HAS_CONDITION": ("MEASURED_UNDER_CONDITIONS", "该测量/性能结果是在这组实验条件下报告的"),
    "HAS_VALUE": ("RESULT_HAS_VALUE", "该科学结果对应的数值记录"),
    "ABOUT_SAMPLE": ("REPORTED_FOR_SAMPLE", "该观察/结论是针对这个样品报告的"),
    "HAS_PROPERTY": ("SAMPLE_HAS_PROPERTY", "该样品具有这一性能属性"),
    "HAS_FEATURE": ("PROCESS_SHOWS_FEATURE", "该过程/观察呈现这一特征"),
    "CORRELATES_WITH": ("COVARIES_WITH", "两项性能/属性在同一样品上同向变化"),
}


def sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def relp(p: pathlib.Path) -> str:
    return p.relative_to(OUT).as_posix() if str(p).startswith(str(OUT)) else p.as_posix()


def jsonl(p: pathlib.Path) -> list[dict]:
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def norm(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


# ---------------------------------------------------------------- Schema 契约
schema = yaml.safe_load(SCHEMA_PATH.read_text(encoding="utf-8"))
PRED_SPEC = {r["id"]: r for r in schema.get("canonical_predicates", []) if isinstance(r, dict)}
RECORD_TYPES = set(schema.get("record_types", {}))


def endpoint_ok(pred: str, side: str, rtype: str | None) -> bool:
    if pred not in PRED_SPEC or not rtype:
        return False
    allowed = {t.strip() for t in str(PRED_SPEC[pred].get(side, "")).split("|") if t.strip()}
    return rtype in allowed


def resolve(doc: str, chunk_key: tuple, ref: str | None, hint_type: str | None = None):
    """把一个端点引用解析成盘上真实存在的记录；解析路径写进 basis，供复核。

    先在本 payload 自己的记录里找（被后续恢复轮顶掉的首跑关系也在这里成立），
    再退到已采用出口记录、整篇 payload 记录、样品身份登记表。
    """
    if not ref:
        return None, "NO_REF", None
    own = payload_records.get(chunk_key, {})
    if ref in own:
        return own[ref], "SAME_PAYLOAD", None
    adopted_chunk = by_chunk.get(chunk_key, {})
    if ref in adopted_chunk:
        return adopted_chunk[ref], "SAME_CHUNK_ADOPTED", None
    same_id = by_doc_id.get((doc, ref), [])
    if len(same_id) == 1:
        return same_id[0], "CROSS_CHUNK_UNIQUE_ID", None
    if len(same_id) > 1:
        typed = [x for x in same_id if not hint_type or x.get("record_type") == hint_type]
        if len(typed) == 1:
            return typed[0], "CROSS_CHUNK_UNIQUE_ID_AND_TYPE", None
        return None, "AMBIGUOUS_ID_REUSE", same_id
    payload_ids = payload_by_doc_id.get((doc, ref), [])
    if len(payload_ids) == 1:
        return payload_ids[0], "CROSS_PAYLOAD_UNIQUE_ID", None
    if len(payload_ids) > 1:
        typed = [x for x in payload_ids if not hint_type or x.get("record_type") == hint_type]
        if len(typed) == 1:
            return typed[0], "CROSS_PAYLOAD_UNIQUE_ID_AND_TYPE", None
        return None, "AMBIGUOUS_ID_REUSE", payload_ids
    ent = entity_by_label.get((doc, norm(ref)), [])
    if len(ent) == 1:
        return ent[0], "ENTITY_REGISTER", None
    return None, ("AMBIGUOUS_ENTITY_LABEL" if ent else "UNRESOLVED"), None


# ---------------------------------------------------------------- 输入装载
exit_relations = jsonl(OUT / "final_knowledge" / "relations.jsonl")
exit_records = jsonl(OUT / "final_knowledge" / "records.jsonl")
unresolved = jsonl(OUT / "final_knowledge" / "unresolved.jsonl")
rejected = jsonl(OUT / "final_knowledge" / "rejected_union_rows.jsonl")
entities = jsonl(OUT / "entities" / "unified_entities.jsonl")
evidence_rows = jsonl(OUT / "final_knowledge" / "evidence.jsonl")
facts = jsonl(FACT_DIR / "fact_linkage_classification.jsonl")
checks = {c["fact_id"]: c for c in jsonl(FACT_DIR / "correctness_checks.jsonl")}
# 批内审计件只在历史 FU003 批存在：缺件时相应维度按「未评」处理并在 manifest 点名，不补造
_cr_path = OUT / "contract_replay_by_chunk_three_docs.json"
contract_replay = json.loads(_cr_path.read_text(encoding="utf-8")) if _cr_path.exists() else {}
_prep_path = OUT / "preprocessing_manifest.json"
OPTIONAL_ABSENT = [n for n, p in (("fact_universe", FACT_DIR / "fact_linkage_classification.jsonl"),
                                  ("contract_replay", _cr_path),
                                  ("preprocessing_manifest", _prep_path)) if not p.exists()]
# 事实宇宙是 T02 审计件：fact_id 与 member_record_row_uids 只在产出它的那一批判决面里有效。
# 吃别批的宇宙会让候选边带上新批次查不到的记录号，所以按宇宙自己 manifest 声明的输入根做结构核对。
_uni_manifest = FACT_DIR / "t02_manifest.json"
_uni_root = ""
if _uni_manifest.exists():
    _uni_entities = str((json.loads(_uni_manifest.read_text(encoding="utf-8")).get("inputs")
                         or {}).get("entities") or "")
    if _uni_entities:
        _uni_root = str(pathlib.Path(_uni_entities).resolve().parent)
facts_foreign_batch = bool(_uni_root) and _uni_root != str(OUT.resolve())
_facts_declared = len(facts)
if facts_foreign_batch:
    facts, checks = [], {}

exit_row_uids = {r["row_uid"] for r in exit_relations}
# 出口记录索引：record_id 在跨块之间会复用，所以按「同块优先、整篇唯一」两级解析。
adopted_by_uid = {r["row_uid"]: r for r in exit_records}
by_chunk: dict[tuple, dict] = collections.defaultdict(dict)
by_doc_id: dict[tuple, list[dict]] = collections.defaultdict(list)
for r in exit_records:
    key = (r["document_id"], r["profile_id"], r["chunk_id"])
    by_chunk[key][r["record_id"]] = r
    by_doc_id[(r["document_id"], r["record_id"])].append(r)
entity_by_label: dict[tuple, list[dict]] = collections.defaultdict(list)
for e in entities:
    entity_by_label[(e["document_id"], e.get("normalized_surface_form") or norm(e.get("surface_form")))].append(e)

# 每块被 profile 契约允许的谓词（用于给 STANDARD 打标「跨 Profile 标准化」）
usable_by_chunk: dict[str, set[str]] = {}
blocked_by_chunk: dict[str, set[str]] = {}
for c in contract_replay.get("chunks", []):
    key = str(c.get("chunk") or "")
    usable_by_chunk[key] = {p for p in (c.get("usable_predicates") or {})} if isinstance(
        c.get("usable_predicates"), dict) else set(c.get("usable_predicates") or [])
    blocked_by_chunk[key] = set(c.get("blocked_predicates") or [])


LAYER_TO_RECORD_TYPE = {"SAMPLE": "CatalystSample", "COMPONENT": "CatalystComponent",
                        "PROCESS": "PreparationProcess", "MEASUREMENT_EVENT": "Measurement",
                        "PERFORMANCE_TEST": "PerformanceTest"}


def sample_by_token(doc: str, ref: str):
    """把 LLM 写的样品身份引用（如 FU003-SAMPLE-NiPdCeO2）对到登记表样品实体。

    只做「去标点后的唯一匹配」：匹配不上或有多个就返回 None，绝不凭猜测认定身份。
    """
    token = norm(re.sub(r"^.*SAMPLE[-_]", "", str(ref or "")))
    if not token:
        return None, None
    hits = [e for e in entities
            if e["document_id"] == doc and e.get("entity_layer") == "SAMPLE"
            and (norm(e.get("surface_form")) == token or norm(e.get("normalized_surface_form")) == token)]
    if len(hits) == 1:
        return hits[0], f"SAMPLE_TOKEN_UNIQUE_MATCH:{hits[0].get('surface_form')}"
    return None, (f"SAMPLE_TOKEN_AMBIGUOUS({len(hits)})" if hits else "SAMPLE_TOKEN_NOT_IN_REGISTER")


def anchors_of(row: dict) -> list[dict]:
    return [a for a in (row.get("source_anchors") or row.get("anchors") or []) if isinstance(a, dict)]


def statement(subject_surface, predicate, object_surface, qualifiers) -> str:
    qual = ""
    if isinstance(qualifiers, dict) and qualifiers:
        qual = " [" + "; ".join(f"{k}={v}" for k, v in list(qualifiers.items())[:4]) + "]"
    return f"{subject_surface} — {predicate} → {object_surface}{qual}"


# ---------------------------------------------------------------- 关系行来源
PAYLOAD_SHAPE: list[dict] = []


def payload_rows(path: pathlib.Path, source: str) -> list[tuple]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    pl = raw.get("payload") if isinstance(raw.get("payload"), dict) else None
    body = pl if (pl and pl.get("relations")) else raw
    if not isinstance(body.get("records"), list):
        # 恢复件把 records/relations 写成计数；relations=0 的块按上面的判据会选中汇总层，
        # 那里的 records 是 int。改取真正带 list 的那一层，并把换层事实登记在 manifest 观察面。
        alt = next((c for c in (pl, raw) if isinstance(c, dict) and isinstance(c.get("records"), list)), None)
        PAYLOAD_SHAPE.append({"path": str(path), "source": source,
                              "records_type_at_chosen_layer": type(body.get("records")).__name__,
                              "relations_type_at_chosen_layer": type(body.get("relations")).__name__,
                              "resolution": ("switched_to_list_layer" if alt is not None else "NO_LIST_LAYER")})
        if alt is None:
            return []
        body = alt
    doc = raw.get("document_id") or body.get("document_id")
    prof = raw.get("profile_id") or body.get("profile_id")
    chunk = str(raw.get("chunk_id") or path.parent.name.replace("chunk_", "") or "")
    key = (doc, prof, chunk)
    for rec in body.get("records") or []:
        if not isinstance(rec, dict) or not rec.get("record_id"):
            continue
        row = {"record_id": rec["record_id"], "record_type": rec.get("record_type"),
               "surface_form": rec.get("surface_form"), "canonical_label": rec.get("canonical_label"),
               "row_uid": f"{doc}|{prof}|{chunk}|{rec['record_id']}", "adopted_in_exit": False}
        payload_records.setdefault(key, {})[rec["record_id"]] = row
        payload_by_doc_id.setdefault((doc, rec["record_id"]), []).append(row)
    _rel = body.get("relations")
    rels = [r for r in _rel if isinstance(r, dict)] if isinstance(_rel, list) else []
    if rels:
        chunk_payload_relation_ids[key].append((source, path, {r.get("relation_id") for r in rels}))
    return [(key, r, source, path) for r in rels]


payload_records: dict[tuple, dict] = {}
payload_by_doc_id: dict[tuple, list[dict]] = collections.defaultdict(list)
# 每块的关系 id 来自哪个 payload 文件：用来把「未进严格出口」拆成可核对的成因。
chunk_payload_relation_ids: dict[tuple, list[tuple]] = collections.defaultdict(list)
sources: list[tuple] = []
for path in sorted(FIRST_RUN.rglob("*.json")):
    if path.name == "run_manifest.json":
        continue
    sources += payload_rows(path, "first_pass")
for run in REPAIR_RUNS:
    if not run.exists():
        continue
    for path in sorted(run.rglob("*.json")):
        if path.name == "run_manifest.json":
            continue
        sources += payload_rows(path, "recovery")

# 严格出口里被当作语义重复折叠掉的行：这类关系并没有丢，只是并进了另一行，不能算「恢复」。
collapsed_into = {dup: row["row_uid"] for row in exit_relations for dup in (row.get("duplicate_of") or [])}
exit_ids_by_chunk: dict[tuple, set] = collections.defaultdict(set)
for _r in exit_relations:
    exit_ids_by_chunk[(_r["document_id"], _r["profile_id"], str(_r["chunk_id"]))].add(_r["relation_id"])
# 每块「出口关系实际来自哪个 payload 文件」：交集非空才算这一轮被采用。
adopted_files_by_chunk = {key: {p for src, p, ids in files if ids & exit_ids_by_chunk.get(key, set())}
                          for key, files in chunk_payload_relation_ids.items()}

ir_load_failures = []
ir_texts: dict[str, dict] = {}
docs_seen = {key[0] for key in chunk_payload_relation_ids}
_prep = json.loads(_prep_path.read_text(encoding="utf-8")) if _prep_path.exists() else {}
ir_paths: dict[str, pathlib.Path] = {}
for _row in _prep.get("documents", []):
    if _row["document_id"] not in docs_seen:
        continue
    _path = PILOT / pathlib.PureWindowsPath(_row["document_ir"])
    if not _path.exists():
        ir_load_failures.append(f"{_row['document_id']}:{_path}")
        continue
    ir_texts[_row["document_id"]] = kcc.ir_element_texts(json.loads(_path.read_text(encoding="utf-8")))
    ir_paths[_row["document_id"]] = _path
if not ir_texts:
    for _d in sorted(docs_seen):
        for _cand in (OUT / "document_ir" / f"{_d}_document_ir.json",
                      PILOT / "output" / "document_ir" / f"{_d}_document_ir.json"):
            if _cand.exists():
                ir_texts[_d] = kcc.ir_element_texts(json.loads(_cand.read_text(encoding="utf-8")))
                ir_paths[_d] = _cand
                break
ir_load_failures += [d for d in sorted(docs_seen) if d not in ir_texts]


def loss_cause(key: tuple, uid: str, rel_id, path: pathlib.Path) -> tuple[str | None, str | None]:
    """一条判决合格却没进严格出口的关系，到底是怎么丢的——只按盘上事实分类，不做猜测。"""
    if uid in collapsed_into:
        return "ALREADY_IN_EXIT_AS_DUPLICATE", f"collapsed_into={collapsed_into[uid]}"
    adopted = adopted_files_by_chunk.get(key, set())
    mine = relp(path)
    if adopted and mine not in adopted:
        other = sorted(relp(x) for x in adopted)
        carried = sorted({i for src, p, ids in chunk_payload_relation_ids[key] if p in adopted for i in ids})
        return ("STRICT_EXIT_TOOK_OTHER_PAYLOAD",
                f"本块出口采用 {other}（携带关系 id {carried}）；本行所在 payload {mine} 的 id "
                f"{sorted(i for src, p, ids in chunk_payload_relation_ids[key] if p == mine for i in ids)} "
                f"整块未被携带（relation_id 复用后 {rel_id} 不在采用轮里）")
    if not exit_ids_by_chunk.get(key):
        return ("CHUNK_RELATIONS_NOT_EXPORTED", "本块严格出口关系数为 0，采用轮 payload 未写出任何关系行")
    return ("SAME_PAYLOAD_RELATION_NOT_EXPORTED",
            "同一 payload 内其它关系已出口，本行未出口：需逐条回查端点记录是否被拒或谓词被降级")


def evidence_quotes(doc: str, ids: list[str], subj_surface, obj_surface) -> dict:
    """把锚点 element_id 回到原始 IR 取原文，并要求端点字面出现在被锚定的原文里。

    只做「锚点存在」是不够的：锚点段落存在不等于这条关系的两个端点真在该段落里被写到。
    """
    texts = ir_texts.get(doc, {})
    quotes = [{"element_id": eid, "element_found_in_ir": bool(texts.get(eid)),
               "ir_excerpt": (texts.get(eid) or "")[:220]} for eid in ids]

    def hit(surface):
        key = norm(surface)
        if not key:
            return False, None, None
        for q in quotes:
            raw = (texts.get(q["element_id"]) or "").replace("\n", " ")
            if norm(raw).find(key) < 0:
                continue
            start = raw.lower().find(str(surface)[:20].lower())
            return True, q["element_id"], raw[max(start, 0):max(start, 0) + 200]
        return False, None, None

    s_hit, s_eid, s_snip = hit(subj_surface)
    o_hit, o_eid, o_snip = hit(obj_surface)
    # 归一化后长度 <4 的端点（如 "Pd"）可能只是更长词元的子串，逐字命中在这里是弱信号。
    weak = [side for side, surf in (("subject", subj_surface), ("object", obj_surface))
            if len(norm(surf)) < 4]
    return {"anchors": quotes, "subject_in_anchor_text": s_hit, "object_in_anchor_text": o_hit,
            "subject_anchor_element_id": s_eid, "object_anchor_element_id": o_eid,
            "subject_snippet": s_snip, "object_snippet": o_snip,
            "weak_verbatim_match_sides": weak,
            "both_endpoints_verbatim": bool(s_hit and o_hit)}


ledger: list[dict] = []
open_out: list[dict] = []
cand_out: list[dict] = []
seen_identity: set[tuple] = set()
tier_count = collections.Counter()

for key, rel, origin, path in sources:
    doc, prof, chunk = key
    chunk_file = f"{doc}/{prof}/chunk_{chunk}.json"
    uid = f"{doc}|{prof}|{chunk}|{rel.get('relation_id')}"
    pred = rel.get("predicate")
    subj, subj_basis, subj_alt = resolve(doc, key, rel.get("subject_ref"), None)
    obj, obj_basis, obj_alt = resolve(doc, key, rel.get("object_ref"), rel.get("unresolved_target_type"))
    if not subj and str(rel.get("subject_ref", "")).upper().count("SAMPLE"):
        subj, alt = sample_by_token(doc, rel.get("subject_ref"))
        subj_basis = alt or subj_basis
    if not obj and str(rel.get("object_ref", "")).upper().count("SAMPLE"):
        obj, alt = sample_by_token(doc, rel.get("object_ref"))
        obj_basis = alt or obj_basis
    subj_type = (subj or {}).get("record_type") or LAYER_TO_RECORD_TYPE.get((subj or {}).get("entity_layer"))
    obj_type = ((obj or {}).get("record_type") or LAYER_TO_RECORD_TYPE.get((obj or {}).get("entity_layer"))
                or rel.get("unresolved_target_type"))
    subj_surface = (subj or {}).get("surface_form") or rel.get("subject_ref")
    obj_surface = (obj or {}).get("surface_form") or rel.get("object_ref") or rel.get("unresolved_target_type")
    anchors = anchors_of(rel)
    legal_pred = pred in PRED_SPEC
    in_exit = uid in exit_row_uids
    ev_ids = [a.get("element_id") for a in anchors if a.get("element_id")]
    ev = evidence_quotes(doc, ev_ids, subj_surface, obj_surface)
    anchor_in_ir = any(q["element_found_in_ir"] for q in ev["anchors"])
    verbatim = ev["both_endpoints_verbatim"]

    if not (subj and obj):
        # 端点落不到盘上任何记录/实体：只能是候选或审计，不得伪装成已建立关系。
        if anchors and (obj_basis == "ENTITY_REGISTER" or subj_basis == "ENTITY_REGISTER"):
            tier, est = "RELATED", "CANDIDATE"
            reason = "端点仅在样品身份登记表在场，未形成可寻址记录"
        elif obj_alt or subj_alt:
            tier, est = "RELATED", "CANDIDATE"
            reason = "record_id 跨块复用导致端点不唯一，未强制择一"
        else:
            tier, est = None, "UNSUPPORTED"
            reason = f"端点无法解析（subject={subj_basis}, object={obj_basis}）"
    elif not legal_pred:
        tier = "OPEN"
        est = "EXPLICIT" if verbatim else ("CONTEXTUAL" if anchor_in_ir else "CANDIDATE")
        reason = f"谓词 {pred} 不在 v0.4 canonical_predicates 内"
    elif not (endpoint_ok(pred, "domain", subj_type) and endpoint_ok(pred, "range", obj_type)):
        tier = "OPEN"
        est = "EXPLICIT" if verbatim else ("CONTEXTUAL" if anchor_in_ir else "CANDIDATE")
        reason = (f"谓词 {pred} 在 Schema 合法，但端点类型 {subj_type}→{obj_type} 落在 "
                  f"domain={PRED_SPEC[pred].get('domain')}/range={PRED_SPEC[pred].get('range')} 之外")
    else:
        tier = "STANDARD"
        # 端点必须在被锚定的原文里字面出现才算 EXPLICIT；段落对不上就降级，不冒充逐字支持。
        est = "EXPLICIT" if verbatim else ("CONTEXTUAL" if anchor_in_ir else "CANDIDATE")
        reason = ("Schema 合法且端点类型匹配，端点字面出现在锚定原文中" if verbatim else
                  ("Schema 合法，端点在被锚定原文段落内非逐字出现 → 按上下文支持使用" if anchor_in_ir else
                   "Schema 合法，但锚点在原始 IR 中无文本，暂不按原文支持使用"))
        if any(b.startswith(("CROSS_CHUNK", "CROSS_PAYLOAD", "ENTITY_REGISTER", "SAMPLE_TOKEN"))
               for b in (subj_basis, obj_basis)):
            est = "CONTEXTUAL"
            reason = "Schema 合法，端点跨块/跨 Profile 解析后成立"
        if pred in blocked_by_chunk.get(chunk_file, set()) or pred not in usable_by_chunk.get(chunk_file, set()):
            reason += "；本块 profile 契约未开放该谓词 → 跨 Profile 标准化"

    cause, cause_evidence = (None, None) if in_exit else loss_cause(key, uid, rel.get("relation_id"), path)

    row = {
        "loss_cause": cause,
        "loss_cause_evidence": cause_evidence,
        "evidence": ev,
        "endpoints_verbatim_in_anchor": verbatim,
        "relation_tier": tier,
        "evidence_status": est,
        "predicate": pred,
        "original_predicate": rel.get("predicate"),
        "relation_type": (pred if tier == "STANDARD"
                          else (OPEN_SEMANTICS.get(pred, (f"OPEN_{pred}", "语义明确但当前 Schema 无法表达"))[0]
                                if tier == "OPEN" else f"RELATED_{pred or 'UNSPECIFIED'}")),
        "subject_id": (subj or {}).get("row_uid") or rel.get("subject_ref"),
        "object_id": (obj or {}).get("row_uid") or rel.get("object_ref") or rel.get("unresolved_target_type"),
        "subject_type": subj_type,
        "object_type": obj_type,
        "subject_surface": subj_surface,
        "object_surface": obj_surface,
        "relation_statement": statement(subj_surface, pred, obj_surface, rel.get("qualifiers")),
        "statement_kind": "MACHINE_COMPOSED_FROM_ENDPOINTS",
        "scientific_context": rel.get("qualifiers") or {},
        "evidence_ids": ev_ids,
        "candidate_group_id": None,
        "uncertainty_reason": None if est in ("EXPLICIT", "CONTEXTUAL") and tier == "STANDARD" else reason,
        "resolution_basis": {"subject": subj_basis, "object": obj_basis},
        "subject_adopted": bool(subj) and subj.get("row_uid") in adopted_by_uid,
        "object_adopted": bool(obj) and obj.get("row_uid") in adopted_by_uid,
        "in_current_strict_exit": in_exit,
        "provenance": {"document_id": doc, "profile_id": prof, "chunk_id": chunk,
                       "relation_id": rel.get("relation_id"), "payload_source": origin,
                       "payload_file": relp(path),
                       "schema_version": schema.get("schema_metadata", {}).get("version"),
                       "mapping_status": rel.get("mapping_status"),
                       "origin": rel.get("origin"),
                       "information_status": rel.get("information_status")},
    }
    tier_count[tier or "AUDIT_ONLY"] += 1
    ledger.append({"input": "payload_relation_row", **row, "classification_note": reason})
    if tier == "STANDARD":
        if not in_exit:
            open_out.append({**row, "admitted_as": "STANDARD_RECOVERED"})
    elif tier == "OPEN":
        open_out.append({**row, "admitted_as": "OPEN_EXTENSION"})
    elif tier == "RELATED":
        cand_out.append({**row, "admitted_as": "RELATED_CANDIDATE"})

# ---------------------------------------------------------------- 契约阻断的任务级陈述
BLOCK_RE = re.compile(r"Predicate ([A-Z_]+)")
for row in unresolved:
    r = row.get("row") or {}
    details = str(r.get("details") or "")
    if r.get("reason") != "RELATION_ENDPOINT_TYPE_NOT_ALLOWED" or not details:
        continue
    m = BLOCK_RE.search(details)
    pred = m.group(1) if m else None
    open_type = OPEN_SEMANTICS.get(pred or "", (f"OPEN_{pred or 'UNSPECIFIED'}",
                                                "模型声明有证据但契约不允许实例化"))[0]
    tier_count["BLOCKED_TASK_STATEMENT"] += 1
    ledger.append({
        "input": "blocked_task_statement",
        "relation_tier": None,
        "evidence_status": "CANDIDATE",
        "predicate": pred,
        "original_predicate": pred,
        "relation_type": open_type,
        "subject_id": None, "object_id": None, "subject_type": None, "object_type": None,
        "subject_surface": None, "object_surface": None,
        "relation_statement": None,
        "statement_kind": "MODEL_BLOCKED_STATEMENT",
        "scientific_context": None,
        "evidence_ids": [],
        "candidate_group_id": f"CG-BLOCKED-{row.get('document_id')}-{r.get('task_id')}",
        "uncertainty_reason": details[:400],
        "resolution_basis": {"subject": "NO_ENDPOINT", "object": "NO_ENDPOINT"},
        "in_current_strict_exit": False,
        "provenance": {"document_id": row.get("document_id"), "profile_id": row.get("profile_id"),
                       "chunk_id": row.get("chunk_id"), "task_id": r.get("task_id"),
                       "payload_source": "unresolved"},
        "classification_note": "模型自述「有证据但谓词被 profile 契约排除」；无逐字锚点，只登记为待定，不生成边",
    })
    cand_out.append({
        "relation_tier": "RELATED", "evidence_status": "CANDIDATE", "predicate": pred,
        "relation_type": open_type, "subject_id": None,
        "object_id": None, "subject_surface": None, "object_surface": None,
        "candidate_group_id": f"CG-BLOCKED-{row.get('document_id')}-{r.get('task_id')}",
        "uncertainty_reason": details[:400],
        "admitted_as": "BLOCKED_STATEMENT_TRACKED",
        "provenance": {"document_id": row.get("document_id"), "profile_id": row.get("profile_id"),
                       "chunk_id": row.get("chunk_id"), "task_id": r.get("task_id"),
                       "payload_source": "unresolved"},
    })

# ---------------------------------------------------------------- CAT3 候选样品边
# 事实宇宙是批次级审计件，可能装着别的文献的行：只取本次运行涉及文档，避免跨篇污染
facts_out_of_scope = [f for f in facts if f.get("document_id") not in docs_seen]
cat3_rows = [f for f in facts
             if f.get("binding_basis") == "CLAUSE_PAIRING_SUGGESTION"
             and f.get("document_id") in docs_seen]
for f in cat3_rows:
    fid = f["fact_id"]
    doc = f["document_id"]
    chk = checks.get(fid, {})
    cands = [c for c in (f.get("candidates") or []) if norm(c.get("label"))]
    cues = f.get("disambiguation_cues") or {}
    pair_labels = {p.get("governing_label") for p in (f.get("pairings") or []) if p.get("governing_label")}
    basis_beyond_cooccurrence = bool(pair_labels) or bool(cues)
    fact_uids = f.get("member_record_row_uids") or []
    ev_ids = [e.get("element_id") for e in (f.get("evidence") or []) if e.get("element_id")] or \
        list(f.get("cited_element_ids") or [])
    fact_surface = next((adopted_by_uid[u]["surface_form"] for u in fact_uids if u in adopted_by_uid), None)
    if not cands or not basis_beyond_cooccurrence:
        tier_count["CAT3_NO_BASIS"] += 1
        ledger.append({"input": "cat3_fact", "fact_id": fid, "relation_tier": None,
                       "evidence_status": "UNSUPPORTED",
                       "uncertainty_reason": "子句配对与消歧线索皆为空：仅样品名同现，不构成科学关联依据",
                       "candidate_group_id": None, "in_current_strict_exit": False,
                       "provenance": {"document_id": doc, "payload_source": "fact_linkage"},
                       "classification_note": "按 PI §2.2「不得仅凭术语同现建立科学关联」，不生成边"})
        continue
    group = f"CG-{fid}"
    unique_pairing = len(pair_labels) == 1 and not (set(cues) - pair_labels)
    for c in cands:
        ents = entity_by_label.get((doc, norm(c.get("label"))), [])
        ent_id = ents[0]["entity_id"] if len(ents) == 1 else None
        corroborated = bool(unique_pairing and c.get("label") in pair_labels)
        tier_count["CAT3_CANDIDATE_EDGE"] += 1
        cand_out.append({
            "relation_tier": "RELATED", "evidence_status": "CANDIDATE",
            "predicate": None, "relation_type": "POSSIBLY_ABOUT_SAMPLE",
            "subject_id": (fact_uids[0] if fact_uids else fid), "subject_surface": fact_surface,
            "object_id": ent_id, "object_surface": c.get("label"),
            "candidate_group_id": group,
            "uncertainty_reason": (f"同一原文单元点名 {len(cands)} 个样品；子句配对提示 "
                                   f"{'唯一支配主语' if unique_pairing else '多个可解释主语'}，未强制择一"),
            "evidence_ids": ev_ids,
            "corroborated_by_clause_pairing": corroborated,
            "checkA2_value_cooccurrence": chk.get("checkA2_value_cooccurrence"),
            "checkB_reference_set": chk.get("checkB_reference_set"),
            "strict_use": "EXCLUDED_FROM_STRICT_FACTS",
            "admitted_as": "CAT3_MULTI_CANDIDATE",
            "provenance": {"document_id": doc, "fact_id": fid, "candidate_scope": c.get("in"),
                           "payload_source": "fact_linkage"},
        })

# ---------------------------------------------------------------- 计数与自检
recovered_standard = [r for r in open_out if r.get("admitted_as") == "STANDARD_RECOVERED"]
open_rows = [r for r in open_out if r.get("admitted_as") == "OPEN_EXTENSION"]

problems = []
# 阳性对照：只用盘上产出判定——凡「无子句配对且无消歧线索」的 CAT3 事实都不得生成候选边
_no_basis_ids = sorted({f["fact_id"] for f in cat3_rows
                        if not ([p for p in (f.get("pairings") or []) if p.get("governing_label")]
                                or (f.get("disambiguation_cues") or {}))})
_edge_leak = sorted({(c.get("provenance") or {}).get("fact_id") for c in cand_out} & set(_no_basis_ids))
if not cat3_rows:
    ctrl_pos = "NOT_EXERCISABLE（本批没有 CAT3 子句配对事实）"
elif _edge_leak:
    ctrl_pos = f"FAIL（{len(_edge_leak)} 条无依据事实生成了候选边：{_edge_leak[:5]}）"
    problems.append(f"阳性对照失败：无配对依据的同现被生成了候选边 {_edge_leak[:5]}")
else:
    ctrl_pos = f"PASS（{len(_no_basis_ids)} 条无依据 CAT3 事实全部落 UNSUPPORTED，候选边里 0 条引用）"
# 阴性对照：一条 Schema 合法关系不得被打成 OPEN（用出口里已有的行验证规则本身）。
if not exit_relations:
    ctrl_neg = "NOT_EXERCISABLE（本批严格出口无关系行可作对照）"
    _probe = {}
else:
    _probe = exit_relations[0]
    if not (PRED_SPEC.get(_probe["predicate"])
            and endpoint_ok(_probe["predicate"], "domain", _probe["subject_type"])
            and endpoint_ok(_probe["predicate"], "range", _probe["object_type"])):
        ctrl_neg = f"FAIL（出口里的 {_probe['predicate']} 未被本规则判为合法）"
        problems.append(f"阴性对照失败：出口里的 {_probe['predicate']} 未被本规则判为合法，"
                        "分层规则与生产判决不一致")
    else:
        ctrl_neg = f"PASS（{_probe['predicate']} 按规则判为合法谓词）"
# 候选边不得混进严格关系
if any(c.get("candidate_group_id") and c.get("relation_tier") == "STANDARD" for c in cand_out):
    problems.append("候选边被标成 STANDARD，违反严格使用口径")
# OPEN 行必须有不确定性说明
if any(not r.get("uncertainty_reason") for r in open_rows):
    problems.append("OPEN 关系缺少 uncertainty_reason")

if ir_load_failures:
    problems.append(f"原始 IR 未能全部装载（证据核对不可进行）：{ir_load_failures}")

now = dt.datetime.now(dt.timezone.utc).isoformat()
DEST.mkdir(parents=True, exist_ok=True)

# 「丢失原因」拆分：整块替换才是真丢，重复折叠不是丢，必须分开报，否则恢复数会被虚报。
cause_split = collections.Counter(r.get("loss_cause") for r in open_out if r.get("loss_cause"))
net_new = [r for r in open_out if r.get("loss_cause") not in (None, "ALREADY_IN_EXIT_AS_DUPLICATE")]
unverified_explicit = [r for r in open_out if r.get("evidence_status") == "EXPLICIT"
                       and not r.get("endpoints_verbatim_in_anchor")]
if unverified_explicit:
    problems.append("以下行自称 EXPLICIT 但端点未逐字出现在锚定原文中："
                    f"{[r['provenance']['relation_id'] for r in unverified_explicit]}")


def write_jsonl(name: str, rows: list[dict]):
    (DEST / name).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return sha(DEST / name)


manifest = {
    "unit": "P5-S02.7 FAST-T01 开放科学关系分层与候选关联（离线重放）",
    "created_at": now,
    "llm_calls_made": 0,
    "wall_seconds": round(time.perf_counter() - STARTED, 2),
    "rules": {
        "relation_tier": "STANDARD=谓词在 v0.4 canonical_predicates 且端点类型落在 domain/range（含跨 Profile 标准化）；"
                         "OPEN=语义明确但 Schema 谓词/端点类型无法表达，写独立扩展出口；"
                         "RELATED=原文支持存在联系但关系类型未定；None=仅审计。",
        "evidence_status": "EXPLICIT=锚点 element_id 在原始 IR 中有文本，且主宾两端字面出现在被锚定的原文里；"
                           "CONTEXTUAL=跨块/跨 Profile/登记表解析，或端点在锚定段落内非逐字出现；"
                           "CANDIDATE=有依据但端点或类型仍不确定；UNSUPPORTED=只有术语同现或端点无法解析。",
        "strict_use": "候选边与 OPEN 关系不进入 final_knowledge/relations.jsonl，也不计入 s027-v1 严格正确事实；"
                      "STANDARD_RECOVERED 是 Schema 合法却未进出口的行，须在 T03 融合时显式复核后才可升级为严格关系。",
        "no_co_occurrence_rule": "CAT3 事实仅在存在子句配对（pairings/disambiguation_cues）时才生成候选边；"
                                 "否则记 UNSUPPORTED 且不生成边。",
        "loss_cause": "STRICT_EXIT_TOOK_OTHER_PAYLOAD=该块严格出口采用了另一轮的 payload，本行整块未被携带；"
                      "ALREADY_IN_EXIT_AS_DUPLICATE=出口按语义身份把本行折叠进了另一行（不是丢失）；"
                      "CHUNK_RELATIONS_NOT_EXPORTED=采用轮该块关系数为 0；"
                      "SAME_PAYLOAD_RELATION_NOT_EXPORTED=同 payload 其它关系已出口而本行被丢。",
    },
    "inputs": {
        "first_pass_run": FIRST_RUN.name,
        "recovery_runs": [r.name for r in REPAIR_RUNS],
        "schema": SCHEMA_PATH.name,
        "document_ir": {d: str(ir_paths.get(d) or (PILOT / "output" / "document_ir" / f"{d}_document_ir.json"))
                        for d in sorted(ir_texts)},
        "fact_universe": {"dir": FACT_DIR.name, "facts": len(facts),
                          "cat3_clause_pairing_rows": len(cat3_rows),
                          "out_of_scope_rows": len(facts_out_of_scope),
                          "rows_on_disk": _facts_declared,
                          "declared_owner_batch": pathlib.Path(_uni_root).name if _uni_root else "UNKNOWN",
                          "accepted": not facts_foreign_batch},
        "optional_inputs_absent": OPTIONAL_ABSENT,
        "sha256": {"relations.jsonl": sha(OUT / "final_knowledge" / "relations.jsonl"),
                   "records.jsonl": sha(OUT / "final_knowledge" / "records.jsonl"),
                   "unresolved.jsonl": sha(OUT / "final_knowledge" / "unresolved.jsonl"),
                   **({"contract_replay": sha(_cr_path)} if _cr_path.exists() else {}),
                   **({"fact_linkage_classification": sha(FACT_DIR / "fact_linkage_classification.jsonl")}
                      if (FACT_DIR / "fact_linkage_classification.jsonl").exists() else {}),
                   **{f"ir:{d}": sha(p) for d, p in sorted(ir_paths.items())}},
    },
    "payload_relation_rows_seen": len(sources),
    "before": {"strict_relations_in_exit": len(exit_relations),
               "predicates": dict(collections.Counter(r["predicate"] for r in exit_relations)),
               "open_relations": 0, "candidate_edges": 0,
               "unresolved_rows": len(unresolved), "rejected_rows": len(rejected),
               "rejected_rows_are_record_rows_only": all("REC" in r["row_uid"] for r in rejected),
               "relation_level_loss_audit_in_exit": 0},
    "after": {"strict_relations_in_exit_unchanged": len(exit_relations),
              "standard_recovered_not_yet_in_exit": len(recovered_standard),
              "open_relations": len(open_rows),
              "net_new_absent_from_exit": len(net_new),
              "loss_cause_split": dict(cause_split),
              "candidate_edges": sum(1 for c in cand_out if c.get("relation_tier") == "RELATED"),
              "candidate_groups": len({c.get("candidate_group_id") for c in cand_out}),
              "audit_only_rows": sum(1 for l in ledger if l.get("relation_tier") is None),
              "tiers": dict(collections.Counter(l.get("relation_tier") or "AUDIT_ONLY" for l in ledger)),
              "evidence_status": dict(collections.Counter(l.get("evidence_status") for l in ledger
                                                          if l.get("evidence_status"))),
              "open_by_relation_type": dict(collections.Counter(r["relation_type"] for r in open_rows)),
              "recovered_by_predicate": dict(collections.Counter(r["predicate"] for r in recovered_standard)),
              "open_rows_with_endpoints_verbatim_in_anchor": sum(1 for r in open_out
                                                                if r.get("endpoints_verbatim_in_anchor")),
              "open_rows_total": len(open_out),
              "open_rows_with_weak_short_token_match": sum(1 for r in open_out
                                                           if (r.get("evidence") or {}).get(
                                                               "weak_verbatim_match_sides")),
              "open_rows_by_evidence_status": dict(collections.Counter(r["evidence_status"] for r in open_out))},
    "self_checks": {"problems": problems,
                    "positive_control_no_cooccurrence": ctrl_pos,
                    "negative_control_existing_exit_relation": ctrl_neg,
                    "optional_inputs_absent": OPTIONAL_ABSENT,
                    "ir_load_failures": ir_load_failures,
                    "payload_shape_anomalies": PAYLOAD_SHAPE,
                    "explicit_without_verbatim_endpoint_quote": [r["provenance"]["relation_id"]
                                                                 for r in unverified_explicit]},
    "outputs": {"open_relations.jsonl": None, "candidate_links.jsonl": None,
                "relation_admission_ledger.jsonl": None},
    "notes": "final_knowledge/ 全程只读；本轮只新增分层视图，出口/HTML 换版留到 T04 统一做一次。"
             "关系级丢失在出口里没有任何审计（rejected_union_rows 只记 record 行），所以原因拆分只能由 payload 文件与出口 id 的交集反推。",
}

sh_open = write_jsonl("open_relations.jsonl", open_out)
sh_cand = write_jsonl("candidate_links.jsonl", cand_out)
sh_ledg = write_jsonl("relation_admission_ledger.jsonl", ledger)
manifest["outputs"] = {"open_relations.jsonl": {"path": str(DEST / "open_relations.jsonl"), "rows": len(open_out),
                                                "sha256": sh_open},
                       "candidate_links.jsonl": {"path": str(DEST / "candidate_links.jsonl"), "rows": len(cand_out),
                                                  "sha256": sh_cand},
                       "relation_admission_ledger.jsonl": {"path": str(DEST / "relation_admission_ledger.jsonl"),
                                                            "rows": len(ledger), "sha256": sh_ledg}}
(DEST / "open_knowledge_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                                   encoding="utf-8")
if problems:
    print(json.dumps({"gate": "FAIL", "problems": problems}, ensure_ascii=False, indent=1))
    raise SystemExit(1)
print(json.dumps({"gate": "PASS", "before": manifest["before"], "after": manifest["after"],
                  "payload_relation_rows_seen": len(sources)}, ensure_ascii=False, indent=1))
