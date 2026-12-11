"""U12c step 2: install the staged出口 into output_s026/final_knowledge and prove nothing historical moved.

The出口 is a new subdirectory inside the historical S02.6 tree, so installation must be strictly additive: every
file that existed before must still exist with the same SHA256, and every new path must live under
output_s026/final_knowledge/. The counts in the manifest are re-read from the installed JSONL rather than trusted
from memory, so a truncated copy cannot report a healthy total.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
from datetime import datetime, timezone

PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or pathlib.Path(__file__).resolve().parents[1])
REPO = PILOT.parents[1]
STAGE = pathlib.Path(os.environ.get("P5_U12C_STAGE") or PILOT / "_work" / "u12c_stage")
TARGET = pathlib.Path(os.environ.get("P5_FINAL_KNOWLEDGE_DIR")
                      or PILOT / "output_s026" / "final_knowledge")
PROTECTED = {"output": PILOT / "output", "output_s025": PILOT / "output_s025",
             "output_s026": PILOT / "output_s026", "output_s026_u10b": PILOT / "output_s026_u10b",
             "output_s026_u11e": PILOT / "output_s026_u11e"}


def allowed_prefix() -> str:
    """装机只能给自己那个目录新增文件；前缀按 TARGET 实际位置推导，TARGET 在受保护树外（临时干跑）时为空。"""
    for name, root in PROTECTED.items():
        try:
            rel = TARGET.relative_to(root)
        except ValueError:
            continue
        return f"{name}/{rel.as_posix().rstrip('/')}/"
    return ""


ALLOWED_PREFIX = allowed_prefix()


def sha(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot() -> dict:
    out = {}
    for name, root in PROTECTED.items():
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if path.is_file():
                out[f"{name}/{path.relative_to(root).as_posix()}"] = sha(path)
    return out


def read_jsonl(path: pathlib.Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


before = snapshot()
if not STAGE.exists():
    raise SystemExit(f"staging directory is missing: {STAGE}")
manifest = json.loads((STAGE / "manifest.json").read_text(encoding="utf-8"))

# Refuse to write over anything in the target that this unit did not itself produce.
if TARGET.exists():
    foreign = [p.relative_to(TARGET).as_posix() for p in TARGET.rglob("*")
               if p.is_file() and p.name != "install_report.json"
               and not (STAGE / p.relative_to(TARGET)).exists()]
    if foreign:
        raise SystemExit(f"final_knowledge holds files this unit did not stage: {foreign[:5]}")
else:
    TARGET.mkdir(parents=True)

for path in sorted(STAGE.iterdir()):
    shutil.copy2(path, TARGET / path.name)

after = snapshot()
lost = {k: v for k, v in before.items() if after.get(k) != v}
changed = {k: (v, after[k]) for k, v in before.items() if k in after and after[k] != v}
added = sorted(set(after) - set(before))
foreign_added = [p for p in added if not p.startswith(ALLOWED_PREFIX)]

# Recompute the headline totals from the installed bytes, not from the in-memory build.
recount = {name: len(read_jsonl(TARGET / f"{name}.jsonl"))
           for name in ("records", "relations", "evidence", "unresolved", "rejected_union_rows")}
claims = manifest["totals"]
recount_ok = (recount["records"] == claims["records"] and recount["relations"] == claims["relations"]
              and recount["evidence"] == claims["evidence_rows"] and recount["unresolved"] == claims["unresolved_rows"]
              and recount["rejected_union_rows"] == claims["rejected_rows"])
# 逐文献复算的文献集合来自两侧对账：分阶段清单声明的 per_document ∩ 装机后 records.jsonl 实际出现的编号。
# 出口清单把逐文献声明写在 totals 下（pilot_final_export 的唯一产出处），顶层键只作历史回退。
claim_docs = sorted((claims.get("per_document") or manifest.get("per_document") or {}))
exit_docs = sorted({str(r["document_id"]) for r in read_jsonl(TARGET / "records.jsonl")})
if not claim_docs or not exit_docs:
    raise SystemExit(f"FAIL_NO_DOCUMENTS: 清单 per_document {claim_docs}；装机 records.jsonl 文献 {exit_docs}。")
if missing := [d for d in claim_docs if d not in exit_docs]:
    raise SystemExit(f"清单声明了这些文献但装机 records.jsonl 里没有行：{missing}")
if extra := [d for d in exit_docs if d not in claim_docs]:
    raise SystemExit(f"装机 records.jsonl 出现了清单未声明的文献：{extra}")
per_doc_recount = {doc: {"records": sum(1 for r in read_jsonl(TARGET / "records.jsonl") if r["document_id"] == doc),
                         "relations": sum(1 for r in read_jsonl(TARGET / "relations.jsonl") if r["document_id"] == doc)}
                   for doc in claim_docs}
per_doc_ok = all(per_doc_recount[d]["records"] == claims["per_document"][d]["records"]
                 and per_doc_recount[d]["relations"] == claims["per_document"][d]["relations"] for d in per_doc_recount)
# Strict出口 hygiene: no NEEDS_REVIEW row may sit in the fact tables.
non_strict_rows = [r for r in read_jsonl(TARGET / "records.jsonl") + read_jsonl(TARGET / "relations.jsonl")
                   if r.get("strict_gate") != "PASS"]

install_report = {
    "unit": "P5-S02.6-U12c install",
    "created_at": datetime.now(timezone.utc).isoformat(),
    "target": str(TARGET),
    "stage": str(STAGE),
    "protected_tree_before_files": len(before),
    "protected_tree_after_files": len(after),
    "pre_existing_files_changed": len(changed),
    "pre_existing_files_lost": len(lost),
    "changed_paths": list(changed)[:10],
    "lost_paths": list(lost)[:10],
    "new_paths": added,
    "new_paths_outside_final_knowledge": foreign_added,
    "additive_install": not changed and not lost and not foreign_added,
    "recount_from_installed_bytes": recount,
    "manifest_claims": {k: claims[k] for k in ("records", "relations", "evidence_rows", "unresolved_rows",
                                               "rejected_rows")},
    "recount_matches_manifest": recount_ok,
    "per_document_recount": per_doc_recount,
    "per_document_matches_manifest": per_doc_ok,
    "non_strict_rows_in_fact_tables": len(non_strict_rows),
    "installed_sha256": {p.name: sha(p) for p in sorted(TARGET.iterdir()) if p.is_file() and p.name != "install_report.json"},
    "coverage_final_state_totals": manifest["coverage"]["final_rollup_state_totals"],
    "baseline_u10b_state_totals": manifest["coverage"]["baseline_u10b_state_totals"],
}
(TARGET / "install_report.json").write_text(json.dumps(install_report, ensure_ascii=False, indent=1, default=str),
                                            encoding="utf-8")
print(json.dumps({k: install_report[k] for k in
                  ("additive_install", "pre_existing_files_changed", "pre_existing_files_lost",
                   "new_paths_outside_final_knowledge", "recount_matches_manifest",
                   "per_document_matches_manifest", "non_strict_rows_in_fact_tables",
                   "recount_from_installed_bytes")}, ensure_ascii=False, indent=1))
if not (install_report["additive_install"] and recount_ok and per_doc_ok and not non_strict_rows):
    raise SystemExit("install verification FAILED — see install_report.json")
print("== installed at", TARGET)
