"""Probe: can stored (normalized) evidence quotes be mapped back to verbatim IR text?

Read-only. Measures, per document, how many evidence quotes in the U12d tables are
(a) already verbatim, (b) recoverable by locating the normalized form inside the IR element
pointed to by the row's 证据element_id, (c) not recoverable.
"""
from __future__ import annotations

import csv
import json
import os
import pathlib
import re

PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or pathlib.Path(__file__).resolve().parents[1])
TABLES = pathlib.Path(os.environ.get("P5_FINAL_KNOWLEDGE_DIR")
                      or PILOT / "output_s026" / "final_knowledge") / "tables"
IR_DIR = pathlib.Path(os.environ.get("P5_IR_DIR") or PILOT / "output/document_ir")
QUOTE_COLS = ("原文证据", "原文表述", "数值原文", "陈述原文")

SUP = {"\u2212": "-", "\u207a": "+", "\u207b": "-", "\u00b2": "2", "\u00b3": "3", "\u2070": "0",
       "\u00b9": "1", "\u2074": "4", "\u2075": "5", "\u2076": "6", "\u2077": "7", "\u2078": "8",
       "\u2079": "9", "\u2081": "1", "\u2082": "2", "\u2083": "3", "\u2080": "0", "\u2084": "4",
       "\u2085": "5", "\u2086": "6", "\u2087": "7", "\u2088": "8", "\u2089": "9"}


def norm(text: str) -> str:
    return re.sub(r"\s+", "", "".join(SUP.get(c, c) for c in text)).casefold()


def table_documents() -> list[str]:
    """文献范围＝出口表格里真实出现过的「文献编号」，不写死编号清单。"""
    docs: dict[str, None] = {}
    for f in sorted(TABLES.glob("[B-I]_*.csv")):
        with open(f, encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("文献编号"):
                    docs.setdefault(str(row["文献编号"]), None)
    return sorted(docs)


def load_ir(doc: str) -> dict[str, str]:
    path = IR_DIR / f"{doc}_document_ir.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {e["element_id"]: (e.get("text") or "") for e in data["elements"]}


DOCS = table_documents()
if not DOCS:
    raise SystemExit(f"FAIL_NO_ROWS: 出口表格目录 {TABLES} 下没有带「文献编号」列的 [B-I]_*.csv，"
                     f"先跑 tables 阶段。")
IR = {d: load_ir(d) for d in DOCS}
IR_MISSING = [d for d in DOCS if not IR[d]]
ELEM_RE = re.compile(r"[A-Za-z0-9\-]+_p\d+_e\d+[a-z]?|[\w.\-]+_(?:para|tab|fig)_\d+")

stats = {d: {"verbatim": 0, "recovered": 0, "not_found_elem": 0, "not_recoverable": 0, "empty": 0,
             "reason_no_eid": 0, "reason_eid_not_in_ir": 0, "reason_substring_miss": 0}
         for d in DOCS}
examples: dict[str, list] = {d: [] for d in DOCS}

for f in sorted(TABLES.glob("[B-I]_*.csv")):
    with open(f, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            doc = row.get("文献编号")
            if doc not in stats:
                continue
            eids = ELEM_RE.findall(row.get("证据element_id") or "")
            for col in QUOTE_COLS:
                cell = (row.get(col) or "").strip()
                if not cell:
                    stats[doc]["empty"] += 1
                    continue
                for q in [x.strip() for x in cell.split("‖") if x.strip()]:
                    if any(ch.isspace() for ch in q) and any(c.isupper() for c in q):
                        stats[doc]["verbatim"] += 1
                        continue
                    nq = norm(q)
                    hit = None
                    for eid in eids:
                        txt = IR[doc].get(eid)
                        if txt is None:
                            continue
                        if nq and nq in norm(txt):
                            hit = eid
                            break
                    if hit:
                        stats[doc]["recovered"] += 1
                    else:
                        stats[doc]["not_recoverable"] += 1
                        if not eids:
                            stats[doc]["reason_no_eid"] += 1
                        elif not any(IR[doc].get(e) for e in eids):
                            stats[doc]["reason_eid_not_in_ir"] += 1
                        else:
                            stats[doc]["reason_substring_miss"] += 1
                        if len(examples[doc]) < 3:
                            examples[doc].append({"file": f.name, "col": col,
                                                  "eids": eids[:3], "q": q[:70]})

rate = {d: {"quotes_nonempty": s["verbatim"] + s["recovered"] + s["not_recoverable"],
            "readable_or_recoverable": s["verbatim"] + s["recovered"],
            "pct": round(100 * (s["verbatim"] + s["recovered"])
                         / max(1, s["verbatim"] + s["recovered"] + s["not_recoverable"]), 1)}
        for d, s in stats.items()}
print(json.dumps({"stats": stats, "rate": rate, "examples": examples,
                  "inputs": {"tables": str(TABLES), "ir_dir": str(IR_DIR), "documents": DOCS,
                             "ir_missing": IR_MISSING}}, ensure_ascii=False, indent=1))
