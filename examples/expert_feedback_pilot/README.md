# Expert Feedback Pilot Literature Set

This directory holds input literature prepared for the current single-document extraction design work.

## Directories

- `input/papers/<document_id>/`: one main paper plus any available supplementary information.
- `input/archives/`: original archives retained unchanged.
- `output/`: Document IR and route plans are generated; reserved next for candidate structured extraction and HTML reports.
- `reports/`: source manifest, smoke-test report, run logs, validation reports, and expert feedback.

## Documents

- `FU001`–`FU005`: five papers from `文献 FU.zip`, each grouped with its supplied SI files.
- `DOC008`: `8、Advances in the green and ontrollable synthesis of MWW zeolite.pdf`.
- `DOC009`: `9、（共一第三）Direct synthesis of novel layered MCM-56 zeolite using a boron-assisted cyclohexylamine system.pdf`.

See `reports/test_set_manifest.json` for exact filenames, archive member paths, byte sizes, and SHA-256 checksums. This is a source inventory, not a manually annotated gold set. The first pass does not require manual labels. The no-LLM preprocessing and deterministic route smoke passed. Real LLM extraction has started but the full run is currently partial due to DICP chat connection failures; the current HTML labels successful, failed, and not-run chunks explicitly.

The staged execution gates and data-flow contract are documented in [`../../docs/expert_feedback/PILOT_EXECUTION_PLAN.md`](../../docs/expert_feedback/PILOT_EXECUTION_PLAN.md). The offline runner is [`tools/pilot_workflow.py`](tools/pilot_workflow.py); the LLM extraction/report adapter is [`tools/pilot_llm_workflow.py`](tools/pilot_llm_workflow.py), configured by [`pilot_config.yaml`](pilot_config.yaml). Current run details are in [`reports/llm_run_20261202T122738Z.md`](reports/llm_run_20261202T122738Z.md).

Run the offline A–D workflow from the repository root:

```powershell
python examples/expert_feedback_pilot/tools/pilot_workflow.py --stage all
```

This command does not call an LLM. `--stage preprocess`, `--stage route`, and `--stage smoke` can be run separately after their prerequisite outputs exist.

## Unified final-stage entry (P5-S02.6-U12f)

[`tools/pilot_final_workflow.py`](tools/pilot_final_workflow.py) is the single entry for the whole chain. It
orchestrates the existing stage drivers by subprocess — it does not reimplement extraction, validation, or
recovery, so every gate those drivers carry still applies.

```powershell
python examples/expert_feedback_pilot/tools/pilot_final_workflow.py --stages tables,html
```

Stages, in fixed order: `preprocess, route, preflight, extract, report, export, install, tables, html, probe`.
`--stages` is normalised against that order, so a mis-ordered request cannot build pages on stale tables.

Two gates protect things that are expensive or already frozen:

- `preflight` / `extract` reach the gateway and spend quota, so they require `--allow-llm`; the default chain is offline.
- `install` overwrites the delivered exit (`output_s026/final_knowledge`), so it is refused while that directory
  exists unless `--allow-exit-rewrite` is given, or the exit is redirected to a throwaway directory.

Per stage the entry records the driver path and SHA-256, argv, return code, duration, declared artifacts and
their hashes, files written inside the declared scope, and stdout/stderr tails. A stage fails (and the chain
stops) if the driver returns non-zero, a declared artifact is missing, expected stdout fields are absent, or the
run touched any file outside that stage's declared scope. `output_s026/workflow_manifest.json` carries the result.

`P5_PILOT_DIR`, `P5_FINAL_KNOWLEDGE_DIR`, `P5_U12C_STAGE`, and `P5_U12B_DIR` redirect those roots for
reproduction runs; with a redirected exit, `html` is refused because the page driver writes its reports into the
delivery directory and would leave pages and exit on different data bases.

Auto-recovery and directed-supplement passes are intentionally not in this entry: they run through
`tools/auto_recovery_engine.py` (`build_recovery_run`) under their own per-unit quota guards, and the downstream
stages here consume the run directories those passes already wrote.
