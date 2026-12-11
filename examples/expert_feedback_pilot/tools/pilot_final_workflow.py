"""U12f: 单一自动化入口——按序调用既有阶段工具，不重写工作流引擎。

为什么要一个入口而不是又一个脚本：S02.6 的各阶段此前是人在控制台一条条敲的（路由 → 抽取 → 恢复 → 出口 →
装机 → 表 → 页面），没人能一次把链路跑完，而漏掉的阶段会让下游产物静默变陈。本入口只做编排：每个阶段都是对
同一个驱动的一次 subprocess 调用，参数与人工调用一致，因此已验证过的抽取/恢复/校验逻辑连同各自的闸门仍留在原
文件里（PI §6：不得重新开发整套工作流引擎）。

入口只补调用者在控制台上看不见的四类证据：
  * 退出码 0 不等于产出了东西——每阶段声明的产物必须在其后存在，缺失即 FAIL；
  * 触达网关/花额度的阶段（preflight、extract）必须显式 `--allow-llm`，默认链路纯离线；
  * 五个结果树整体前后哈希：只允许该阶段声明的写入范围变动，越界改动或删除逐文件点名并 FAIL；
  * 覆盖已冻结出口事实表的 install 阶段默认拒绝，需 `--allow-exit-rewrite`，或把 P5_FINAL_KNOWLEDGE_DIR 指向临时目录。

自动恢复与定向补充轮不在本入口内复刻：它们由 tools/auto_recovery_engine.py 的 build_recovery_run 在各单元驱动
下执行，需要各自的筛查输入和额度闸门；本入口的下游阶段直接消费那些 run 已写出的产物。

凭据只记录"是否存在 + 长度 + sha 前 12 位"，值不进对话、manifest 或命令行。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

# 重定向时 Windows 会用本地编码（cp936）写 stdout，台账文件就不是 UTF-8，中文问题串会变成乱码。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

PILOT = pathlib.Path(os.environ.get("P5_PILOT_DIR") or pathlib.Path(__file__).resolve().parents[1])
TOOLS = PILOT / "tools"
S026 = PILOT / "output_s026"
OUT = PILOT / "output"
CANON_EX = S026 / "final_knowledge"
EX = pathlib.Path(os.environ.get("P5_FINAL_KNOWLEDGE_DIR") or CANON_EX)
# 一个开关把整条链（含各阶段产物目录）搬到临时根；默认就是交付目录，行为与人工调用一致。
CHAIN = pathlib.Path(os.environ.get("P5_CHAIN_DIR") or (EX.parent if EX.resolve() != CANON_EX.resolve() else S026))
# IR/预处理台账所在批根：出口、表格、元数据阶段都从这里读 preprocessing_manifest 与 route_plan_manifest。
IR_ROOT = pathlib.Path(os.environ.get("P5_IR_ROOT") or os.environ.get("P5_U12C_SOURCE_ROOT")
                       or PILOT / "output_s026_u11e")
STAGE_DIR = pathlib.Path(os.environ.get("P5_U12C_STAGE") or PILOT / "_work" / "u12c_stage")
# 各阶段驱动认自己的输出开关（pilot_fact_revalidation.py 读 P5_T06_OUT_DIR，pilot_single_doc_export.py 读
# P5_T07_OUT_DIR）。入口的写入范围与产物声明必须跟同一开关搬家，否则真实批次写进独立目录会被判成越界写入，
# 而声明的产物仍指向上一个批次的陈旧文件——两头的账都是假的。
REVAL_OUT = pathlib.Path(os.environ.get("P5_T06_OUT_DIR") or CHAIN / "fact_revalidation")
SINGLE_OUT = pathlib.Path(os.environ.get("P5_T07_OUT_DIR") or CHAIN / "single_doc")
# 台账跟着链路根走：干跑不得覆盖已交付的 workflow_manifest.json
MANIFEST_PATH = CHAIN / "workflow_manifest.json"
SNAPSHOT_ROOTS = (OUT, PILOT / "output_s025", S026, PILOT / "output_s026_u10b", PILOT / "output_s026_u11e", CHAIN)

# Pipeline order. `--stages` is normalised against this list, so an out-of-order request cannot build the pages
# on top of stale tables. 顺序即 PI §10 的十四步：元数据 → 实体归一化 → 角色修正 → 认知型知识 → 事实重评
# → 单篇结构化数据 → 单篇审计 HTML；自动恢复/覆盖检查/定向补充由抽取阶段的上游引擎负责（见 unavailable）。
# audit_html 必须在 html 之前：总览页是「审计页存在才挂链接」，反序会让从零重建的链路少一排入口。
ORDER = ("preprocess", "route", "preflight", "extract", "report", "export", "install",
         "metadata", "entities", "roles", "epistemic", "revalidate", "single_doc",
         "tables", "audit_html", "html", "probe")

# §10 列出的步骤里，本入口不复刻的三段及其原因（诚实披露缺口，而不是假装一条命令跑完）。
UNAVAILABLE = {
    "自动恢复": "由 tools/auto_recovery_engine.py 的 build_recovery_run 执行，需要失败块筛查输入与额度闸门；"
              "没有独立 CLI 驱动，历史上由 scratch 脚本逐块发起。",
    "覆盖检查": "六态覆盖尺子在抽取/出口阶段函数里，靠 scratch 台架调用；本入口只消费其落盘产物。",
    "定向补充": "定向补充轮同样是 build_recovery_run 的 directed_supplement 通道，需要筛查输入 + 额度闸门，无独立驱动。",
}

# §10 之外的入口支撑阶段：它们不是一条知识步骤，但没有它们链条跑不通（前置 IR、出口构建与装机、报告页、证据复验）。
SUPPORT_STAGES = {
    "preprocess": "§10 的起点是「已有 IR」，本阶段负责生成该 IR 与预处理清单。",
    "preflight": "抽取前的网关/凭据探测，不产出知识。",
    "report": "抽取阶段的可读报告页，属工程副产物。",
    "export": "把三篇的有效记录融合成统一出口（§10 各步读的就是这个出口）。",
    "install": "把出口装入交付目录并逐行复验计数。",
    "probe": "出口证据引文能否映射回 IR 原文的只读复验。",
}

# PI §10 十四步 → 承担阶段（steps 里的名字必须都在 STAGES 里；gaps 必须都能对上 UNAVAILABLE 的键；
# 未归入任何步骤的阶段必须在 SUPPORT_STAGES 里说明，否则本入口自己不合格）。
STEPS: dict[str, dict] = {
    "01_文献元数据及基础标签": {"stages": ["metadata"]},
    "02_专家知识识别": {"stages": ["route"]},
    "03_任务规划": {"stages": ["route"]},
    "04_证据定位": {"stages": ["extract"]},
    "05_LLM抽取": {"stages": ["extract"]},
    "06_自动恢复": {"stages": [], "gaps": ["自动恢复"]},
    "07_覆盖检查": {"stages": [], "gaps": ["覆盖检查"]},
    "08_定向补充": {"stages": [], "gaps": ["定向补充"]},
    "09_科学实体归一化": {"stages": ["entities"]},
    "10_科学事实融合": {"stages": ["entities", "roles"]},
    "11_科研认知型知识整理": {"stages": ["epistemic"]},
    "12_专业标签补全": {"stages": ["metadata", "revalidate"]},
    "13_单篇文献结构化数据": {"stages": ["single_doc", "tables"]},
    "14_单篇文献科研审计HTML": {"stages": ["audit_html", "html"]},
}


def step_integrity_problems() -> list[str]:
    """步骤表自身的可执行校验：引用了不存在的阶段、或缺口没有说明，就是入口的缺陷。"""
    problems = []
    for step, spec in STEPS.items():
        for stage in spec["stages"]:
            if stage not in STAGES:
                problems.append(f"{step} 引用了未定义阶段 {stage}")
        for gap in spec.get("gaps", ()):
            if gap not in UNAVAILABLE:
                problems.append(f"{step} 声明缺口 {gap} 却没有 UNAVAILABLE 说明")
    declared = {g for spec in STEPS.values() for g in spec.get("gaps", ())}
    if missing := [g for g in UNAVAILABLE if g not in declared]:
        problems.append(f"UNAVAILABLE 里的缺口没有对应步骤：{missing}")
    if uncovered := [s for s in ORDER if s not in {x for v in STEPS.values() for x in v["stages"]}
                     and s not in SUPPORT_STAGES]:
        problems.append(f"阶段既不属于 §10 步骤也不是已说明的支撑阶段：{uncovered}")
    if phantom := [s for s in SUPPORT_STAGES if s not in STAGES]:
        problems.append(f"SUPPORT_STAGES 里有未定义阶段：{phantom}")
    return problems


def step_status(run_order: list[str], records: list[dict] = ()) -> dict:
    """按本次选择与执行结果给十四步判定：本轮执行 / 本轮未选但可执行 / 已披露缺口 / 停在人在环闸门。"""
    done = run_order
    waiting, failed, ran = {}, {}, set()
    for r in records or ():
        probs = list(r.get("problems") or [])
        if r.get("awaiting_human"):   # 该阶段所有红灯都出自同一个人在环闸门（含它导致的非零退出与缺清单）
            waiting[r["stage"]] = probs
        elif probs:
            failed[r["stage"]] = probs
        else:
            ran.add(r["stage"])
    out = {}
    for step, spec in STEPS.items():
        if spec.get("gaps"):
            out[step] = {"verdict": "DISCLOSED_GAP", "why": "；".join(UNAVAILABLE[g] for g in spec["gaps"])}
            continue
        if missing := [s for s in spec["stages"] if s not in done]:
            out[step] = {"verdict": "NOT_SELECTED", "stages": spec["stages"], "missing_from_this_run": missing}
        elif red := {s: failed[s] for s in spec["stages"] if failed.get(s)}:
            out[step] = {"verdict": "FAILED", "stages": spec["stages"], "problems": red}
        elif pend := {s: waiting[s] for s in spec["stages"] if waiting.get(s)}:
            out[step] = {"verdict": "AWAITING_HUMAN_GATE", "stages": spec["stages"], "pending": pend}
        elif never := [s for s in spec["stages"] if s not in ran]:
            out[step] = {"verdict": "NOT_RUN", "stages": spec["stages"], "not_run": never,
                         "why": "链路在更早的阶段停住，本步未执行"}
        else:
            out[step] = {"verdict": "RAN", "stages": spec["stages"]}
    return out


STAGES: dict[str, dict] = {
    "preprocess": {"driver": "pilot_workflow.py", "args": ("--stage", "preprocess"),
                   "scope": (OUT,), "artifacts": (OUT / "preprocessing_manifest.json",)},
    "route": {"driver": "pilot_workflow.py", "args": ("--stage", "route"),
              "scope": (OUT,), "artifacts": (OUT / "route_plan_manifest.json",)},
    "preflight": {"driver": "pilot_llm_workflow.py", "args": ("--stage", "preflight"), "llm": True,
                  "stdout_json": ("credential_configured", "credential_env_name")},
    "extract": {"driver": "pilot_llm_workflow.py", "args": ("--stage", "extract"), "llm": True, "passthrough": True,
                "scope": (OUT / "llm_extractions", OUT / "latest_llm_run.json"),
                "stdout_json": ("run_id", "run_status"),
                "run_manifest_dir": OUT / "llm_extractions"},
    "report": {"driver": "pilot_llm_workflow.py", "args": ("--stage", "report"),
               "scope": (OUT / "html",), "stdout_path_keys": ("index_html",)},
    "export": {"driver": "pilot_final_export.py", "args": (),
               "scope": (STAGE_DIR,), "artifacts": (STAGE_DIR / "manifest.json",)},
    "install": {"driver": "pilot_final_install.py", "args": (), "touches_exit": True,
                "scope": (EX,),
                "artifacts": (EX / "install_report.json", EX / "records.jsonl", EX / "relations.jsonl",
                              EX / "evidence.jsonl", EX / "manifest.json")},
    # ---- PI §10 第 9–15 步：从出口出发的科学知识整理，全部只读出口、各写自己的目录
    "metadata": {"driver": "pilot_document_metadata.py", "args": (), "needs_documents": True,
                 "scope": (CHAIN / "metadata",),
                 "artifacts": (CHAIN / "metadata" / "metadata_manifest.json",),
                 "glob_artifacts": ((CHAIN / "metadata", "*_metadata.json"),),
                 "per_document_artifacts": ((CHAIN / "metadata", "{doc}_metadata.json"),)},
    "entities": {"driver": "pilot_entity_fusion.py", "args": (), "needs_documents": True,
                 "scope": (CHAIN / "entities",),
                 "artifacts": (CHAIN / "entities" / "fusion_manifest.json",
                               CHAIN / "entities" / "unified_entities.jsonl",
                               CHAIN / "entities" / "science_facts.jsonl")},
    "roles": {"driver": "pilot_role_source_correction.py", "args": (), "needs_documents": True,
              "scope": (CHAIN / "roles",),
              "artifacts": (CHAIN / "roles" / "role_manifest.json", CHAIN / "roles" / "record_roles.jsonl")},
    "epistemic": {"driver": "pilot_epistemic_knowledge.py", "args": (),
                  "scope": (CHAIN / "epistemic",),
                  "artifacts": (CHAIN / "epistemic" / "epistemic_manifest.json",
                                CHAIN / "epistemic" / "epistemic_knowledge.jsonl")},
    "revalidate": {"driver": "pilot_fact_revalidation.py", "args": (),
                   "scope": (REVAL_OUT,),
                   "artifacts": (REVAL_OUT / "revalidation_manifest.json",)},
    "single_doc": {"driver": "pilot_single_doc_export.py", "args": (),
                   "scope": (SINGLE_OUT,),
                   "artifacts": (SINGLE_OUT / "single_doc_manifest.json",),
                   "glob_artifacts": ((SINGLE_OUT, "**/*.xlsx"),),
                   "per_document_dirs": (SINGLE_OUT,)},
    "tables": {"driver": "pilot_final_tables.py", "args": (),
               "scope": (EX / "tables",), "artifacts": (EX / "tables" / "tables_manifest.json",),
               "glob_artifacts": ((EX / "tables", "*.xlsx"),)},
    "html": {"driver": "pilot_final_html.py", "args": (),
             "awaiting_human": ("浏览器证据",),
             "scope": (CHAIN / "html", CHAIN / "reports", CHAIN / "index.html", CHAIN / "html_manifest.json"),
             "artifacts": (CHAIN / "index.html", CHAIN / "html_manifest.json"),
             # 逐篇页面由出口文献决定，入口不再写死三篇文件名
             "glob_artifacts": ((CHAIN / "html", "*.html"),)},
    "audit_html": {"driver": "pilot_single_doc_audit_html.py", "args": (),
                   "scope": (CHAIN / "audit_html",),
                   "artifacts": (CHAIN / "audit_html" / "audit_html_manifest.json",),
                   "glob_artifacts": ((CHAIN / "audit_html", "*.html"),),
                   "per_document_artifacts": ((CHAIN / "audit_html", "{doc}.html"),)},
    "probe": {"driver": "pilot_evidence_quote_probe.py", "args": (), "stdout_json": ("stats", "rate", "inputs")},
}

# 各阶段的环境开关：链路根、出口根、IR 根三处一致，否则上游写临时根、下游读交付根。


def stage_environment(documents: list[str]) -> dict[str, str]:
    env = {
        "P5_CHAIN_DIR": str(CHAIN),
        "P5_FINAL_KNOWLEDGE_DIR": str(EX),
        "P5_PREPROCESSED_DIR": str(IR_ROOT),
        "P5_U12C_SOURCE_ROOT": str(IR_ROOT),
        "P5_T02_SOURCE_DIR": str(IR_ROOT),
        # U12b 评价台账是上一批冻结的只读输入，不随链路根搬家
        "P5_U12B_DIR": str(S026 / "reports" / "u12b_data"),
        # §10「优先复用已有抽取结果」：抽取/恢复的分块产物是上游输入，不是本阶段产物，
        # 因此即使链路根搬家也仍指向已验收的那一批；要换批次用 P5_EXTRACT_ROOT / P5_RECOVERY_ROOT 覆盖。
        "P5_EXTRACT_ROOT": os.environ.get("P5_EXTRACT_ROOT") or str(S026 / "llm_extractions"),
        "P5_RECOVERY_ROOT": os.environ.get("P5_RECOVERY_ROOT") or str(S026 / "auto_recovery"),
        "P5_ROUTE_PLAN_DIR": str(PILOT / "output_s025" / "route_plans"),
        "P5_IR_DIR": str(PILOT / "output" / "document_ir"),
        # epistemic 驱动自己的默认输出是 output_s026/epistemic；不跟着链路根搬家就会让重定向的批次
        # 写进已交付目录（入口的越界检测只能事后报红，历史树已被动过）。未重定向时与驱动默认同址。
        "P5_T05_OUT_DIR": os.environ.get("P5_T05_OUT_DIR") or str(CHAIN / "epistemic"),
    }
    if documents:
        env["P5_HTML_DOC_ORDER"] = ",".join(documents)
    # 对照基线跟着 P5_CHAIN_DIR 搬家会把「上一批台账」变成「本批自己的目录」（revalidate 因此拒绝：
    # 输出与基线同目录会写掉历史台账）。运营者点名基线时原样透传。
    for name in ("P5_BASELINE_DIR", "P5_T06_OUT_DIR", "P5_T07_OUT_DIR", "P5_T02_BASELINE_DIR",
                 "P5_T02_OUT_DIR", "P5_VERDICTS_PATH", "P5_T05_OUT_DIR"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    if os.environ.get("P5_REF_FACTS_DIR"):
        env["P5_REF_FACTS_DIR"] = os.environ["P5_REF_FACTS_DIR"]
    return env


def exit_documents() -> list[str]:
    """本轮文献集合＝出口 records.jsonl 里出现过的 document_id（出现顺序）。"""
    path = EX / "records.jsonl"
    if not path.exists():
        return []
    docs = list(dict.fromkeys(str(json.loads(l)["document_id"])
                              for l in path.read_text(encoding="utf-8").splitlines() if l.strip()))
    return docs


def sha(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stale_artifact(path: pathlib.Path, stage_started: float) -> bool:
    """产物在场不等于本批产出：阶段中途退出时，上一批的同名文件仍会被计入 artifacts。"""
    try:
        return path.stat().st_mtime < stage_started - 1.0
    except OSError:
        return True


def freshness(path: pathlib.Path, stage_started: float, prior_hash, run_started: float) -> tuple[bool, str]:
    """这个产物是本次跑出来的吗？返回 (是否陈旧, 判据)——判据进台账，只给布尔值没人复核得动。

    内容哈希相对本阶段起始快照有变化，是「本次写入」的直接证据，优先于 mtime：install 以保留源 mtime
    的方式复制同一轮 chain 刚产出的暂存文件，mtime 因此早于阶段起始，只比 mtime 会把真写入判成陈旧工件。
    哈希没变时 mtime 兜底：落在本次运行窗口内＝幂等重跑出相同字节；早于本次运行＝上一批留下的同名文件，
    仍判陈旧（闸门存在的理由，不能借修复放宽）。
    """
    try:
        current = sha(path)
    except OSError:
        return True, "artifact_absent"
    if prior_hash is not None and current != prior_hash:
        return False, "content_changed_in_stage"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return True, "artifact_absent"
    if mtime >= min(stage_started, run_started) - 1.0:
        return False, "mtime_inside_this_run"
    return True, "mtime_predates_this_run"


with tempfile.TemporaryDirectory() as _td:
    _now = time.time()
    _fresh = pathlib.Path(_td) / "fresh.json"
    _fresh.write_text("{}", encoding="utf-8")
    _old = pathlib.Path(_td) / "old.json"
    _old.write_text("{}", encoding="utf-8")
    os.utime(_old, (_now - 3600, _now - 3600))
    assert not stale_artifact(_fresh, _now), "新鲜度自检误报"
    assert stale_artifact(_old, _now), "新鲜度自检漏报"
    assert stale_artifact(pathlib.Path(_td) / "absent.json", _now), "新鲜度自检漏报缺失文件"
    # freshness 的两极：copy2 语义下「内容变了但 mtime 是上游的」必须判新鲜，
    # 「内容与上一批相同且早于本次运行」必须继续判陈旧，否则这次改动就是放宽闸门。
    _copied = pathlib.Path(_td) / "copied.json"
    _copied.write_text("{}", encoding="utf-8")
    os.utime(_copied, (_now - 7200, _now - 7200))
    assert not freshness(_copied, _now, "not-the-previous-bytes", _now - 3600)[0], "复制保留 mtime 仍被误判陈旧"
    assert freshness(_copied, _now, sha(_copied), _now - 3600)[0], "上一批陈旧工件漏网"
    assert freshness(pathlib.Path(_td) / "absent.json", _now, None, _now - 3600)[0], "新鲜度自检漏报缺失文件"


def snapshot() -> dict[str, str]:
    files = {}
    for root in SNAPSHOT_ROOTS:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if path.is_file():
                files[str(path)] = sha(path)
    return files


def in_scope(path: str, scope) -> bool:
    for item in scope:
        target = str(item)
        if path == target or path.startswith(target + os.sep) or path.startswith(target + "/"):
            return True
    return False


def parse_json_objects(text: str) -> dict:
    """Drivers may print several JSON blocks; merge every top-level object so expectations are checked against the
    whole transcript instead of the last line."""
    merged, buf, depth = {}, "", 0
    for ch in text:
        if ch == "{":
            depth += 1
        if depth:
            buf += ch
        if ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    merged.update(json.loads(buf))
                except json.JSONDecodeError:
                    pass
                buf = ""
    return merged


def tail(text: str, n: int = 2500) -> str:
    return text if len(text) <= n else "…" + text[-n:]


def credential_probe() -> dict:
    key = os.environ.get("LLM_API_KEY") or ""
    return {"env_name": "LLM_API_KEY", "present": bool(key), "length": len(key),
            "sha256_12": hashlib.sha256(key.encode()).hexdigest()[:12] if key else None,
            "value_printed": False, "value_on_command_line": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stages", default="tables,html",
                        help=f"逗号分隔，按流程顺序执行；可选：{','.join(ORDER)}（默认 tables,html）")
    parser.add_argument("--allow-llm", action="store_true", help="允许触达网关的阶段（preflight、extract）")
    parser.add_argument("--allow-exit-rewrite", action="store_true",
                        help="允许覆盖已存在的 final_knowledge 出口（默认拒绝）")
    parser.add_argument("--documents", help="文献集合覆盖（逗号分隔）；默认从出口 records.jsonl 派生")
    parser.add_argument("--allow-delivery-pages", action="store_true",
                        help="允许在临时出口链路下把页面写进交付 html/ 目录（默认拒绝）")
    parser.add_argument("--document-id", help="透传给 extract 阶段的文献过滤（逗号分隔）")
    parser.add_argument("--max-chunks", type=int, help="透传给 extract 阶段的分块上限")
    parser.add_argument("--resume-run-id", help="透传给 extract 阶段的续跑 run id")
    args = parser.parse_args()

    requested = [s.strip() for s in args.stages.split(",") if s.strip()]
    if not requested:
        raise SystemExit("--stages 不能为空。")
    if unknown := [s for s in requested if s not in STAGES]:
        raise SystemExit(f"未知阶段 {unknown}；可用：{', '.join(ORDER)}")
    if len(set(requested)) != len(requested):
        raise SystemExit(f"--stages 有重复项：{requested}")
    run_order = [s for s in ORDER if s in requested]

    if bad := step_integrity_problems():
        raise SystemExit(f"入口自身的步骤对账表不合格：{bad}")

    if [s for s in run_order if STAGES[s].get("llm")] and not args.allow_llm:
        raise SystemExit(f"阶段 {[s for s in run_order if STAGES[s].get('llm')]} 会触达网关/花费额度；"
                         f"确认后用 --allow-llm 重跑。")
    used_filters = [name for name, value in (("--document-id", args.document_id),
                                             ("--max-chunks", args.max_chunks),
                                             ("--resume-run-id", args.resume_run_id)) if value is not None]
    if used_filters and "extract" not in run_order:
        raise SystemExit(f"{used_filters} 只对 extract 阶段有意义，但本次未选 extract。")

    if any(STAGES[s].get("touches_exit") for s in run_order) and EX.exists() and not args.allow_exit_rewrite:
        raise SystemExit(f"阶段 {[s for s in run_order if STAGES[s].get('touches_exit')]} 会重写已存在的出口 "
                         f"{EX}。已交付出口默认受保护：复现请用 P5_FINAL_KNOWLEDGE_DIR 指到临时目录，"
                         f"确认覆盖再加 --allow-exit-rewrite。")
    redirected = EX.resolve() != CANON_EX.resolve()
    writes_delivery = (CHAIN.resolve() == S026.resolve())
    if redirected and writes_delivery and any(s in run_order for s in ("html", "audit_html")) \
            and not args.allow_delivery_pages:
        raise SystemExit(f"出口指向临时目录（{EX}）但 P5_CHAIN_DIR 仍是交付根（{CHAIN}）：页面会写进已交付的 "
                         f"output_s026/html/，让交付页面与已交付出口口径不一致。"
                         f"干跑请把 P5_CHAIN_DIR 一并指到临时根；确要覆盖交付页面再加 --allow-delivery-pages。")

    # 文献集合：命令行优先，否则从出口 records.jsonl 派生；两者都没有就要求先跑 install。
    documents = [d.strip() for d in args.documents.split(",") if d.strip()] if args.documents else exit_documents()
    documents_source = "--documents" if args.documents else f"{EX / 'records.jsonl'}"
    if not documents and any(STAGES[s].get("needs_documents") for s in run_order):
        raise SystemExit(f"阶段 {[s for s in run_order if STAGES[s].get('needs_documents')]} 需要文献集合，"
                         f"但 {documents_source} 里没有文献（出口未装机？）。"
                         f"可先跑 install，或用 --documents 点名。")

    run_started = time.time()
    initial = before = snapshot()
    records, ok = [], True
    for name in run_order:
        spec = STAGES[name]
        driver = TOOLS / spec["driver"]
        if not driver.exists():
            records.append({"stage": name, "driver": str(driver), "problems": [f"驱动缺失：{driver}"]})
            print(f"[{name}] FAIL 驱动缺失：{driver}", flush=True)
            ok = False
            break
        argv = [sys.executable, "-X", "utf8", str(driver), *spec["args"]]
        if spec.get("passthrough"):
            if args.document_id:
                argv += ["--document-id", args.document_id]
            if args.max_chunks is not None:
                argv += ["--max-chunks", str(args.max_chunks)]
            if args.resume_run_id:
                argv += ["--resume-run-id", args.resume_run_id]
        if spec.get("needs_documents"):
            argv += [spec["needs_documents"], ",".join(documents)] if isinstance(spec["needs_documents"], str) \
                else ["--documents", ",".join(documents)]
        started = time.time()
        env = {**os.environ, **stage_environment(documents)}
        proc = subprocess.run(argv, cwd=str(PILOT), capture_output=True, text=True, encoding="utf-8",
                              errors="replace", env=env)
        duration = round(time.time() - started, 1)
        merged = parse_json_objects(proc.stdout or "")

        problems = []
        if proc.returncode != 0:
            problems.append(f"退出码 {proc.returncode}")
        if missing := [k for k in spec.get("stdout_json", ()) if k not in merged]:
            problems.append(f"标准输出缺少字段 {missing}")
        artifacts = {}
        for path in spec.get("artifacts", ()):
            if path.exists():
                artifacts[str(path)] = sha(path)
            else:
                problems.append(f"产物缺失：{path}")
        try:
            for root, pattern in spec.get("glob_artifacts", ()):
                hits = sorted(root.glob(pattern)) if root.exists() else []
                if not hits:
                    problems.append(f"产物缺失：{root.name}/{pattern}")
                for hit in hits:
                    artifacts[str(hit)] = sha(hit)
            for root, pattern in spec.get("per_document_artifacts", ()):
                for doc in documents:
                    path = root / pattern.format(doc=doc)
                    if path.exists():
                        artifacts[str(path)] = sha(path)
                    else:
                        problems.append(f"逐篇产物缺失（{doc}）：{path}")
            for root in spec.get("per_document_dirs", ()):
                for doc in documents:
                    sub = pathlib.Path(root) / doc
                    files = sorted(p for p in sub.rglob("*") if p.is_file()) if sub.exists() else []
                    if not files:
                        problems.append(f"逐篇产物目录为空（{doc}）：{sub}")
                    for path in files:
                        artifacts[str(path)] = sha(path)
        except Exception as exc:                                   # noqa: BLE001  入口自身缺陷必须留台账
            problems.append(f"入口产物自检异常：{type(exc).__name__}: {exc}")
        if run_id := merged.get("run_id"):
            if run_dir := spec.get("run_manifest_dir"):
                run_manifest = run_dir / str(run_id) / "run_manifest.json"
                if run_manifest.exists():
                    artifacts[str(run_manifest)] = sha(run_manifest)
                else:
                    problems.append(f"run 清单缺失：{run_manifest}")
        for key in spec.get("stdout_path_keys", ()):
            value = str(merged.get(key) or "")
            if not value:
                problems.append(f"stdout.{key} 为空")
            elif pathlib.Path(value).exists():
                artifacts[value] = sha(pathlib.Path(value))
            else:
                problems.append(f"stdout.{key} 指向不存在的文件：{value}")
        stale, stale_basis = [], {}
        for path_str in artifacts:
            is_stale, basis = freshness(pathlib.Path(path_str), started, before.get(path_str), run_started)
            stale_basis[path_str] = basis
            if is_stale:
                stale.append(path_str)
        stale.sort()
        if stale:
            problems.append(f"产物在场但本次未重写（上一批陈旧工件冒充本批产出）："
                            + "; ".join(f"{p}｜{stale_basis[p]}" for p in stale[:4])
                            + ("…" if len(stale) > 4 else ""))
        # Compare against the state the previous stage left, so the manifest names the step that overstepped
        # rather than only reporting that the chain as a whole did.
        mid = snapshot()
        changed = sorted(p for p, h in before.items() if mid.get(p) != h)
        lost = sorted(p for p in before if p not in mid)
        added = sorted(set(mid) - set(before))
        scope = spec.get("scope", ())
        if over := [p for p in changed + added + lost if not in_scope(p, scope)]:
            problems.append(f"越界写入/删除 {len(over)} 个：{over[:8]}")
        # 闸门里有一类是「人在环」步骤（真实浏览器实测），干跑必然缺证据；保留 FAIL 但给出归类，
        # 免得把「等浏览器实测」和「数据缺陷」混成同一种红灯。判据取驱动自己报的闸门问题。
        awaiting = [p for p in (str(x) for x in (merged.get("problems") or ()))
                    if any(k in p for k in spec.get("awaiting_human", ()))]
        records.append({
            "stage": name, "driver": str(driver), "driver_sha256": sha(driver), "argv": argv,
            "env_passed": {k: v for k, v in stage_environment(documents).items()},
            "documents_used": documents,
            "returncode": proc.returncode, "duration_seconds": duration,
            "stdout_keys": sorted(merged),
            "run_summary": {k: merged[k] for k in ("run_id", "run_status", "gate", "records", "relations",
                                                   "llm_calls", "prompt_tokens", "completion_tokens") if k in merged},
            "artifacts": artifacts,
            "stale_artifacts": stale,
            "freshness_basis": stale_basis,
            "driver_problems": [str(x) for x in (merged.get("problems") or ())],
            "scope_writes": sorted(p for p in changed + added if in_scope(p, scope)),
            "stdout_tail": tail(json.dumps(merged, ensure_ascii=False, default=str) if merged
                                else (proc.stdout or ""), 1500),
            "stderr_tail": tail(proc.stderr or ""),
            "awaiting_human": awaiting,
            "problems": problems,
        })
        print(f"[{name}] rc={proc.returncode} {duration}s artifacts={len(artifacts)} "
              f"{'OK' if not problems else 'FAIL ' + json.dumps(problems, ensure_ascii=False)}", flush=True)
        before = mid
        if problems:
            ok = False
            records[-1]["terminal"] = True          # 链路在此停住，后续阶段未执行
            break

    after = snapshot()
    allowed_all = [item for name in run_order for item in STAGES[name].get("scope", ())]
    net = sorted({p for p, h in initial.items() if after.get(p) != h} | {p for p in initial if p not in after}
                 | {p for p in after if p not in initial})
    net_out = [p for p in net if not in_scope(p, allowed_all)]
    manifest = {
        "unit": "P5-S02.6-U12f/T09 统一自动化入口",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "requested_stages": requested, "run_order": run_order,
        "allow_llm": args.allow_llm, "allow_exit_rewrite": args.allow_exit_rewrite,
        "exit_directory_used": str(EX), "exit_is_canonical": not redirected,
        "chain_root_used": str(CHAIN), "ir_root_used": str(IR_ROOT),
        "documents": {"values": documents, "basis": documents_source,
                      "also_used_as": "P5_HTML_DOC_ORDER（页面阅读顺序）",
                      "source_declared_override": bool(args.documents)},
        "credential": credential_probe(),
        "environment": {"P5_PILOT_DIR": os.environ.get("P5_PILOT_DIR"),
                        "P5_U12C_STAGE": os.environ.get("P5_U12C_STAGE"),
                        "passed_to_stages": stage_environment(documents)},
        # PI §10 的十四步逐条对账：判定由本轮实际执行顺序算出，不是手写文案
        "step_coverage": step_status(run_order, records),
        "unavailable_steps": UNAVAILABLE,
        "support_stages": SUPPORT_STAGES,
        "stages": records,
        "snapshot_files": len(after),
        "net_files_touched": len(net),
        "net_out_of_scope_writes": net_out[:20],
        "skipped_stages": [s for s in run_order if s not in {r["stage"] for r in records}],
        "result": "PASS" if ok and not net_out else "FAIL",
    }
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(json.dumps({"result": manifest["result"], "run_order": run_order,
                      "steps": {k: v["verdict"] for k, v in manifest["step_coverage"].items()},
                      "per_stage": {r["stage"]: {"rc": r.get("returncode"), "s": r.get("duration_seconds"),
                                                 "artifacts": len(r.get("artifacts", {}))} for r in records},
                      "net_files_touched": len(net), "net_out_of_scope": net_out[:10],
                      "manifest": str(MANIFEST_PATH)}, ensure_ascii=False, indent=1))
    return 0 if manifest["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
