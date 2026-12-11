"""Isolated no-LLM preprocessing and registry-backed routing for the expert pilot."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from expert_knowledge_index import (  # noqa: E402
    build_expert_relation_index,
    build_profile_relation_catalog,
    hop_policy,
    knowledge_for_hit,
)
from extraction_task_planner import (  # noqa: E402
    build_knowledge_driven_rules,
    build_predicate_contract,
    build_record_type_index,
    plan_extraction_tasks,
    reconcile_relation_cues,
)


HERE = Path(__file__).resolve()
PILOT_ROOT = HERE.parents[1]
REPO_ROOT = HERE.parents[3]
CONFIG_PATH = PILOT_ROOT / "pilot_config.yaml"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_config() -> dict:
    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))["pilot"]
    # pilot_config.yaml 是只读资产；单篇工作流用进程级环境变量把工作区指向独立目录。
    if os.environ.get("P5_OUTPUT_DIR"):
        cfg["output_dir"] = os.environ["P5_OUTPUT_DIR"]
    if os.environ.get("P5_MANIFEST"):
        cfg["manifest"] = os.environ["P5_MANIFEST"]
    return cfg


def resolve_path(relative: str) -> Path:
    return (PILOT_ROOT / relative).resolve()


def manifest_documents(manifest: dict) -> list[dict]:
    documents = []
    for paper in manifest.get("papers", []):
        main_path = paper.get("main_file")
        for file_row in paper.get("files", []):
            path = file_row["path"]
            if main_path:
                role = "main" if path == main_path else "supplementary_material"
            else:
                role = file_row.get("role", "main_pdf")
            is_main = role in {"main", "main_pdf"}
            suffix = "" if is_main else f"-SI{1 + sum(1 for x in documents if x['parent_document_id'] == paper['document_id'])}"
            documents.append({
                "document_id": f"{paper['document_id']}{suffix}",
                "parent_document_id": None if is_main else paper["document_id"],
                "paper_id": paper["document_id"],
                "role": role,
                "path": path,
                "expected_sha256": file_row.get("sha256"),
                "expected_bytes": file_row.get("bytes"),
            })
    return documents


def source_anchor(doc_id: str, element_id: str, element_type: str, page: int | None,
                  locator: str, bbox: list[float] | None = None, quote: str | None = None) -> dict:
    anchor = {
        "document_id": doc_id,
        "element_id": element_id,
        "element_type": element_type,
        "page": page,
        "locator": locator,
    }
    if bbox:
        anchor["bbox"] = [round(float(x), 2) for x in bbox]
    if quote:
        anchor["quote"] = quote[:500]
    return anchor


def extract_pdf(path: Path, doc_id: str, parent_id: str | None, source_hash: str) -> dict:
    import pymupdf

    pdf = pymupdf.open(path)
    elements: list[dict] = []
    table_count = 0
    image_count = 0
    for page_idx, page in enumerate(pdf):
        page_no = page_idx + 1
        page_elements: list[dict] = []
        try:
            blocks = page.get_text("dict").get("blocks", [])
        except Exception:
            blocks = []
        for block in blocks:
            bbox = block.get("bbox")
            if block.get("type") == 0:
                lines = block.get("lines", [])
                text = "\n".join("".join(span.get("text", "") for span in line.get("spans", [])) for line in lines).strip()
                if not text:
                    continue
                entry_idx = len(page_elements)
                element_id = f"{doc_id}_p{page_no}_e{entry_idx:04d}"
                page_elements.append({
                    "element_id": element_id,
                    "element_type": "PARAGRAPH",
                    "text": text,
                    "page": page_no,
                    "bbox": bbox,
                    "source_anchor": source_anchor(doc_id, element_id, "PARAGRAPH", page_no, f"page:{page_no}/block:{block.get('number', entry_idx)}", bbox, text),
                })
            elif block.get("type") == 1:
                entry_idx = len(page_elements)
                element_id = f"{doc_id}_p{page_no}_e{entry_idx:04d}"
                image_count += 1
                page_elements.append({
                    "element_id": element_id,
                    "element_type": "FIGURE",
                    "text": "",
                    "page": page_no,
                    "bbox": bbox,
                    "image_metadata": {key: block.get(key) for key in ("width", "height", "ext", "colorspace", "xres", "yres") if block.get(key) is not None},
                    "source_anchor": source_anchor(doc_id, element_id, "FIGURE", page_no, f"page:{page_no}/image:{entry_idx}", bbox),
                    "text_extraction_note": "Raster figure content is not OCRed by this pilot preprocessor.",
                })
        if hasattr(page, "find_tables"):
            try:
                for table_idx, table in enumerate(page.find_tables().tables):
                    rows = table.extract() or []
                    if not rows:
                        continue
                    entry_idx = len(page_elements)
                    element_id = f"{doc_id}_p{page_no}_t{table_idx:03d}"
                    table_count += 1
                    normalized_rows = [[cell or "" for cell in row] for row in rows]
                    page_elements.append({
                        "element_id": element_id,
                        "element_type": "TABLE",
                        "text": "\n".join(" | ".join(row) for row in normalized_rows),
                        "page": page_no,
                        "bbox": table.bbox,
                        "rows": normalized_rows,
                        "source_anchor": source_anchor(doc_id, element_id, "TABLE", page_no, f"page:{page_no}/table:{table_idx}", table.bbox),
                    })
            except Exception as exc:
                # Table extraction is optional; retain page text and surface the limitation.
                elements.append({
                    "element_id": f"{doc_id}_p{page_no}_table_parse_note",
                    "element_type": "OTHER",
                    "text": "",
                    "page": page_no,
                    "parse_note": f"PDF table detection unavailable on page {page_no}: {type(exc).__name__}",
                })
        elements.extend(page_elements)
    return {
        "document_id": doc_id,
        "parent_document_id": parent_id,
        "source_file": str(path.relative_to(PILOT_ROOT)),
        "source_sha256": source_hash,
        "source_format": "pdf",
        "parser": {"name": "PyMuPDF", "version": getattr(pymupdf, "__version__", "unknown")},
        "page_count": len(pdf),
        "elements": elements,
        "counts": {
            "elements": len(elements),
            "text_elements": sum(1 for element in elements if element["element_type"] == "PARAGRAPH"),
            "table_elements": table_count,
            "image_elements": image_count,
        },
        "limitations": ["Raster chart/figure text is not OCRed or interpreted in preprocessing."],
    }


def extract_docx(path: Path, doc_id: str, parent_id: str | None, source_hash: str) -> dict:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = Document(path)
    elements: list[dict] = []
    paragraph_idx = 0
    table_idx = 0
    for child in document.element.body.iterchildren():
        if child.tag.endswith("}p"):
            paragraph = Paragraph(child, document)
            text = paragraph.text.strip()
            if not text:
                continue
            element_id = f"{doc_id}_para_{paragraph_idx:05d}"
            paragraph_idx += 1
            elements.append({
                "element_id": element_id,
                "element_type": "PARAGRAPH",
                "text": text,
                "page": None,
                "style": paragraph.style.name if paragraph.style else None,
                "source_anchor": source_anchor(doc_id, element_id, "PARAGRAPH", None, f"paragraph:{paragraph_idx}" , quote=text),
            })
        elif child.tag.endswith("}tbl"):
            table = Table(child, document)
            rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
            element_id = f"{doc_id}_table_{table_idx:04d}"
            table_idx += 1
            elements.append({
                "element_id": element_id,
                "element_type": "TABLE",
                "text": "\n".join(" | ".join(row) for row in rows),
                "page": None,
                "rows": rows,
                "source_anchor": source_anchor(doc_id, element_id, "TABLE", None, f"table:{table_idx}"),
            })
            for row_idx, row in enumerate(rows):
                for col_idx, cell_text in enumerate(row):
                    if not cell_text:
                        continue
                    cell_id = f"{element_id}_r{row_idx:03d}_c{col_idx:03d}"
                    elements.append({
                        "element_id": cell_id,
                        "element_type": "TABLE_CELL",
                        "text": cell_text,
                        "page": None,
                        "parent_element_id": element_id,
                        "row_index": row_idx,
                        "column_index": col_idx,
                        "source_anchor": source_anchor(doc_id, cell_id, "TABLE_CELL", None, f"table:{table_idx}/row:{row_idx}/cell:{col_idx}", quote=cell_text),
                    })
    return {
        "document_id": doc_id,
        "parent_document_id": parent_id,
        "source_file": str(path.relative_to(PILOT_ROOT)),
        "source_sha256": source_hash,
        "source_format": "docx",
        "parser": {"name": "python-docx", "version": "installed"},
        "page_count": None,
        "elements": elements,
        "counts": {
            "elements": len(elements),
            "text_elements": sum(1 for element in elements if element["element_type"] == "PARAGRAPH"),
            "table_elements": table_idx,
            "table_cell_elements": sum(1 for element in elements if element["element_type"] == "TABLE_CELL"),
            "image_elements": len(document.inline_shapes),
        },
        "limitations": ["DOCX floating images are counted but not OCRed or given page-level anchors."],
    }


def preprocess_all(config: dict) -> list[dict]:
    manifest_path = resolve_path(config["manifest"])
    manifest = read_json(manifest_path)
    output_root = PILOT_ROOT / config["output_dir"] / "document_ir"
    results = []
    for item in manifest_documents(manifest):
        source_path = resolve_path(item["path"])
        status = "PASS"
        errors = []
        if not source_path.is_file():
            results.append({**item, "status": "FAILED", "error": "source_file_missing"})
            continue
        actual_sha = sha256(source_path)
        actual_size = source_path.stat().st_size
        if item.get("expected_sha256") and actual_sha != item["expected_sha256"]:
            status = "FAILED"
            errors.append("sha256_mismatch")
        if item.get("expected_bytes") is not None and actual_size != item["expected_bytes"]:
            status = "FAILED"
            errors.append("byte_size_mismatch")
        try:
            suffix = source_path.suffix.lower()
            if suffix == ".pdf":
                ir = extract_pdf(source_path, item["document_id"], item["parent_document_id"], actual_sha)
            elif suffix == ".docx":
                ir = extract_docx(source_path, item["document_id"], item["parent_document_id"], actual_sha)
            else:
                raise ValueError(f"Unsupported pilot source format: {suffix}")
            if not ir["elements"]:
                status = "FAILED"
                errors.append("no_document_elements_extracted")
            out_path = output_root / f"{item['document_id']}_document_ir.json"
            write_json(out_path, ir)
            results.append({
                **item,
                "status": status,
                "actual_sha256": actual_sha,
                "actual_bytes": actual_size,
                "document_ir": str(out_path.relative_to(PILOT_ROOT)),
                "counts": ir["counts"],
                "page_count": ir.get("page_count"),
                "errors": errors,
                "limitations": ir.get("limitations", []),
            })
        except Exception as exc:
            results.append({**item, "status": "FAILED", "actual_sha256": actual_sha, "errors": errors + [f"{type(exc).__name__}: {exc}"]})
    report = {
        "report_id": "pilot_preprocessing_report",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "manifest": str(manifest_path.relative_to(PILOT_ROOT)),
        "schema_baseline": manifest.get("schema_baseline"),
        "documents_total": len(results),
        "documents_passed": sum(1 for item in results if item["status"] == "PASS"),
        "documents_failed": sum(1 for item in results if item["status"] != "PASS"),
        "documents": results,
    }
    write_json(PILOT_ROOT / config["output_dir"] / "preprocessing_manifest.json", report)
    return results


def normalize(text: str) -> str:
    # Keep character offsets stable for source snippets and element anchors.
    return text.replace("−", "-").replace("–", "-").replace("‐", "-")


def compile_alias(alias: str) -> re.Pattern | None:
    alias = normalize(alias)
    if len(alias) < 2 or len(alias) > 100:
        return None
    escaped = re.escape(alias).replace(r"\ ", r"\s+")
    # The pattern is compiled with IGNORECASE, so [a-z0-9] also excludes an upper-case neighbour: an
    # uppercase-only registry alias such as "TEM" must not fire inside "system" or "EPR" inside
    # "represents", which is why ASCII letters count here and not only lower-case ones.
    if re.search(r"[A-Za-z0-9]", alias):
        escaped = rf"(?<![a-z0-9]){escaped}(?![a-z0-9])"
    try:
        return re.compile(escaped, re.IGNORECASE)
    except re.error:
        return None


# Pinned by the S01 contract work: the schema candidate moved to 0.4.1 while the runtime
# registry file is still published as 0.4.0, so the two pins are intentionally different.
SCHEMA_VERSION_PIN = "0.4.1-candidate"
RUNTIME_VERSION_PIN = "0.4.0-candidate"

PROFILE_BY_FAMILY = {
    "catalyst_type": "catalyst_composition_and_preparation",
    "catalyst_type_metric": "catalyst_composition_and_preparation",
    "component_category": "catalyst_composition_and_preparation",
    "element": "catalyst_composition_and_preparation",
    "active_component_metric": "catalyst_composition_and_preparation",
    "support": "catalyst_composition_and_preparation",
    "support_metric": "catalyst_composition_and_preparation",
    "promoter": "catalyst_composition_and_preparation",
    "promoter_metric": "catalyst_composition_and_preparation",
    "preparation_technique": "catalyst_composition_and_preparation",
    "preparation_metric": "catalyst_composition_and_preparation",
    "property_category": "characterization_measurement",
    "property": "characterization_measurement",
    "characterization_technique": "characterization_measurement",
    "characterization_technique_candidate": "characterization_measurement",
    "characterization_metric": "characterization_measurement",
    "reaction_performance": "reaction_performance_measurement_chain",
    "mechanism_lexicon": "mechanism_argument_and_evidence",
    "mechanism_taxonomy": "mechanism_argument_and_evidence",
}


# Runtime profiles declare `trigger_ids` as "registry_family:term_id". Nothing may
# hard-code a profile name here: an undeclared trigger must surface as a routing error.
def build_trigger_profile_index(runtime: dict) -> dict[str, str]:
    index: dict[str, str] = {}
    for row in runtime.get("extraction_profiles", []):
        profile_id = row.get("profile_id")
        if not profile_id:
            continue
        for trigger in row.get("trigger_ids") or []:
            key = str(trigger).strip()
            family, sep, term = key.partition(":")
            if not sep or not family or not term:
                continue
            if index.get(key, profile_id) != profile_id:
                raise ValueError(f"duplicate runtime trigger_id {key} maps to two profiles")
            index[key] = profile_id
    return index


def resolve_route_profile(family: str, term_id: str | None, trigger_index: dict[str, str],
                          family_index: dict[str, str] | None = None) -> tuple[str, str]:
    """Return (profile_id, selection_method). Expert trigger wins over family default."""
    family_index = family_index or PROFILE_BY_FAMILY
    if term_id:
        specialist = trigger_index.get(f"{family}:{term_id}")
        if specialist:
            return specialist, "RUNTIME_TRIGGER_ID"
    default = family_index.get(family)
    if not default:
        raise KeyError(f"no profile for registry_family {family!r}")
    return default, "FAMILY_DEFAULT"


# Surface forms the curated registry does not carry (it only lists "SS_NMR"/"固体核磁",
# never the "solid-state 29Si NMR" spelling used in papers). These are retrieval
# signals only: they keep mapping_status UNMAPPED_CANDIDATE and never assert an
# expert-approved term, so the specialist route is selected without editing knowledge.
CANDIDATE_TECHNIQUE_TRIGGERS = [
    {
        "trigger_id": "characterization_technique:SS_NMR",
        "candidate_term_id": "SS_NMR",
        "registry_family": "characterization_technique_candidate",
        "patterns": [
            r"\bSS[\s-]?NMR\b",
            r"固体核(?:磁|磁共振)",
            r"(?=[\s\S]{0,40}\bNMR\b)(?:\bsolid[\s-]?state\b|\bCP[\s/-]?MAS\b|\bMAS\b)[\s\S]{0,40}?\bNMR\b",
            r"\bNMR\b[\s\S]{0,40}?(?:\bsolid[\s-]?state\b|\bCP[\s/-]?MAS\b|\bMAS\b)",
        ],
        "match_method": "CANDIDATE_TECHNIQUE_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_TECHNIQUE",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "NMR",
        "registry_family": "characterization_technique_candidate",
        "patterns": [r"\bNMR\b", r"核磁共振"],
        "match_method": "CANDIDATE_TECHNIQUE_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_TECHNIQUE",
    },
]


# P5-S02.5 B1: the registry's 48 reaction_performance rows have empty aliases and Chinese-only
# labels, so an English paper never routes a performance mention. These are retrieval signals on
# the same terms as the technique candidates above: mapping_status stays UNMAPPED_CANDIDATE,
# vocabulary_ref stays None, and one candidate_term_id per atomic metric keeps TOF from being
# folded into "reaction rate". Each pattern was fired over the three pilot IRs before it was
# listed, which is why bare \brate\b is absent (it hit "MAS rate", "heating rate" and a
# "cit-rate" line break in a reference) and "recycle" excludes "recycle delay" (an NMR parameter).
CANDIDATE_PERFORMANCE_TRIGGERS = [
    {
        "trigger_id": None,
        "candidate_term_id": "space_time_yield",
        "registry_family": "reaction_performance",
        "patterns": [r"\bspace[\s-]?time[\s-]?yield\b", r"\bSTY\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "WHSV",
        "registry_family": "reaction_performance",
        "patterns": [r"\bWHSV\b", r"\bweight\s+hourly\s+space\s+velocity\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "GHSV",
        "registry_family": "reaction_performance",
        "patterns": [r"\bGHSV\b", r"\bgas\s+hourly\s+space\s+velocity\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "space_velocity",
        "registry_family": "reaction_performance",
        "patterns": [r"\bspace\s+velocity\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "TOF",
        "registry_family": "reaction_performance",
        "patterns": [r"\bTOF[s]?\b", r"\bturnover\s+frequency\b", r"\bturnover\s+frequencies\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "TON",
        "registry_family": "reaction_performance",
        "patterns": [r"\bTON[s]?\b", r"\bturnover\s+number[s]?\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "reaction_rate",
        "registry_family": "reaction_performance",
        "patterns": [r"\breaction\s+rate[s]?\b", r"\brate\s+of\s+reaction\b", r"\binitial\s+rate[s]?\b",
                     r"\bspecific\s+reaction\s+rate[s]?\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "activation_energy",
        "registry_family": "reaction_performance",
        "patterns": [r"\bactivation\s+energy\b", r"\benergy\s+barrier\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "conversion",
        "registry_family": "reaction_performance",
        "patterns": [r"\bconversion[s]?\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "selectivity",
        "registry_family": "reaction_performance",
        "patterns": [r"\bselectivit(?:y|ies)\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        # Noun-context guards: "yielding Ni/CeO2" is a preparation verb, not a reported yield.
        "candidate_term_id": "yield",
        "registry_family": "reaction_performance",
        "patterns": [r"\byield\b[\s\S]{0,15}?(?:\(%|\(|%|=|\bof\b|\bfrom\b|\bover\b|\bfor\b|\bin\b|,)",
                     r"(?:%|\bthe\b|\btotal\b|\bsolid\b|\bproduct\b|\bmaximum\b|\bhighest\b)[\s\S]{0,25}?\byield\b",
                     r"\b[A-Z][A-Za-z0-9]{1,8}\s+yield\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "activity",
        "registry_family": "reaction_performance",
        "patterns": [r"\bactivit(?:y|ies)\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "stability",
        "registry_family": "reaction_performance",
        "patterns": [r"\bstabilit(?:y|ies)\b", r"\bdurabilit(?:y|ies)\b", r"\bdurable\b",
                     r"\bdeactivat(?:e|es|ed|ing|ion)\b", r"\bon\s+stream\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        "candidate_term_id": "recycle",
        "registry_family": "reaction_performance",
        "patterns": [r"\brecycl(?:e|es|ed|ing)\b(?!\s+delay)", r"\brecyclab\w*", r"\breus(?:e|es|ed|ing)\b",
                     r"(?:\d+|each|every|between|consecutive|successive|repeated|stable|long[\s-]term)"
                     r"[\s\S]{0,20}?\bcycle[s]?\b",
                     r"\bcycle[s]?\b[\s\S]{0,15}?(?:test|tests|number)"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
    {
        "trigger_id": None,
        # Kept apart from stability: an induction period is a startup-kinetics claim, not a
        # durability claim, and merging them would collapse two metrics into one route.
        "candidate_term_id": "induction_period",
        "registry_family": "reaction_performance",
        "patterns": [r"\binduction\s+period\b"],
        "match_method": "CANDIDATE_METRIC_SURFACE_PATTERN",
        "route_status": "ROUTED_CANDIDATE_METRIC",
    },
]


# One shared claimed-span pass: "weight hourly space velocity (WHSV)" must produce the WHSV
# route only, and "space-time yield" must not also be counted as a yield mention.
CANDIDATE_TRIGGERS = CANDIDATE_TECHNIQUE_TRIGGERS + CANDIDATE_PERFORMANCE_TRIGGERS


def match_candidate_technique_hits(text: str, trigger_index: dict[str, str],
                                   template_index: dict[str, dict],
                                   specs: list[dict] | None = None) -> list[dict]:
    """Route registry-absent surface forms. Profiles come only from runtime
    trigger_ids; an undeclared trigger falls back to the family default. The caller
    assigns hit_id, source_anchor and source_text_context."""
    hits: list[dict] = []
    claimed: list[tuple[int, int]] = []
    for spec in CANDIDATE_TRIGGERS if specs is None else specs:
        declared = bool(spec["trigger_id"]) and spec["trigger_id"] in trigger_index
        if declared:
            family, _, term = spec["trigger_id"].partition(":")
            profile, selection = resolve_route_profile(family, term, trigger_index)
        else:
            profile, selection = resolve_route_profile(spec["registry_family"], None, trigger_index)
        for pattern in spec["patterns"]:
            for match in re.finditer(pattern, text, re.IGNORECASE):
                span = (match.start(), match.end())
                # Specialist triggers are listed first, so an overlapping generic
                # NMR mention must not duplicate a solid-state route.
                if any(left < span[1] and span[0] < right for left, right in claimed):
                    continue
                claimed.append(span)
                hits.append({
                    "surface_form": text[match.start():match.end()],
                    "matched_alias": spec["candidate_term_id"],
                    "match_method": spec["match_method"],
                    "mapping_status": "UNMAPPED_CANDIDATE",
                    "vocabulary_ref": None,
                    "registry_family": spec["registry_family"],
                    "profile_id": profile,
                    "profile_selection": selection,
                    "matched_trigger_id": spec["trigger_id"] if declared else None,
                    "expert_trigger_declared": declared,
                    "candidate_term_id": spec["candidate_term_id"],
                    "provisional": True,
                    "feature_template": template_index.get(spec["candidate_term_id"]),
                    "route_status": spec["route_status"],
                    "source_start": match.start(),
                    "source_end": match.end(),
                })
    return hits


RELATION_CUES = {
    "contains": r"\bcontains?\b|\bcontaining\b|\bloaded with\b",
    "supported_on": r"\bsupported on\b|\bsupported by\b|\bon\s+(?:the\s+)?support\b",
    "modified_by": r"\bmodified by\b|\bpromoted by\b|\bdoped with\b",
    "promoted_by": r"\bpromoted by\b|\bpromoted with\b",
    "prepared_by": r"\bprepared by\b|\bprepared via\b|\bsynthesi[sz]ed by\b",
    "measured_by": r"\bmeasured by\b|\bcharacteri[sz]ed by\b|\banaly[sz]ed by\b",
    "has_metric": r"\bsurface area\b|\bpore volume\b|\bparticle size\b|\bselectivity\b|\bconversion\b",
    "has_property": r"\bhas (?:a |an )?(?:property|activity|stability|selectivity)\b",
    "composed_of": r"\bcomposed of\b|\bconsists? of\b|\bcomprising\b",
    "modifies": r"\bmodifies\b|\bmodification of\b|\bchanges? the\b",
    "interacts_with_support": r"\binteracts? with (?:the )?support\b|\bmetal-support interaction\b",
    "has_smsi": r"\bSMSI\b|\bstrong metal-support interaction\b",
    "has_emsi": r"\bEMSI\b|\belectronic metal-support interaction\b",
    "correlates_with": r"\bcorrelat(?:es|ed|ion) with\b|\bcorrelation between\b",
    "site_of": r"\bactive site\b|\bsite of\b",
    "cross_validated_by": r"\bcross-validat(?:ed|ion)\b|\bvalidated by (?:both|multiple)\b",
    "computed_by": r"\bcalculat(?:ed|ion) by\b|\bcomputed by\b|\bDFT\b",
    "applied_to": r"\bapplied to\b|\btested for\b",
    "synergizes_with": r"\bsynerg(?:y|ize|istic)\b|\bsynergistic effect\b",
}


def load_registry_terms(config: dict) -> list[dict]:
    terms_path = resolve_path(config["registry_terms"])
    terms = []
    with terms_path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                term = json.loads(line)
                if term.get("registry_family") in PROFILE_BY_FAMILY:
                    terms.append(term)
    return terms


def load_template_index(schema: dict) -> dict[str, dict]:
    index = {}
    for group in schema.get("technique_feature_templates", {}).get("groups", []):
        for technique_id in group.get("technique_ids", []):
            index[technique_id] = {"template_id": group["template_id"], "axes_or_quantities": group.get("axes_or_quantities", []), "feature_kinds": group.get("feature_kinds", [])}
    return index


def term_aliases(term: dict) -> list[str]:
    aliases = []
    label = term.get("canonical_label")
    if isinstance(label, dict):
        aliases.extend(value for value in label.values() if isinstance(value, str))
    elif isinstance(label, str):
        aliases.append(label)
    aliases.append(term.get("original_label", ""))
    for alias in term.get("aliases", []):
        if isinstance(alias, dict):
            aliases.append(alias.get("value", ""))
        elif isinstance(alias, str):
            aliases.append(alias)
    return list(dict.fromkeys(value.strip() for value in aliases if value and value.strip()))


def build_route_plans(config: dict) -> list[dict]:
    prep_manifest = read_json(PILOT_ROOT / config["output_dir"] / "preprocessing_manifest.json")
    schema = yaml.safe_load(resolve_path(config["schema"]).read_text(encoding="utf-8"))
    runtime = yaml.safe_load(resolve_path(config["runtime_registry"]).read_text(encoding="utf-8"))
    crosswalk_path = resolve_path("../../docs/expert_feedback/normalized/" + runtime["runtime_registry"]["predicate_crosswalk_ref"])
    crosswalk = yaml.safe_load(crosswalk_path.read_text(encoding="utf-8"))["crosswalk"]["rows"]
    relation_rows = {row["source_id"]: row for row in crosswalk}
    terms = load_registry_terms(config)
    template_index = load_template_index(schema)
    trigger_index = build_trigger_profile_index(runtime)
    expert_index = build_expert_relation_index(terms)
    hop_budget = hop_policy(runtime)
    relation_catalog = build_profile_relation_catalog(runtime.get("extraction_profiles", []), crosswalk)
    knowledge_rules = build_knowledge_driven_rules(runtime)
    profiles_by_id = {item["profile_id"]: item for item in runtime.get("extraction_profiles", [])}
    task_bindings = build_record_type_index(schema)
    predicate_contract = build_predicate_contract(schema)

    matchers = []
    for term in terms:
        for alias in term_aliases(term):
            if term.get("registry_family") == "characterization_technique" and term.get("term_id") == "OTHER":
                continue
            pattern = compile_alias(alias)
            if pattern:
                matchers.append((pattern, alias, term))

    open_vocab_patterns = [
        (re.compile(pattern, re.IGNORECASE), term)
        for pattern, term in [
            (r"\bmass spectrometr(?:y|ic)\b", "mass_spectrometry"),
            (r"\bmass spectrum\b", "mass_spectrum"),
            (r"\bGC\s*[-–]?\s*MS\b", "GC-MS"),
            (r"\bLC\s*[-–]?\s*MS\b", "LC-MS"),
        ]
    ]

    plans = []
    for doc in prep_manifest.get("documents", []):
        if doc.get("status") != "PASS":
            plans.append({"document_id": doc["document_id"], "parent_document_id": doc.get("parent_document_id"), "status": "SKIPPED_PREPROCESS_FAILED", "routes": []})
            continue
        ir = read_json(PILOT_ROOT / doc["document_ir"])
        hits_by_key: dict[tuple, dict] = {}
        relation_candidates = []
        candidate_suppressions = []
        elements = ir.get("elements", [])
        for element in elements:
            text = element.get("text", "")
            if not text:
                continue
            normalized_text = normalize(text)
            anchor = element.get("source_anchor")
            # Curated expert aliases win over candidate surface patterns on the same span.
            registry_spans: list[tuple[int, int, dict]] = []
            formula_spans = [match.span() for match in re.finditer(
                r"(?<![A-Za-z0-9])[A-Z][a-z]?(?:[0-9.]*)(?:[-–][A-Z][a-z]?[0-9.]*)+(?![A-Za-z0-9])|(?<![A-Za-z0-9])[A-Z][a-z]?[0-9]+(?:[A-Z][a-z]?[0-9]*)+(?![A-Za-z0-9])",
                text,
            )]
            for pattern, alias, term in matchers:
                for count, match in enumerate(pattern.finditer(normalized_text)):
                    if count >= config["routing"].get("max_hits_per_alias_per_document", 100):
                        break
                    family = term["registry_family"]
                    # Short chemical symbols (C, O, Fe, Pt...) only route when
                    # they occur as part of a recognizable chemical formula.
                    if family == "element" and len(alias.strip()) <= 2 and not any(
                        start <= match.start() and match.end() <= end for start, end in formula_spans
                    ):
                        continue
                    profile, selection = resolve_route_profile(family, term.get("term_id"), trigger_index)
                    technique_id = term.get("term_id") if family == "characterization_technique" else None
                    feature_template = template_index.get(technique_id) if technique_id else None
                    # normalize() only folds dash characters one-for-one, so these offsets stay
                    # comparable with the raw-text offsets the candidate patterns report.
                    registry_spans.append((match.start(), match.end(), term))
                    key = (term["registry_id"], term["term_id"], element["element_id"], match.start())
                    hits_by_key[key] = {
                        "hit_id": f"{doc['document_id']}-H{len(hits_by_key)+1:05d}",
                        "surface_form": text[match.start():match.end()],
                        "matched_alias": alias,
                        "match_method": "EXACT_OR_EXPERT_ALIAS",
                        "mapping_status": "EXACT_MATCH" if alias in term_aliases(term)[:2] else "SYNONYM_MATCH",
                        "vocabulary_ref": {"registry_id": term["registry_id"], "registry_version": term.get("registry_version", "0.2.0-candidate"), "term_id": term["term_id"]},
                        "registry_family": family,
                        "profile_id": profile,
                        "profile_selection": selection,
                        "matched_trigger_id": f"{family}:{term.get('term_id')}" if selection == "RUNTIME_TRIGGER_ID" else None,
                        "expert_trigger_declared": f"{family}:{term.get('term_id')}" in trigger_index,
                        "feature_template": feature_template,
                        "source_anchor": anchor,
                        "source_text_context": text[max(0, match.start()-180):min(len(text), match.end()+260)],
                        "route_status": "ROUTED",
                        "source_start": match.start(),
                        "source_end": match.end(),
                    }
            for pattern, trigger in open_vocab_patterns:
                for match in pattern.finditer(normalized_text):
                    key = ("open_vocabulary", trigger, element["element_id"], match.start())
                    hits_by_key[key] = {
                        "hit_id": f"{doc['document_id']}-H{len(hits_by_key)+1:05d}",
                        "surface_form": text[match.start():match.end()],
                        "matched_alias": trigger,
                        "match_method": "OPEN_VOCABULARY_TRIGGER",
                        "mapping_status": "UNMAPPED_CANDIDATE",
                        "vocabulary_ref": None,
                        "registry_family": "characterization_technique_candidate",
                        "profile_id": "characterization_measurement",
                        "feature_template": {"template_id": "mass_spectrometry_and_ion_features", "axes_or_quantities": ["mass_to_charge_ratio", "isotope_mass", "relative_intensity"], "feature_kinds": ["ION", "FRAGMENT", "ISOTOPE_PATTERN", "PEAK"]},
                        "source_anchor": anchor,
                        "source_text_context": text[max(0, match.start()-180):min(len(text), match.end()+260)],
                        "route_status": "ROUTED_OPEN_VOCABULARY",
                        "source_start": match.start(),
                        "source_end": match.end(),
                    }
            for hit in match_candidate_technique_hits(text, trigger_index, template_index):
                # Identity-scoped, not span-scoped: "stability" is a curated property_category form,
                # and suppressing on overlap alone would silently move that span to another profile
                # instead of removing a duplicate route for the same expert term.
                covered = [term for start, end, term in registry_spans
                           if start < hit["source_end"] and hit["source_start"] < end
                           and term.get("term_id") == hit["candidate_term_id"]]
                if covered:
                    candidate_suppressions.append({
                        "element_id": element["element_id"],
                        "candidate_term_id": hit["candidate_term_id"],
                        "registry_family": hit["registry_family"],
                        "surface_form": hit["surface_form"],
                        "source_start": hit["source_start"],
                        "source_end": hit["source_end"],
                        "superseded_by": [{"registry_id": term["registry_id"], "term_id": term["term_id"]}
                                          for term in covered],
                        "suppression_reason": "CURATED_REGISTRY_ALIAS_COVERS_SPAN",
                    })
                    continue
                key = (hit["registry_family"], hit["candidate_term_id"], element["element_id"], hit["source_start"])
                if key in hits_by_key:
                    continue
                hit["hit_id"] = f"{doc['document_id']}-H{len(hits_by_key)+1:05d}"
                hit["source_anchor"] = anchor
                hit["source_text_context"] = text[max(0, hit["source_start"]-180):min(len(text), hit["source_end"]+260)]
                hits_by_key[key] = hit
            for source_relation_id, cue in RELATION_CUES.items():
                row = relation_rows.get(source_relation_id)
                if not row:
                    continue
                for relation_match in re.finditer(cue, text, flags=re.IGNORECASE):
                    nearby_hits = [
                        hit["hit_id"] for hit in hits_by_key.values()
                        if hit.get("source_anchor", {}).get("element_id") == element.get("element_id")
                        and min(abs(hit.get("source_start", 0) - relation_match.end()), abs(relation_match.start() - hit.get("source_end", 0))) <= 500
                    ]
                    relation_candidates.append({
                        "relation_candidate_id": f"{doc['document_id']}-R{len(relation_candidates)+1:04d}",
                        "source_relation_id": source_relation_id,
                        "canonical_predicate": row.get("canonical_predicate"),
                        "mapping_status": row.get("mapping_status"),
                        "directionality": row.get("directionality"),
                        "surface_form": text[relation_match.start():relation_match.end()],
                        "source_context": text[max(0, relation_match.start()-220):min(len(text), relation_match.end()+320)],
                        "nearby_hit_ids": nearby_hits,
                        "source_anchor": anchor,
                        "warning": "Candidate relation cue only; not an extracted fact until LLM/source validation resolves endpoints and semantics.",
                    })
        route_tasks_by_key: dict[tuple, dict] = {}
        for hit in hits_by_key.values():
            vocab = hit.get("vocabulary_ref") or {}
            template_id = (hit.get("feature_template") or {}).get("template_id")
            task_key = (vocab.get("registry_id", hit["registry_family"]), vocab.get("term_id", hit["matched_alias"]), hit["profile_id"], template_id)
            if task_key not in route_tasks_by_key:
                route_tasks_by_key[task_key] = {
                    "route_task_id": f"{doc['document_id']}-TASK{len(route_tasks_by_key)+1:04d}",
                    "vocabulary_ref": hit.get("vocabulary_ref"),
                    "registry_family": hit["registry_family"],
                    "profile_id": hit["profile_id"],
                    "feature_template": hit.get("feature_template"),
                    "mapping_status": hit["mapping_status"],
                    "mention_count": 0,
                    "mentions": [],
                    "source_anchors": [],
                }
            task = route_tasks_by_key[task_key]
            task["mention_count"] += 1
            if len(task["mentions"]) < 50:
                task["mentions"].append({key: hit.get(key) for key in ("hit_id", "surface_form", "matched_alias", "match_method", "source_anchor", "source_text_context", "source_start", "source_end")})
            if hit.get("source_anchor") and hit["source_anchor"] not in task["source_anchors"]:
                task["source_anchors"].append(hit["source_anchor"])
        routes = list(route_tasks_by_key.values())
        loaded_term_ids: set[str] = set()
        neighborhood_chars = 0
        expanded_routes = 0
        for route in routes:
            profile_row = profiles_by_id.get(route["profile_id"], {})
            expansion = knowledge_for_hit(expert_index, hop_budget, route.get("vocabulary_ref"), profile_row)
            if expansion is None:
                route["expert_knowledge"] = {"root_term_key": None, "skip_reason": "NO_REGISTRY_VOCABULARY_REF",
                                             "neighbors": [], "edges": [], "loaded_term_ids": [], "neighbor_count": 0,
                                             "is_document_fact": False}
            else:
                expanded_routes += 1
                loaded_term_ids.update(expansion.get("loaded_term_ids", []))
                neighborhood_chars += expansion.get("neighborhood_chars", 0)
                route["expert_knowledge"] = expansion
        grouped = Counter(route["profile_id"] for route in routes)
        profiles_in_scope = sorted(grouped)
        task_plan = plan_extraction_tasks(
            document_id=doc["document_id"],
            contract=predicate_contract,
            bindings=task_bindings,
            catalog_tasks_by_profile={pid: relation_catalog["relation_tasks"].get(pid, []) for pid in profiles_in_scope},
            routes=routes,
            catalog_skipped_by_profile={pid: relation_catalog["skipped"].get(pid, []) for pid in profiles_in_scope},
            rules_by_profile={pid: knowledge_rules["profiles"].get(pid, []) for pid in profiles_in_scope},
            planning_metadata={**knowledge_rules["metadata"], "rules_declared_in_runtime": knowledge_rules["declared"]},
        )
        task_plan["relation_cue_reconciliation"] = reconcile_relation_cues(
            relation_candidates, task_plan["extraction_tasks"])
        raw_hit_count = len(hits_by_key)
        route_path = PILOT_ROOT / config["output_dir"] / "route_plans" / f"{doc['document_id']}_route_plan.json"
        plan = {
            "document_id": doc["document_id"],
            "parent_document_id": doc.get("parent_document_id"),
            "source_file": doc["path"],
            "document_ir": doc["document_ir"],
            "schema_version": schema["schema_metadata"]["version"],
            "runtime_registry_version": runtime["runtime_registry"]["version"],
            "llm_called": False,
            "routing_method": "deterministic_exact_and_alias_scan_plus_runtime_trigger_ids_no_fuzzy_no_llm",
            "routing_policy_version": "p5_s02_trigger_ids_and_expert_index_v4_knowledge_driven_rules",
            "active_runtime_trigger_ids": dict(sorted(trigger_index.items())),
            "registry_term_count_indexed_locally": len(terms),
            "expert_relation_tasks": {pid: relation_catalog["relation_tasks"].get(pid, []) for pid in sorted(grouped)},
            "expert_relation_tasks_skipped": {pid: relation_catalog["skipped"].get(pid, []) for pid in sorted(grouped)},
            "knowledge_driven_rules": {pid: knowledge_rules["profiles"].get(pid, []) for pid in sorted(grouped)},
            "knowledge_driven_rule_count": sum(len(knowledge_rules["profiles"].get(pid, [])) for pid in grouped),
            "knowledge_driven_planning_declared_in_runtime": knowledge_rules["declared"],
            "knowledge_load_ledger": {
                "registry_terms_indexed": expert_index["stats"]["terms"],
                "hierarchy_edges": expert_index["stats"]["hierarchy_edges"],
                "routes_with_expansion": expanded_routes,
                "routes_without_expansion": len(routes) - expanded_routes,
                "loaded_term_ids": sorted(loaded_term_ids),
                "loaded_term_count": len(loaded_term_ids),
                "neighborhood_label_chars": neighborhood_chars,
                "load_fraction_of_registry": round(len(loaded_term_ids) / max(expert_index["stats"]["terms"], 1), 4),
                "hop_budget": {"default_hops": hop_budget["default_hops"], "maximum_hops": hop_budget["maximum_hops"],
                               "source": "runtime.lazy_loading.same_class_expansion"},
                "full_registry_injected": False,
                "knowledge_is_document_fact": False,
            },
            "matched_profile_counts": dict(grouped),
            "route_count": len(routes),
            "candidate_hit_count": raw_hit_count,
            "candidate_suppressed_by_registry_count": len(candidate_suppressions),
            "candidate_suppressions_by_registry": candidate_suppressions,
            "deduplicated_route_task_count": len(routes),
            "routes": routes,
            "relation_candidates": relation_candidates,
            "relation_candidate_count": len(relation_candidates),
            "extraction_task_plan": task_plan,
            "extraction_task_summary": task_plan["extraction_task_summary"],
            "notes": ["Route hits and relation cues are candidate retrieval signals, not extracted paper facts.", "Extraction tasks are catalog-driven plans with candidate endpoints; a planned task never asserts that the paper contains the relation.", "Knowledge-driven tasks are planned from the runtime knowledge_driven_task_planning rules, use only Schema document_instance predicates, and record the expert relation as guidance, never as a paper fact.", "No LLM was called.", "Registry aliases are indexed locally for deterministic retrieval; only matched profile material is intended for model context."],
        }
        write_json(route_path, plan)
        plan["route_plan_path"] = str(route_path.relative_to(PILOT_ROOT))
        plans.append(plan)
    write_json(PILOT_ROOT / config["output_dir"] / "route_plan_manifest.json", {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "llm_called": False,
        "documents_total": len(plans),
        "documents_with_routes": sum(1 for plan in plans if plan.get("route_count", 0) > 0),
        "routes_total": sum(plan.get("route_count", 0) for plan in plans),
        "candidate_hits_total": sum(plan.get("candidate_hit_count", 0) for plan in plans),
        "candidate_suppressed_by_registry_total": sum(plan.get("candidate_suppressed_by_registry_count", 0) for plan in plans),
        "relation_candidates_total": sum(plan.get("relation_candidate_count", 0) for plan in plans),
        "extraction_tasks_total": sum(plan.get("extraction_task_summary", {}).get("task_count", 0) for plan in plans),
        "extraction_tasks_prompt_eligible_total": sum(plan.get("extraction_task_summary", {}).get("prompt_eligible_task_count", 0) for plan in plans),
        "catalog_planned_tasks_total": sum(plan.get("extraction_task_summary", {}).get("catalog_planned_task_count", 0) for plan in plans),
        "knowledge_driven_tasks_total": sum(plan.get("extraction_task_summary", {}).get("knowledge_driven_task_count", 0) for plan in plans),
        "knowledge_driven_prompt_eligible_total": sum(plan.get("extraction_task_summary", {}).get("knowledge_driven_prompt_eligible_count", 0) for plan in plans),
        "knowledge_driven_endpoint_gaps_total": sum(len(plan.get("extraction_task_plan", {}).get("knowledge_driven_endpoint_gaps", [])) for plan in plans),
        "extraction_tasks_not_grounded_total": sum(plan.get("extraction_task_summary", {}).get("not_grounded_in_document", 0) for plan in plans),
        "extraction_task_skips_total": sum(plan.get("extraction_task_summary", {}).get("skip_count", 0) for plan in plans),
        "catalog_gap_suggestions_total": sum(plan.get("extraction_task_summary", {}).get("catalog_gap_suggestion_count", 0) for plan in plans),
        "plans": [{key: plan.get(key) for key in ("document_id", "parent_document_id", "status", "route_count", "matched_profile_counts", "route_plan_path")} for plan in plans],
    })
    return plans


def smoke_test(config: dict, preprocessed: list[dict], plans: list[dict]) -> dict:
    schema_path = resolve_path(config["schema"])
    runtime_path = resolve_path(config["runtime_registry"])
    schema = yaml.safe_load(schema_path.read_text(encoding="utf-8"))
    runtime = yaml.safe_load(runtime_path.read_text(encoding="utf-8"))
    profiles = {item["profile_id"] for item in runtime.get("extraction_profiles", [])}
    errors = []
    checks = []

    def check(name: str, passed: bool, details: str = "") -> None:
        checks.append({"check": name, "status": "PASS" if passed else "FAIL", "details": details})
        if not passed:
            errors.append(name + (f": {details}" if details else ""))

    check("schema_version_pinned", schema.get("schema_metadata", {}).get("version") == SCHEMA_VERSION_PIN, str(schema.get("schema_metadata", {}).get("version")))
    check("runtime_version_pinned", runtime.get("runtime_registry", {}).get("version") == RUNTIME_VERSION_PIN, str(runtime.get("runtime_registry", {}).get("version")))
    trigger_index = build_trigger_profile_index(runtime)
    unresolved = {key: pid for key, pid in trigger_index.items() if pid not in profiles}
    check("every_runtime_trigger_id_resolves_to_a_declared_profile", not unresolved,
          ", ".join(f"{key}->{pid}" for key, pid in sorted(unresolved.items())) or f"triggers={len(trigger_index)}")
    check("required_profiles_defined", {"characterization_measurement", "catalyst_composition_and_preparation", "reaction_performance_measurement_chain", "mechanism_argument_and_evidence"} <= profiles, ", ".join(sorted(profiles)))
    successful_docs = [item for item in preprocessed if item["status"] == "PASS"]
    failed_docs = [item for item in preprocessed if item["status"] != "PASS"]
    check("all_manifest_files_present_and_hash_match", not failed_docs, f"passed={len(successful_docs)}, failed={len(failed_docs)}")
    anchor_errors = []
    for item in successful_docs:
        ir = read_json(PILOT_ROOT / item["document_ir"])
        for element in ir.get("elements", []):
            anchor = element.get("source_anchor")
            if not anchor:
                continue
            if not all(anchor.get(key) for key in ("document_id", "element_id", "element_type", "locator")):
                anchor_errors.append(f"{item['document_id']}:{element.get('element_id')}")
    check("document_ir_anchors_resolve", not anchor_errors, f"invalid_anchor_count={len(anchor_errors)}")
    successful_plans = [plan for plan in plans if plan.get("route_count") is not None]
    unresolved_routes = [
        route for plan in successful_plans for route in plan.get("routes", [])
        if route.get("profile_id") not in profiles or not route.get("source_anchors")
        or any(not mention.get("source_anchor") for mention in route.get("mentions", []))
    ]
    check("routes_have_defined_profile_and_source_anchor", not unresolved_routes, f"invalid_route_count={len(unresolved_routes)}")
    smoke_contract = build_predicate_contract(schema)
    task_rows = [task for plan in successful_plans for task in plan.get("extraction_task_plan", {}).get("extraction_tasks", [])]
    layer_violations = [task["task_id"] for task in task_rows
                        if (smoke_contract.get(task["canonical_predicate"]) or {}).get("layer") != "document_instance"]
    check("planned_tasks_use_only_document_instance_predicates", not layer_violations,
          f"tasks={len(task_rows)}, violations={layer_violations[:5]}")
    ungrounded_prompt_tasks = [task["task_id"] for task in task_rows
                               if task["prompt_eligible"] and not task["subject_candidates"] and not task["object_candidates"]]
    check("prompt_eligible_tasks_have_grounded_endpoint_candidates", not ungrounded_prompt_tasks,
          f"violations={ungrounded_prompt_tasks[:5]}")
    anchorless_candidates = [task["task_id"] for task in task_rows
                             if any(not candidate.get("source_anchors")
                                    for candidate in task["subject_candidates"] + task["object_candidates"])]
    check("planned_endpoint_candidates_carry_source_anchors", not anchorless_candidates,
          f"violations={anchorless_candidates[:5]}")
    promoted_gaps = [plan["document_id"] for plan in successful_plans
                     if any(row["prompt_eligible"] for row in plan.get("extraction_task_plan", {}).get("expert_catalog_gap_suggestions", []))]
    check("catalog_gap_suggestions_are_never_prompt_eligible", not promoted_gaps, f"violations={promoted_gaps[:5]}")
    fact_claiming = [task["task_id"] for task in task_rows if task["is_document_fact"]]
    check("planned_tasks_never_claim_document_fact_status", not fact_claiming, f"violations={fact_claiming[:5]}")
    recomputed_task_counts = {key: sum(plan.get("extraction_task_summary", {}).get(key, 0) for plan in successful_plans)
                              for key in ("task_count", "prompt_eligible_task_count", "not_grounded_in_document", "skip_count")}
    check("task_summary_matches_task_rows",
          recomputed_task_counts["task_count"] == len(task_rows)
          and recomputed_task_counts["prompt_eligible_task_count"] == sum(1 for task in task_rows if task["prompt_eligible"]),
          ", ".join(f"{key}={value}" for key, value in sorted(recomputed_task_counts.items())))
    plans_with_hits = [plan for plan in successful_plans if plan.get("route_count", 0) > 0]
    check("at_least_one_route_generated", bool(plans_with_hits), f"documents_with_hits={len(plans_with_hits)}")
    check("llm_not_called", all(not plan.get("llm_called", True) for plan in successful_plans), f"documents_checked={len(successful_plans)}")

    selected = max(plans_with_hits, key=lambda plan: (len(plan.get("matched_profile_counts", {})), plan.get("route_count", 0))) if plans_with_hits else None
    report = {
        "report_id": "expert_feedback_pilot_smoke_test",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "test_type": "offline_no_llm_pipeline_smoke",
        "schema_version": schema["schema_metadata"]["version"],
        "runtime_registry_version": runtime["runtime_registry"]["version"],
        "manifest_documents": len(preprocessed),
        "preprocessed_documents": len(successful_docs),
        "route_plan_documents": len(successful_plans),
        "total_candidate_routes": sum(plan.get("route_count", 0) for plan in successful_plans),
        "total_candidate_mentions": sum(plan.get("candidate_hit_count", 0) for plan in successful_plans),
        "total_relation_candidates": sum(plan.get("relation_candidate_count", 0) for plan in successful_plans),
        "total_extraction_tasks": len(task_rows),
        "total_prompt_eligible_extraction_tasks": recomputed_task_counts["prompt_eligible_task_count"],
        "total_extraction_task_skips": recomputed_task_counts["skip_count"],
        "total_catalog_gap_suggestions": sum(plan.get("extraction_task_summary", {}).get("catalog_gap_suggestion_count", 0) for plan in successful_plans),
        "automatically_selected_representative_document": selected["document_id"] if selected else None,
        "representative_profile_counts": selected.get("matched_profile_counts", {}) if selected else {},
        "checks": checks,
        "errors": errors,
        "result": "PASS" if not errors else "FAIL",
        "limitations": [
            "This smoke test validates preprocessing, registry loading, route serialization, and provenance only; it is not a scientific accuracy evaluation.",
            "PDF figures are anchorable as visual blocks but not OCRed; DOCX inline pictures are counted but not interpreted.",
            "Alias scan is deterministic and intentionally broad; ambiguous matches are candidates for later LLM/context disambiguation.",
            "No LLM/API calls were made.",
        ],
    }
    write_json(PILOT_ROOT / config["output_dir"] / "smoke_test_report.json", report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=["preprocess", "route", "smoke", "all"], default="all")
    args = parser.parse_args()
    config = load_config()
    if config.get("llm_enabled"):
        print("Refusing to run: this stage runner is designated no-LLM only.", file=sys.stderr)
        return 2
    prep_path = PILOT_ROOT / config["output_dir"] / "preprocessing_manifest.json"
    route_manifest = PILOT_ROOT / config["output_dir"] / "route_plan_manifest.json"
    if args.stage in {"preprocess", "all"}:
        preprocessed = preprocess_all(config)
    else:
        preprocessed = read_json(prep_path)["documents"]
    if args.stage == "preprocess":
        passed = sum(1 for item in preprocessed if item.get("status") == "PASS")
        failed = len(preprocessed) - passed
        print(json.dumps({"stage": "preprocess", "documents": len(preprocessed), "passed": passed, "failed": failed}, ensure_ascii=False))
        return 0 if failed == 0 else 1
    if args.stage in {"route", "all"}:
        plans = build_route_plans(config)
    else:
        manifest = read_json(route_manifest)
        plans = []
        for row in manifest.get("plans", []):
            if row.get("route_plan_path"):
                plans.append(read_json(PILOT_ROOT / row["route_plan_path"]))
            else:
                plans.append(row)
    if args.stage == "route":
        print(json.dumps({"stage": "route", "documents": len(plans), "candidate_routes": sum(plan.get("route_count", 0) for plan in plans)}, ensure_ascii=False))
        return 0
    if args.stage in {"smoke", "all"}:
        report = smoke_test(config, preprocessed, plans)
        print(json.dumps({"result": report["result"], "documents": report["preprocessed_documents"], "candidate_routes": report["total_candidate_routes"], "representative": report["automatically_selected_representative_document"], "errors": report["errors"]}, ensure_ascii=False, indent=2))
        return 0 if report["result"] == "PASS" else 1
    print(json.dumps({"stage": args.stage, "documents": len(preprocessed), "route_plans": len(plans)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
