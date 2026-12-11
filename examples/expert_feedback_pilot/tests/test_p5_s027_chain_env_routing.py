"""P5-S02.7: 入口把链路根搬家时，epistemic 阶段的输出目录必须跟着搬家。

现象：入口给 epistemic 阶段声明的写入范围是 <链路根>/epistemic，但 stage_environment 只在操作者点名
P5_T05_OUT_DIR 时才透传；驱动自身的默认值是 output_s026/epistemic。于是把 P5_CHAIN_DIR 指到临时根之后，
驱动会把台账写进已交付的 S02.6 目录，而入口的越界检测只能在写完之后再报红——历史树已经被动过。
其余有输出开关的阶段（T06/T07/T02）都已随链路根搬家，这里是漏了一个。
"""

from __future__ import annotations

import contextlib
import importlib
import os
import pathlib
import sys
import unittest

PILOT = pathlib.Path(__file__).resolve().parents[1]
TOOLS = PILOT / "tools"
sys.path.insert(0, str(TOOLS))

MANAGED = ("P5_PILOT_DIR", "P5_CHAIN_DIR", "P5_FINAL_KNOWLEDGE_DIR", "P5_U12C_STAGE",
           "P5_T05_OUT_DIR", "P5_T06_OUT_DIR", "P5_T07_OUT_DIR", "P5_T02_OUT_DIR",
           "P5_T02_BASELINE_DIR", "P5_BASELINE_DIR", "P5_VERDICTS_PATH", "P5_U12C_SOURCE_ROOT")


@contextlib.contextmanager
def env_case(**overrides):
    """在指定环境变量下重载入口模块并交还控制权：stage_environment 读的是实时环境，还原必须晚于调用。"""
    saved = {k: os.environ.get(k) for k in MANAGED}
    try:
        for key in MANAGED:
            os.environ.pop(key, None)
        os.environ.update({k: str(v) for k, v in overrides.items()})
        import pilot_final_workflow as workflow
        yield importlib.reload(workflow)
    finally:
        for key, value in saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value


class EpistemicOutputRoutingTests(unittest.TestCase):
    def test_epistemic_output_follows_redirected_chain_root(self):
        chain = pathlib.Path(os.environ.get("TEMP") or "/tmp") / "p5_chain_routing_case"
        with env_case(P5_CHAIN_DIR=chain) as wf:
            env = wf.stage_environment(["DOC009"])
        self.assertEqual(env.get("P5_T05_OUT_DIR"), str(chain / "epistemic"),
                         "链路根搬家后 epistemic 仍会写驱动默认目录")

    def test_declared_scope_matches_the_environment_that_is_passed(self):
        chain = pathlib.Path(os.environ.get("TEMP") or "/tmp") / "p5_chain_routing_case"
        with env_case(P5_CHAIN_DIR=chain) as wf:
            env = wf.stage_environment(["DOC009"])
            scope = [str(x) for x in wf.STAGES["epistemic"]["scope"]]
        self.assertIn(env["P5_T05_OUT_DIR"], scope,
                      "入口声明的写入范围与驱动实际被指到的目录不一致")

    def test_default_chain_keeps_the_delivered_location(self):
        # 阳性对照的反面：不改默认行为——交付批仍写 output_s026/epistemic。
        with env_case() as wf:
            env = wf.stage_environment(["DOC009"])
        self.assertEqual(pathlib.Path(env["P5_T05_OUT_DIR"]),
                         (PILOT / "output_s026" / "epistemic").resolve())

    def test_operator_named_directory_is_not_overridden(self):
        named = PILOT / "output_s027" / "epistemic"
        chain = pathlib.Path(os.environ.get("TEMP") or "/tmp") / "p5_chain_routing_case"
        with env_case(P5_CHAIN_DIR=chain, P5_T05_OUT_DIR=named) as wf:
            env = wf.stage_environment(["DOC009"])
        self.assertEqual(env["P5_T05_OUT_DIR"], str(named))


if __name__ == "__main__":
    unittest.main(verbosity=2)
