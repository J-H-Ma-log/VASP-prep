# -*- coding: utf-8 -*-
"""test_agent_service.py —— 网页智能体会话管理（假模型/假循环驱动）。

覆盖：start 的探活与单会话约束、事件增量轮询、停止协作、写入与
绝不覆盖、写盘只有一条路（循环层 yes_write=False 断言）。
"""

from __future__ import annotations

import json
import shutil
import sys
import threading
import time
import types
import unittest
import uuid
from pathlib import Path
from unittest import mock

from vasp_core import agent_service
from vasp_core import workspace as ws_mod
from vasp_core.agent import AgentError
from vasp_core.errors import FileConflict, PrepError
from vasp_core import config as config_mod

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fixtures import MOS2_POSCAR  # noqa: E402


class ServiceBase(unittest.TestCase):

    def setUp(self) -> None:
        tmp_root = ROOT / "tests" / "_tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp_root / f"asv_{uuid.uuid4().hex[:10]}"
        self.tmp.mkdir(parents=True, exist_ok=False)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

        self.src = self.tmp / "src"
        self.src.mkdir()
        (self.src / "POSCAR").write_text(MOS2_POSCAR, encoding="utf-8")
        (self.src / "INCAR").write_text("ENCUT = 400\n", encoding="utf-8")

        self.cfg = config_mod.load()
        # 会话层是模块级单例：每个测试都从"没有会话"开始
        self._patches = [
            mock.patch.object(agent_service, "_SESSION", None),
            mock.patch.object(agent_service, "ROOT", self.tmp),  # 写入落在测试目录里
            mock.patch.object(agent_service, "llm_probe",
                              lambda cfg: types.SimpleNamespace(
                                  available=True, reason="ok", models=["fake"])),
            # 暂存工作区也指进测试目录，别在真仓库根下留 .tmp_agent 残留
            mock.patch.object(ws_mod, "AGENTS_TMP", self.tmp / "agents_tmp"),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

        self.run_kwargs: list[dict] = []

    # -- 假循环 -------------------------------------------------------------

    def install_fake_loop(self, gen_factory):
        """把 agent_service.run_agent 换成假生成器工厂；记录调用参数。"""

        def fake_run_agent(**kwargs):
            self.run_kwargs.append(kwargs)
            return gen_factory(kwargs)

        p = mock.patch.object(agent_service, "run_agent", fake_run_agent)
        p.start()
        self.addCleanup(p.stop)

    def loop_edits_incar(self):
        """最简单的假循环：改暂存 INCAR → 两个工具事件 → final。"""

        def factory(kw):
            ws = kw["ctx"]["workspace"]

            def gen():
                (ws.dir / "INCAR").write_text("ENCUT = 520\n", encoding="utf-8")
                yield {"event": "tool_call", "turn": 1, "id": "c1",
                       "name": "edit_incar", "args": {"set": {"ENCUT": 520}}}
                yield {"event": "tool_result", "turn": 1, "id": "c1",
                       "name": "edit_incar", "ok": True, "result": {}, "error": None}
                yield {"event": "final", "text": "ENCUT 调到 520"}
            return gen()

        self.install_fake_loop(factory)

    def loop_waits_for_cancel(self):
        """一直让步的假循环：收到取消标志后按用户停止退出。"""

        def factory(kw):
            def gen():
                while not kw["cancel_check"]():
                    time.sleep(0.02)
                    yield {"event": "notice", "level": "warn", "message": "仍在运行"}
                raise AgentError("已按用户要求停止", exit_code=2)
            return gen()

        self.install_fake_loop(factory)

    # -- 轮询辅助 ------------------------------------------------------------

    def wait_state(self, states, timeout: float = 5.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            s = agent_service.status(after_seq=0)
            if s["state"] in states:
                return s
            time.sleep(0.05)
        s = agent_service.status(after_seq=0)
        raise AssertionError(f"等待状态 {states} 超时，实际 state={s['state']} "
                             f"error={s.get('error')}")


class TestStart(ServiceBase):

    def test_happy_path_to_pending_write(self):
        self.loop_edits_incar()
        s0 = agent_service.start(str(self.src), "把 ENCUT 调到 520", self.cfg)
        # start 返回时假循环可能已经跑完：running（还没抢到 CPU）或
        # pending_write（已经跑完）都是合法起点，只有 error 不合法
        self.assertIn(s0["state"], ("running", "pending_write"))
        s = self.wait_state({"pending_write"})
        self.assertEqual(s["final_text"], "ENCUT 调到 520")
        self.assertIn("INCAR", s["changed_files"])
        self.assertNotIn("POSCAR", s["changed_files"])
        kinds = [e["event"] for e in s["events"]]
        self.assertIn("tool_call", kinds)
        self.assertIn("final", kinds)
        self.assertIn("done", kinds)
        # 网页会话永远不让模型直接写盘
        self.assertFalse(self.run_kwargs[0]["yes_write"])

    def test_no_change_means_done(self):
        def factory(kw):
            def gen():
                yield {"event": "final", "text": "没改任何东西"}
            return gen()
        self.install_fake_loop(factory)
        agent_service.start(str(self.src), "只看看", self.cfg)
        s = self.wait_state({"done"})
        self.assertEqual(s["changed_files"], [])
        self.assertEqual(s["diffs"], {})

    def test_empty_task_rejected(self):
        with self.assertRaises(PrepError):
            agent_service.start(str(self.src), "   ", self.cfg)

    def test_model_offline_rejected(self):
        p = mock.patch.object(agent_service, "llm_probe",
                              lambda cfg: types.SimpleNamespace(
                                  available=False, reason="连接超时", models=[]))
        p.start()
        self.addCleanup(p.stop)
        with self.assertRaises(PrepError) as cm:
            agent_service.start(str(self.src), "任务", self.cfg)
        self.assertIn("模型不可用", str(cm.exception))

    def test_missing_poscar_rejected(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        with self.assertRaises(PrepError) as cm:
            agent_service.start(str(empty), "任务", self.cfg)
        self.assertIn("暂存工作区", str(cm.exception))

    def test_second_start_while_running_rejected(self):
        self.loop_waits_for_cancel()
        agent_service.start(str(self.src), "长任务", self.cfg)
        with self.assertRaises(PrepError) as cm:
            agent_service.start(str(self.src), "另一个任务", self.cfg)
        self.assertIn("已有智能体会话在运行", str(cm.exception))
        # 收尾：停掉这个会话，别把运行中的线程带进下一个测试
        agent_service.stop(None)
        self.wait_state({"stopped"})


class TestStatus(ServiceBase):

    def test_no_session(self):
        with self.assertRaises(PrepError) as cm:
            agent_service.status()
        self.assertIn("还没有智能体会话", str(cm.exception))

    def test_incremental_events(self):
        self.loop_edits_incar()
        agent_service.start(str(self.src), "任务", self.cfg)
        self.wait_state({"pending_write"})
        first = agent_service.status(after_seq=0)
        self.assertTrue(first["events"])
        last_seq = first["last_seq"]
        again = agent_service.status(after_seq=last_seq)
        self.assertEqual(again["events"], [])
        self.assertEqual(again["last_seq"], last_seq)
        # diff 只给有变化的文件
        self.assertIn("INCAR", again["diffs"])

    def test_stale_session_id_rejected(self):
        self.loop_edits_incar()
        s0 = agent_service.start(str(self.src), "任务", self.cfg)
        self.wait_state({"pending_write"})
        with self.assertRaises(PrepError):
            agent_service.status(session_id=s0["session_id"] + "xx")


class TestStop(ServiceBase):

    def test_stop_running_session(self):
        self.loop_waits_for_cancel()
        s0 = agent_service.start(str(self.src), "长任务", self.cfg)
        out = agent_service.stop(s0["session_id"])
        self.assertEqual(out["state"], "stopping")
        s = self.wait_state({"stopped"})
        self.assertIn("已按用户要求停止", s["error"])
        # stop 一个已结束的会话：返回当前状态，不报错
        out2 = agent_service.stop(s0["session_id"])
        self.assertEqual(out2["state"], "stopped")

    def test_stop_without_session(self):
        with self.assertRaises(PrepError):
            agent_service.stop(None)


class TestWrite(ServiceBase):

    def test_write_after_finish(self):
        self.loop_edits_incar()
        s0 = agent_service.start(str(self.src), "任务", self.cfg)
        self.wait_state({"pending_write"})
        out = agent_service.write(s0["session_id"], "agent_out1", self.cfg)
        out_dir = Path(out["out_dir"])
        names = {p.name for p in out_dir.iterdir()}
        self.assertEqual(names, {"POSCAR", "INCAR", "agent_report.md"})
        self.assertIn("ENCUT = 520", (out_dir / "INCAR").read_text(encoding="utf-8"))
        report = (out_dir / "agent_report.md").read_text(encoding="utf-8")
        self.assertIn("任务", report)
        s = agent_service.status()
        # v4.5.0：写入不再终结会话——状态回到 done，可继续 resume
        self.assertEqual(s["state"], "done")
        self.assertEqual(len(s["written_dirs"]), 1)
        self.assertEqual(s["written_dirs"][0]["out_dir"], str(out_dir))
        self.assertTrue(any(e["event"] == "written" for e in s["events"]))

    def test_write_twice_two_results(self):
        """v4.5.0 多结果：写入后可再写（换输出名），written_dirs 累积两条。"""
        self.loop_edits_incar()
        s0 = agent_service.start(str(self.src), "任务", self.cfg)
        self.wait_state({"pending_write"})
        out1 = agent_service.write(s0["session_id"], "agent_out2", self.cfg)
        # 直接再写第二个结果（不必 resume：暂存副本未变，允许同构型落两个目录）
        out2 = agent_service.write(s0["session_id"], "agent_out2b", self.cfg)
        self.assertNotEqual(out1["out_dir"], out2["out_dir"])
        s = agent_service.status()
        self.assertEqual(s["state"], "done")
        self.assertEqual(len(s["written_dirs"]), 2)
        self.assertEqual(
            {d["out_dir"] for d in s["written_dirs"]},
            {out1["out_dir"], out2["out_dir"]})

    def test_write_conflicting_dir_gets_suffix(self):
        """v6.1.1：同名目录不再报错，自动加 _2（网页承诺的行为），绝不覆盖。"""
        self.loop_edits_incar()
        s0 = agent_service.start(str(self.src), "任务", self.cfg)
        self.wait_state({"pending_write"})
        existing = self.tmp / self.cfg.paths.default_output / "agent_out3"
        existing.mkdir(parents=True)
        out = agent_service.write(s0["session_id"], "agent_out3", self.cfg)
        self.assertEqual(Path(out["out_dir"]).name, "agent_out3_2")
        # 旧目录原样保留（没被塞进任何文件）
        self.assertEqual(list(existing.iterdir()), [])
        self.assertTrue((Path(out["out_dir"]) / "POSCAR").exists())

    def test_write_empty_name_uses_source_dir_out(self):
        """留空 = 源目录名_out（v6.1.1 兑现网页提示）。"""
        self.loop_edits_incar()
        s0 = agent_service.start(str(self.src), "任务", self.cfg)
        self.wait_state({"pending_write"})
        out = agent_service.write(s0["session_id"], "", self.cfg)
        self.assertEqual(Path(out["out_dir"]).name, self.src.name + "_out")
        self.assertTrue((Path(out["out_dir"]) / "POSCAR").exists())
        # 再写一次：自动变成 _2
        out2 = agent_service.write(s0["session_id"], "", self.cfg)
        self.assertEqual(Path(out2["out_dir"]).name, self.src.name + "_out_2")

    def test_write_while_running_rejected(self):
        self.loop_waits_for_cancel()
        s0 = agent_service.start(str(self.src), "长任务", self.cfg)
        with self.assertRaises(PrepError) as cm:
            agent_service.write(s0["session_id"], "agent_out4", self.cfg)
        self.assertIn("会话还在运行", str(cm.exception))
        agent_service.stop(s0["session_id"])
        self.wait_state({"stopped"})

    def test_write_empty_name_rejected(self):
        self.loop_edits_incar()
        s0 = agent_service.start(str(self.src), "任务", self.cfg)
        self.wait_state({"pending_write"})
        with self.assertRaises(PrepError):
            agent_service.write(s0["session_id"], "///", self.cfg)


class TestLoopError(ServiceBase):

    def test_generator_crash_becomes_error_state(self):
        def factory(kw):
            def gen():
                raise RuntimeError("boom")
            return gen()
        self.install_fake_loop(factory)
        agent_service.start(str(self.src), "任务", self.cfg)
        s = self.wait_state({"error"})
        self.assertIn("boom", s["error"])
        self.assertTrue(any(e["event"] == "error" for e in s["events"]))


if __name__ == "__main__":
    unittest.main()
