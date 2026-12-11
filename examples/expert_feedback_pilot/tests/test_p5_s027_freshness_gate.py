"""P5-S02.7: 新鲜度闸门在「保留源 mtime 的复制」上误报，但不得因此放过上一批的陈旧工件。

真实批次上的现象：install 阶段明明写出了本批三篇 177 条记录，入口却报
「产物在场但本次未重写（上一批陈旧工件冒充本批产出）」。根因是判据只比 mtime，而 install 以
copy2 语义复制（保留被复制文件的 mtime），被复制的暂存文件由同一轮 chain 的上游阶段刚写好，
mtime 因此早于 install 阶段起始。

内容哈希相对阶段起始快照有变化，才是「本次写入」的直接证据；mtime 只在该证据缺席时作兜底。
测试同时钉住反例——与上一批字节相同且 mtime 早于本次运行的文件必须仍然判陈旧，
否则这次修复就变成了放宽闸门。
"""

from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import time
import unittest

TOOLS = pathlib.Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))


class FreshnessGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pilot_final_workflow as workflow
        cls.freshness = staticmethod(workflow.freshness)
        cls.sha = staticmethod(workflow.sha)
        cls.stale_only_mtime = staticmethod(workflow.stale_artifact)

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self._td.name)
        # 一次运行（chain run）的参考时刻：run_start < stage_start，中间隔着上游阶段。
        self.run_start = time.time() - 120.0
        self.stage_start = time.time() - 30.0

    def tearDown(self):
        self._td.cleanup()

    def make(self, name, text, mtime):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        os.utime(path, (mtime, mtime))
        return path

    def test_content_change_beats_preserved_mtime(self):
        # install 的复制：内容是本次写的（与阶段起始快照不同），mtime 是上游暂存文件的。
        path = self.make("records.jsonl", "doc-9\n", self.stage_start - 20.0)
        is_stale, basis = self.freshness(path, self.stage_start, "different-previous-batch", self.run_start)
        self.assertFalse(is_stale, "本阶段改写了内容却被判陈旧，就是这次误报的形态")
        self.assertEqual(basis, "content_changed_in_stage")

    def test_mtime_only_rule_is_the_defect(self):
        # 钉住根因：同一个文件，只比 mtime 的旧判据判陈旧，新判据判新鲜——两者必须给出不同答案，
        # 否则说明新判据没真的接入内容证据。
        path = self.make("records.jsonl", "doc-9\n", self.stage_start - 20.0)
        self.assertTrue(self.stale_only_mtime(path, self.stage_start))
        self.assertFalse(self.freshness(path, self.stage_start, "different-previous-batch", self.run_start)[0])

    def test_same_bytes_left_by_previous_batch_is_still_stale(self):
        # 闸门存在的理由：上一批的同名文件，内容没变、mtime 早于本次运行，必须继续报红。
        path = self.make("records.jsonl", "old\n", self.run_start - 3600.0)
        digest = self.sha(path)
        is_stale, basis = self.freshness(path, self.stage_start, digest, self.run_start)
        self.assertTrue(is_stale, "内容未变且早于本次运行的工件被判新鲜＝闸门被放宽")
        self.assertEqual(basis, "mtime_predates_this_run")

    def test_same_bytes_rewritten_inside_this_run_is_fresh(self):
        # 幂等重跑同一批会产出完全相同的字节：mtime 落在本次运行窗口内即本次写入。
        path = self.make("records.jsonl", "same\n", self.run_start + 1.0)
        digest = self.sha(path)
        is_stale, basis = self.freshness(path, self.stage_start, digest, self.run_start)
        self.assertFalse(is_stale)
        self.assertEqual(basis, "mtime_inside_this_run")

    def test_missing_file_is_stale(self):
        is_stale, basis = self.freshness(self.dir / "absent.json", self.stage_start, "whatever", self.run_start)
        self.assertTrue(is_stale)
        self.assertEqual(basis, "artifact_absent")

    def test_new_path_with_pre_run_mtime_is_stale(self):
        # 阶段前不存在、mtime 却早于本次运行：文件是别处搬来的，不是本阶段算出来的。
        path = self.make("relations.jsonl", "imported\n", self.run_start - 600.0)
        is_stale, basis = self.freshness(path, self.stage_start, None, self.run_start)
        self.assertTrue(is_stale)
        self.assertEqual(basis, "mtime_predates_this_run")

    def test_new_path_created_by_this_stage_is_fresh(self):
        path = self.make("relations.jsonl", "fresh\n", self.stage_start + 1.0)
        self.assertFalse(self.freshness(path, self.stage_start, None, self.run_start)[0])

    def test_tolerance_edge_of_run_window(self):
        # 与旧判据同样保留 1 秒抖动容差，避免边界上把刚写的文件判成陈旧。
        path = self.make("near.jsonl", "near\n", self.run_start - 0.5)
        self.assertFalse(self.freshness(path, self.stage_start, self.sha(path), self.run_start)[0])

    def test_basis_is_always_reported(self):
        # 台账要能说明凭什么判的，只有布尔值时没人复核得动。
        path = self.make("x.jsonl", "x\n", self.stage_start + 1.0)
        self.assertTrue(self.freshness(path, self.stage_start, "other", self.run_start)[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
