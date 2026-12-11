# Catalysis Literature Structuring Pipeline

**Version**: 1.0.0
**Release Date**: 2026-12-11
**Status**: Engineering-validated on three real papers — scientific accuracy **not** independently human-reviewed
**Previous name**: Catalyst Knowledge Expert Kit (v0.1.0, kept as history)

Automates the conversion of a single catalysis paper (main text + SI/attachments) into an
expert-reviewable knowledge archive: strict-schema records and relations, entity/fact
normalization, seven-category author cognition, full-text knowledge template, scientific
question cards, tiered candidate relations, and one HTML review page per paper.

Everything the pipeline emits is labelled with its extraction source and a verdict state
(`VALID` / `FAILED` / `NOT_EXTRACTED` / `NOT_REPORTED` / `UNASSESSED`). Nothing is presented
as verified science.

---

## What this pipeline actually does

One entry point runs a **fixed ten-stage workflow per document**:

| Stage | Name | Paid |
|---|---|---|
| P01 | Full-document input and parsing (Document IR) | no |
| P02 | Expert-knowledge routing + structured extraction + strict exit | **yes** |
| P03 | Entity normalization, fact assembly, graph construction | no |
| P04 | Seven-category author cognition extraction | **yes** |
| P07 | Full-text knowledge archive (template slots K01–K12, filled item by item) | **yes** |
| P08 | Final knowledge archive merge | no |
| P09 | Normalized entities / facts / cognition / relations (NORM-P01–P04) | no |
| P10 | Candidate relation tiering and open-relation admission | no |
| P05 | LLM full-text understanding and scientific question cards | **yes** |
| P06 | Unified archive integration, evidence linking, HTML generation | no |

Stage preconditions are hard-wired: a stage whose inputs are missing produces nothing and is
recorded as `BLOCKED` with the reason. Failures are never papered over with empty artefacts.

Three properties are invariants, not preferences:

- **Strict exit** — first-pass extraction plus any declared repair rounds are unioned and then
  re-checked by the **unmodified** schema validator. Terminal states are only `VALID` or `FAILED`.
  The schema is never relaxed, and information is never deleted to manufacture a pass.
- **Append-only fusion** — historical strict rows are supplied back row by row keyed on `row_uid`
  with a hash; block replacement of the strict export was removed from the production path.
- **Verbatim evidence** — every quote must be re-findable in the exact element text that was sent
  to the model (after ligature/hyphenation normalisation). PDF layout damage therefore produces
  `FAILED` items rather than fabricated citations.

### Knowledge layers

- **Knowledge graph**: records, relations, evidence and unresolved items in JSONL, plus normalized
  entities, canonical facts, canonical relations (`EXPLICIT` / `CANDIDATE` / `UNRESOLVED`) and
  tiered open relations (`STANDARD` / `AUDIT_ONLY` / `OPEN`).
- **Seven categories of author cognition**: Scientific Claim, Mechanistic Explanation, Scientific
  Hypothesis, Research Contribution, Research Limitation, Research Gap, Future Direction.
  These are the authors' epistemic status, not the extractor's opinion, and limitations or gaps
  are never invented from common sense — if the paper does not state one, it is recorded as such.
- **Full-text understanding**: a frozen 10-field Chinese scientific-question card template, plus
  the K01–K12 single-document knowledge template.
- **Expert review HTML**: one self-contained review page per paper. These pages are generated at
  runtime and are **not** committed to this repository; their structure is described in
  `examples/expert_feedback_pilot/SINGLE_DOCUMENT_WORKFLOW.md`.

---

## Installation

Requires Python 3.11+.

```bash
git clone https://github.com/JinhZhao/CatalystKnowledge.git
cd CatalystKnowledge
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## Configuration

Credentials come from the environment only. No key is embedded anywhere in this repository.

```bash
export LLM_API_KEY="..."                                  # required for paid stages
export LLM_API_BASE="https://<your-openai-compatible-endpoint>/v1"
export LLM_MODEL="DeepSeek-Flash"                          # extraction model used for validation
```

`examples/expert_feedback_pilot/pilot_config.yaml` pins the knowledge assets the pipeline reads:

| Asset | Path |
|---|---|
| Schema | `proposed_schemas/catalysis_expert_feedback_schema_v0_4.yaml` (0.4.1-candidate) |
| Runtime registry (5 extraction profiles) | `docs/expert_feedback/normalized/domain_registry_runtime_v0_4.yaml` (0.4.0-candidate) |
| Term dictionary | `docs/expert_feedback/normalized/domain_registry_candidate_v0_2.jsonl` (1278 indexed terms) |
| Adjudications | `docs/expert_feedback/normalized/expert_adjudications_v0_2.jsonl` |
| Routing design | `docs/expert_feedback/P3_ROUTING_DESIGN.md` |
| Full-text procedure (P05, frozen) | `examples/expert_feedback_pilot/output_s027/sq_three_docs/{SQ_TEMPLATE.json,SQ_EXTRACTION_SKILL.md}` |

Routing is exact-name plus alias scanning only — no fuzzy matching and no LLM involvement in
routing. The five profiles are `catalyst_composition_and_preparation`,
`characterization_measurement`, `reaction_performance_measurement_chain`,
`mechanism_argument_and_evidence`, `solid_state_nmr_peak_and_assignment`.

### Supplying papers

Original literature is **not** distributed here (copyright and confidentiality). Put your own
files under `examples/expert_feedback_pilot/input/papers/<DOCUMENT_ID>/` and declare them in
`examples/expert_feedback_pilot/reports/test_set_manifest.json`. The bundled manifest describes a
private corpus; running against a fresh clone will honestly report `SOURCE_MISSING` for it, and
`pilot_config.yaml` must then be pointed at your own manifest. Missing SI is a hard-marked
condition: citations of the SI in the main text do not count as read, and the affected categories
are recorded `NOT_EXTRACTED` — the run continues and nothing is invented.

## Running

```bash
cd examples/expert_feedback_pilot

# full chain for one document (paid stages require explicit approval)
python -X utf8 tools/pilot_single_doc_workflow.py --document-id <DOC> --stage all --allow-llm

# one stage only; all documents use the same entry and the same stage order
python -X utf8 tools/pilot_single_doc_workflow.py --document-id <DOC> --stage P02 --allow-llm

# offline re-derivation of the archive layers (0 paid calls)
python -X utf8 tools/pilot_single_doc_workflow.py --document-id <DOC> --stage P08,P06

# reuse validated historical stage output instead of re-paying for it (logged as CACHE_REUSE, per file with sha)
python -X utf8 tools/pilot_single_doc_workflow.py --document-id <DOC> --stage P04,P05,P06 \
  --reuse P04,P05 --reuse-seven <dir> --reuse-sq <dir>

# build commands without calling the model / rebuild only the unified index
python -X utf8 tools/pilot_single_doc_workflow.py --document-id <DOC> --stage P02 --dry-run
python -X utf8 tools/pilot_single_doc_workflow.py --stage index
```

Guardrails built into the entry:

- Paid stages (`P02/P04/P05/P07`) refuse to run unless `--allow-llm` is given or they are listed in `--reuse`.
- The entry authenticates once with the same request stack before any batch call (`auth_gate`), and
  does not start a batch if that probe is red.
- Generation ceiling defaults to 48000 tokens; 24000 truncates long answers.
- Proxy bypass is injected **per child process**, never globally.
- Each workspace writes `runs/workflow_ledger.json` with per-stage status, provenance
  (`FRESH` / `CACHE_REUSE`), artefact hashes and per-stage cost.

**Always go through the entry point.** The stage scripts carry historical default paths; invoking
one directly with unset redirection variables writes into older workspaces.

## Outputs

Each run gets its own workspace `<workspace-root>_<DOCUMENT_ID>/`:

```
input/                    package manifest, p01 input report, table-gap diagnosis
document_ir/              page and element anchored IR
route_plans/              routing hits and extraction tasks
llm_extractions/<run>/    per-call ledgers and payloads
final_knowledge/          strict exit: records / relations / evidence / unresolved (.jsonl)
entities/                 normalized entities, suspected duplicates, four relation layers
epistemic_seven/          seven-category cognition items, rejects, category status
p031_fulltext/            K01–K12 archive, self-check, coverage CSV, input manifest
p033_final/               merged final archive + self-check + FINAL_REPORT.md
normalized/               v2 archive, canonical facts/relations, reports and CSVs
open_knowledge/           tiered relations, candidate links, admission ledger
sq/                       scientific question cards + review page
final_review.html         per-paper expert review page
FINAL_REPORT.md           this document's per-run counterpart
```

Reading the numbers correctly: strict-export row counts describe only one lineage face
(first pass + repair rounds); rows supplied back by `row_uid` appear only at the row level.
Always state which face a count was taken from.

---

## Repository layout

```
src/catalyst_knowledge/        core framework (schema, pipeline, adapters, store) — do not modify
scripts/                       execution scripts for the v0.1.0 14-stage DAG
tests/                         framework test suite
config/                        pipeline DAG configs, prompts, quantity and anchor definitions
proposed_schemas/              candidate schemas (editable by domain experts)
docs/                          framework documentation
docs/expert_feedback/          expert knowledge assets: registry terms, routing design, audits
examples/F02/                  v0.1.0 example output (six-dimension extraction)
examples/expert_feedback_pilot/  ← the current pipeline lives here
    tools/pilot_single_doc_workflow.py   unified entry (ten stages)
    tools/*.py                           stage modules
    tests/                               pilot-layer offline test suite
    SINGLE_DOCUMENT_WORKFLOW.md          workflow contract + verified batch readings
    pilot_config.yaml                    asset pins and runtime parameters
    reports/test_set_manifest.json       document package definition
examples/expert_feedback_pilot/output*/  run artefacts — gitignored, not distributed
```

Framework boundaries in `AGENTS.md` still apply: `src/`, `scripts/`, `tests/` and
`config/pipeline*.yaml` are framework, `config/prompts/**`, `proposed_schemas/**` and the
dictionary files are expert-editable.

## Relationship to v0.1.0

The v0.1.0 layer (a 14-stage DAG over `config/pipeline_014_real_e2e_gate.yaml`, six extraction
dimensions, VLM figure analysis, F02 example) remains in the repository and is documented in
`docs/PIPELINE_OVERVIEW.md`. **The single-document pipeline above does not run that DAG.** The two
generations are separate: the current workflow is the `examples/expert_feedback_pilot` layer.

---

## Known limitations

These are measured, not hypothetical. Full detail per batch is in
`examples/expert_feedback_pilot/SINGLE_DOCUMENT_WORKFLOW.md` (§5.1, §6, §7).

1. **Strict relation count is not knowledge volume.** The strict layer requires a complete
   sample–experiment–result triple with identifiable endpoints, so genuinely new strict relations
   are rare. The gap ledger is more informative than the pass rate.
2. **Table structure is incomplete.** PyMuPDF's default `lines` strategy detects zero tables on
   ruled-free layouts (e.g. Elsevier two-column tables); the `text` strategy misclassifies whole
   pages. Table text still reaches extraction as paragraph elements, but row/column structure and
   table-level evidence anchors are missing.
3. **Raster figures are not OCR'd.** In-figure text and axis values are not read; a figure can
   only be cited as a FIGURE element.
4. **Full-text understanding and the strict layer are not co-sourced.** Question cards are
   generated over whole-document semantics and are not aligned item-by-item with strict-export
   records; the two cannot corroborate each other.
5. **Verbatim citation coverage is low and unevenly distributed** across the three validated
   papers (11.0% / 29.4% / 9.0% of strict anchors carry a ≥25-character quote). The first cause is
   the binding channel, not the model skipping the source text: many first-pass payload anchors
   have no `quote` key at all.
6. **`--reuse-exit` appends by folding on `row_uid`.** `row_uid` is positional within a run, so it
   is neither stable nor unique across runs; export row counts must not be read as "all historical
   knowledge was preserved".
7. **Credits are not obtainable** from the gateway response, so the ledger records
   `NOT_AVAILABLE` rather than an estimate.
8. **No model-side upgrade was performed.** Extraction is fixed at DeepSeek-Flash, temperature
   0.1. Scientific accuracy has **not** been independently human-reviewed; all artefacts carry
   their extraction source and verdict state.
9. **P09 leaves three documented reds** (relation-conservation key granularity, one cross-layer
   citation-element difference, and a status domain table that is out of sync with its producer).
   None was silenced by widening a judge or editing an expectation.
10. **Two repository-wide invariant tests fail at this release** in
    `examples/expert_feedback_pilot/tests/test_p5_s026_u9a_anchor_normalization.py`: the
    "only one anchor-position writer" contract and the inline anchor-index debt list. Both are
    unfixed here because this release is a version publication, not a code-quality campaign.
11. **Review page geometry still defects** (long space-free card titles overflow) and the review
    pages themselves are not distributed, so this cannot be demonstrated from a fresh clone.
12. **The P03.2 scientific-quality evaluation layer is not connected** to the unified entry; its
    denominators were written for one paper. It is registered as `NOT_RUN` per face rather than
    reported as checked.
13. **No literature inputs are distributed** (copyright plus private-data policy): `input/` (10 PDFs,
    2 DOCX) and every `output*` workspace are excluded. A fresh clone therefore cannot reproduce a
    real extraction end-to-end, and 19 pipeline tests plus 1 skip error out purely for want of those
    artefacts (§Testing). You must supply papers under `examples/expert_feedback_pilot/input/papers/<DOC>/`
    yourself; `reports/test_set_manifest.json` shows the expected layout.
14. **`--dry-run` over-reports input readiness.** On a clone with no inputs,
    `--document-id <DOC> --stage P01 --dry-run` prints `PASS {"files": 2, "documents_parsed": 0,
    "source_missing": []}`, while the same command **without** `--dry-run` records `false`.
    Cause: `source_status` in `examples/expert_feedback_pilot/tools/pilot_single_doc_workflow.py:300-345`
    counts files *declared by the manifest* rather than probing the disk, so a missing input renders as
    "nothing missing". Treat the non-dry-run ledger as authoritative; this release changes no code.
15. **The frozen fact universe is host-bound.** `s027_real_objects/t02_manifest.json` records its inputs
    as absolute paths from the originating workspace, and those bytes are published unmodified because
    rewriting them would falsify the provenance record. `tools/pilot_open_relation_admission.py:58,145-168`
    resolves that manifest's own `inputs.entities` and, when the resolved root differs from the current
    document's workspace, verdicts `facts_foreign_batch` and contributes zero facts. This is the
    cross-batch contamination gate working as designed, **not** a defect — but it means an out-of-the-box
    clone gets an empty independent-fact layer. (Read from the code path; not executed here, because
    reaching it requires the `output_s027` artefacts that limitation 13 excludes.)

---

## Testing

```bash
# framework suite
pytest tests/

# pipeline (offline, no LLM calls)
pytest examples/expert_feedback_pilot/tests -q
```

Measured on this release tree, in **two faces** because the run artefacts are deliberately not distributed:

| face | framework `tests/` | pipeline `examples/expert_feedback_pilot/tests` |
|---|---|---|
| working tree (batch artefacts present) | 138 collected, not re-run here | **381 passed / 2 failed**, 162 subtests |
| clean clone (what `git clone` gives you) | **134 passed / 4 failed** | **361 passed / 7 failed / 14 errors / 1 skipped**, 162 subtests |

Durations are deliberately not quoted: re-runs of the identical tree ranged from ~26 s to ~69 s depending on machine
load, so wall-clock is not a pass criterion here. Counts are.

Both red faces are accounted for, not averaged away:

- The 20-item clone-side delta is **not missing code**. Running the same three test files on both faces gives
  `2 failed / 144 passed` in place versus `7 failed / 14 errors / 125 passed` in the clone — the delta matches exactly,
  and every one of those items raises `FileNotFoundError` on an excluded `output/`, `output_s025/` or
  `output_s026_u10b/` artefact (see limitation 13). One test skips itself when its frozen input is absent.
- The 2 shared pipeline reds are the invariant contracts in limitation 10 — reported, not suppressed;
  no test was deleted, no assertion weakened, no expected value edited.
- The 4 framework reds **predate this release**: extracting `2a26dfa` (v0.1.0) and running the same command yields
  `134 passed / 4 failed` with identical node IDs, so they are a v0.1.0 baseline, not a regression from this publication.

---

## Contributing and review workflow

Domain experts drive the science; engineering keeps the evidence chain honest. Concretely:
tell us *what* should be extracted, not how to code it — the expression belongs in
`config/prompts/**`, `proposed_schemas/**` and the dictionary files, each of which is validated by
a schema or syntax check before a paid batch runs.

1. Fork, branch (`feature/…`, `fix/…`, `docs/…`), change, test, open a pull request.
2. Framework bugs found in `src/`, `scripts/`, `tests/` or `config/pipeline*.yaml` must be filed as
   an Issue with label `framework-bug`, not fixed in a feature PR.
3. Any claim added to a report must be recomputable from stored artefacts; numbers copied from a
   ledger summary without a disk-side cross-check are treated as unverified.

See `CONTRIBUTING.md` and `AGENTS.md`.

## Documentation

- **[examples/expert_feedback_pilot/SINGLE_DOCUMENT_WORKFLOW.md](examples/expert_feedback_pilot/SINGLE_DOCUMENT_WORKFLOW.md)** — handoff contract: stage map, invariants, input/output faces, verified batch readings, open problems for the engineering team
- **[docs/expert_feedback/P3_ROUTING_DESIGN.md](docs/expert_feedback/P3_ROUTING_DESIGN.md)** — routing design
- **[docs/PIPELINE_OVERVIEW.md](docs/PIPELINE_OVERVIEW.md)**, **[docs/PROMPT_SCHEMA_CATALOG.md](docs/PROMPT_SCHEMA_CATALOG.md)**, **[docs/LOCAL_TESTING_GUIDE.md](docs/LOCAL_TESTING_GUIDE.md)** — v0.1.0 framework documentation
- **[RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md)** — what was included, excluded and verified for this release

## License

**No license has been declared for this repository.** The v0.1.0 README referred to an MIT
`LICENSE` file, but no such file exists in any commit — that claim was incorrect and has been
removed here. Until the PI adds a `LICENSE` file, all rights are reserved by default, and this
project should be treated as internal research software rather than open-source. The repository is
currently public; if that is not intended, change its visibility on GitHub.

## Citation

```bibtex
@software{catalysis_literature_structuring_pipeline_2026,
  title  = {Catalysis Literature Structuring Pipeline: single-document extraction of strict
            knowledge, author cognition and evidence-traceable review archives},
  author = {Zhao, Jinhui},
  year   = {2026},
  version= {1.0.0},
  url    = {https://github.com/JinhZhao/CatalystKnowledge}
}
```

## Contact

- **Project Lead / PI**: Jinhui Zhao
- **Repository**: https://github.com/JinhZhao/CatalystKnowledge
- **Issues**: https://github.com/JinhZhao/CatalystKnowledge/issues

**Last Updated**: 2026-12-11
