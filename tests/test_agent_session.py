# -*- coding: utf-8 -*-
"""test_agent_session.py —— run_agent 事件循环（假模型驱动，不联网）。

覆盖：tools 模式完整回合、role:tool 回放、JSON 动作协议降级、
连续坏 JSON 停止、写盘闸（网页会话没有 yes_write）、取消、run_once 包装。
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

from vasp_core import agent
from vasp_core.agent import AgentError, run_agent, run_once
from vasp_core.workspace import AGENTS_TMP, create

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fixtures import MOS2_POSCAR  # noqa: E402


def _msg(content=None, calls=None):
    out = {"role": "assistant", "content": content or ""}
    if calls:
        out["tool_calls"] = [{"id": cid,
                              "type": "function",
                              "function": {"name": name,
                                           "arguments": json.dumps(args, ensure_ascii=False)}}
                             for cid, name, args in calls]
    return out


class AgentBase(unittest.TestCase):
    """暂存工作区 + 事件收集的公共底座。"""

    def setUp(self) -> None:
        tmp_root = ROOT / "tests" / "_tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp_root / f"ags_{uuid.uuid4().hex[:10]}"
        self.tmp.mkdir(parents=True, exist_ok=False)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

        self.src = self.tmp / "src"
        self.src.mkdir()
        (self.src / "POSCAR").write_text(MOS2_POSCAR, encoding="utf-8")
        (self.src / "INCAR").write_text("ENCUT = 400\n", encoding="utf-8")

        self.sid = f"t{uuid.uuid4().hex[:8]}"
        self.addCleanup(lambda: shutil.rmtree(AGENTS_TMP / self.sid, ignore_errors=True))
        self.ws = create(self.src, self.sid)
        self.ctx = {"workspace": self.ws, "meta": {"task": "测试", "model": "fake"}}

    def drive(self, script, *, yes_write=True, max_turns=8, cancel_check=None, **kw):
        # 注意：不能叫 run——unittest.TestCase.run(result) 是框架的执行入口，
        # 覆盖它会让测试执行器把 result 当脚本传进来。
        calls = []

        def fake_call_model(*, base_url, api_key, model, messages, tools, timeout):
            calls.append({"n_messages": len(messages),
                          "tools": tools,
                          "roles": [m["role"] for m in messages],
                          "messages": [dict(m) for m in messages]})
            item = script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        events = []
        buf = io.StringIO()
        with mock.patch.object(agent, "call_model", fake_call_model):
            with contextlib.redirect_stdout(buf):
                for ev in run_agent(base_url="http://fake", api_key=None,
                                    model="fake", task="任务", max_turns=max_turns,
                                    yes_write=yes_write, timeout=5.0,
                                    ctx=self.ctx, cancel_check=cancel_check, **kw):
                    events.append(ev)
        self.assertFalse(script, "假模型的脚本没被用完：循环提前退出？")
        return events, calls

    def assert_finished(self, events):
        self.assertEqual(events[-1]["event"], "final")


class TestToolsMode(AgentBase):

    def test_full_turn_sequence(self):
        script = [
            _msg("先看一下结构。", calls=[("c1", "read_file", {"name": "POSCAR"})]),
            _msg("调 ENCUT。", calls=[("c2", "edit_incar", {"set": {"ENCUT": 520}})]),
            _msg("改好了，ENCUT 已从 400 调到 520。"),
        ]
        events, calls = self.drive(script)
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds[0], "turn_start")
        self.assertEqual(kinds.count("tool_call"), 2)
        self.assertEqual(kinds.count("tool_result"), 2)
        self.assert_finished(events)
        # 写盘闸没有拦暂存工具
        self.assertIn("ENCUT = 520", self.ws.read_text("INCAR"))
        # role:tool 回放：第二轮请求里应有一条 role=tool
        self.assertIn("tool", calls[1]["roles"])
        # tools 模式的请求带 OpenAI 工具清单（每个 spec 都有 function 字段）
        self.assertTrue(calls[0]["tools"])
        self.assertTrue(all("function" in t for t in calls[0]["tools"]))

    def test_plain_text_in_tools_mode_is_final(self):
        # tools 模式下没有 tool_calls 的普通文本 = 最终答复（不当作坏 JSON）
        script = [
            _msg("这个任务不需要任何工具，结论是 A。"),
        ]
        events, _ = self.drive(script)
        self.assertEqual(events[-1]["event"], "final")
        self.assertIn("结论是 A", events[-1]["text"])

    def test_tool_invalid_args_recorded_as_error(self):
        # max_chars=1 低于 schema 下限 200：工具结果应为 ok=False 的结构化错误
        script = [
            _msg(None, calls=[("c1", "read_file", {"name": "POSCAR", "max_chars": 1})]),
            _msg("参数错了，我重试。", calls=[("c2", "read_file",
                                              {"name": "POSCAR", "max_chars": 200})]),
            _msg("读到了。"),
        ]
        events, _ = self.drive(script)
        trs = [e for e in events if e["event"] == "tool_result"]
        self.assertFalse(trs[0]["ok"])
        # max_chars=1 低于 schema 下限：dispatch 的 schema 层先拦（invalid-range）
        self.assertEqual((trs[0]["error"] or {}).get("code"), "invalid-range")
        self.assertTrue(trs[1]["ok"])

    def test_model_text_events_carry_tool_calls(self):
        script = [
            _msg("先读文件。", calls=[("c1", "read_file", {"name": "INCAR"})]),
            _msg("完成。"),
        ]
        events, _ = self.drive(script)
        mt = [e for e in events if e["event"] == "model_text"]
        self.assertEqual(len(mt[0]["tool_calls"]), 1)
        self.assertEqual(mt[0]["tool_calls"][0]["name"], "read_file")


class TestWriteGate(AgentBase):
    """网页会话（yes_write=False）：commit_job/write_inputs 必须被拦。"""

    def test_commit_job_blocked_without_yes_write(self):
        script = [
            _msg(None, calls=[("c1", "commit_job",
                               {"out_dir": str(self.tmp / "out"), "confirm": True})]),
            _msg("我尝试提交被拦下了。"),
        ]
        events, _ = self.drive(script, yes_write=False)
        tr = [e for e in events if e["event"] == "tool_result"][0]
        self.assertFalse(tr["ok"])
        self.assertEqual((tr["error"] or {}).get("code"), "write-not-confirmed")
        self.assertFalse((self.tmp / "out").exists())

    def test_staging_tools_allowed_without_yes_write(self):
        # 暂存写不算写用户磁盘：网页会话也放行
        script = [
            _msg(None, calls=[("c1", "edit_incar", {"set": {"ENCUT": 520}})]),
            _msg("已改在暂存。"),
        ]
        events, _ = self.drive(script, yes_write=False)
        tr = [e for e in events if e["event"] == "tool_result"][0]
        self.assertTrue(tr["ok"])
        self.assertIn("ENCUT = 520", self.ws.read_text("INCAR"))


class TestJsonFallback(AgentBase):

    def test_http_error_falls_back_to_json_protocol(self):
        boom = AgentError("模型请求失败：HTTP 400（端点不支持 tools）",
                          exit_code=agent.EXIT_MODEL)
        script = [
            boom,  # 第一次：带 tools 的请求直接 4xx
            _msg('{"action": "edit_incar", "args": {"set": {"ENCUT": 520}}}'),
            _msg('{"final": "已把 ENCUT 调到 520"}'),
        ]
        events, calls = self.drive(script)
        fb = [e for e in events if e["event"] == "mode_fallback"]
        self.assertEqual(len(fb), 1)
        self.assertIn("JSON", fb[0]["reason"])
        self.assert_finished(events)
        self.assertIn("ENCUT = 520", self.ws.read_text("INCAR"))
        # 降级后的请求不再带 tools
        self.assertIsNone(calls[1]["tools"])

    def test_non_http_error_not_swallowed(self):
        # 连接失败（非 HTTP 4xx）：不该触发降级，直接抛
        script = [AgentError("模型请求失败：连接被拒绝", exit_code=agent.EXIT_MODEL)]
        calls = []

        def fake_call_model(**kw):
            calls.append(1)
            item = script.pop(0)
            raise item

        buf = io.StringIO()
        with mock.patch.object(agent, "call_model", fake_call_model):
            with contextlib.redirect_stdout(buf):
                with self.assertRaises(AgentError):
                    list(run_agent(base_url="x", api_key=None, model="m",
                                   task="t", max_turns=4, yes_write=True,
                                   timeout=1.0, ctx=self.ctx))
        self.assertEqual(len(calls), 1)

    def test_bad_json_twice_stops(self):
        # 必须先降级到 JSON 模式：tools 模式里普通文本会被当最终答复
        boom = AgentError("模型请求失败：HTTP 400", exit_code=agent.EXIT_MODEL)
        script = [
            boom,
            _msg("我不是 JSON"),
            _msg("我还是不是 JSON"),
        ]
        with self.assertRaises(AgentError) as cm:
            self.drive(script)
        self.assertIn("连续 2 次", str(cm.exception))

    def test_fallback_rewrites_system_prompt(self):
        boom = AgentError("模型请求失败：HTTP 400", exit_code=agent.EXIT_MODEL)
        script = [
            boom,
            _msg('{"final": "完成"}'),
        ]
        _events, calls = self.drive(script)
        # 降级后的 system 提示词换成 JSON 动作协议
        self.assertIn("只输出一个 JSON 对象", calls[1]["messages"][0]["content"])


class TestEmptyResponse(AgentBase):
    """空响应容错：先提醒重试，连续 3 次带诊断停止（v4.4.1）。"""

    def test_empty_retried_then_final(self):
        script = [
            _msg(None),                 # 空响应 1
            _msg(None),                 # 空响应 2
            _msg("已经改好，ENCUT 调到 520。"),
        ]
        events, calls = self.drive(script)
        notices = [e for e in events if e["event"] == "notice"]
        self.assertEqual(len(notices), 2)
        self.assertIn("空响应", notices[0]["message"])
        self.assert_finished(events)
        # 重试时给模型追加了一条提醒 user 消息
        self.assertIn("你的上一条回复是空的", calls[1]["messages"][-1]["content"])

    def test_empty_three_times_stops_with_diagnosis(self):
        script = [_msg(None), _msg(None), _msg(None)]
        events = []
        with mock.patch.object(agent, "call_model",
                               side_effect=lambda **kw: script.pop(0)):
            with self.assertRaises(AgentError) as cm:
                for ev in run_agent(base_url="http://127.0.0.1:11434/v1",
                                    api_key=None, model="fake", task="任务",
                                    max_turns=8, yes_write=True, timeout=5.0,
                                    ctx=self.ctx):
                    events.append(ev)
        msg = str(cm.exception)
        self.assertIn("连续 3 次返回空响应", msg)
        self.assertIn("OLLAMA_CONTEXT_LENGTH", msg)  # 11434 端口 → Ollama 提示
        self.assertFalse(script, "诊断应在第 3 次空响应时触发（脚本应恰好用完）")

    def test_reasoning_field_stripped_on_replay(self):
        # Ollama 思考模型会把 reasoning 放进消息：回放时必须剥掉
        first = _msg("看一下。", calls=[("c1", "read_file", {"name": "POSCAR"})])
        first["reasoning"] = "先读 POSCAR 再决定"
        script = [first, _msg("完成。")]
        _events, calls = self.drive(script)
        assistant = [m for m in calls[1]["messages"] if m["role"] == "assistant"]
        self.assertTrue(assistant)
        for m in assistant:
            self.assertNotIn("reasoning", m)

    def test_tool_result_truncated(self):
        # _cap_result_json 单元断言：超长截中间、缺口数值有标注、不超长原样
        capped = agent._cap_result_json("x" * 8000)
        self.assertIn("[工具结果过长，已省略中间 2600 字符]", capped)
        self.assertLess(len(capped), agent._RESULT_MAX_CHARS + 100)
        self.assertEqual(agent._cap_result_json("z" * 100), "z" * 100)

    def test_truncated_result_reaches_model(self):
        # 端到端：阈值调低后，回放给模型的 tool 消息确实带截断标记
        (self.ws.dir / "INCAR").write_text("SYSTEM = big\n" + "# pad\n" * 1200,
                                           encoding="utf-8")
        recorded = {}

        def fake_call(**kw):
            recorded.setdefault("n", []).append([dict(m) for m in kw["messages"]])
            if len(recorded["n"]) == 1:
                return _msg(None, calls=[("c1", "read_file", {"name": "INCAR"})])
            return _msg("读完了。")

        with mock.patch.object(agent, "call_model", side_effect=fake_call), \
             mock.patch.object(agent, "_RESULT_MAX_CHARS", 500), \
             contextlib.redirect_stdout(io.StringIO()):
            list(run_agent(base_url="http://fake", api_key=None, model="fake",
                           task="任务", max_turns=8, yes_write=True,
                           timeout=5.0, ctx=self.ctx))
        tool_msg = [m for m in recorded["n"][1] if m["role"] == "tool"][0]
        self.assertIn("[工具结果过长", tool_msg["content"])


class TestFinalViaJson(AgentBase):

    def test_json_final(self):
        script = [
            _msg('{"final": "任务完成，共 1 处改动"}'),
        ]
        events, _ = self.drive(script)
        self.assertEqual(events[-1]["text"], "任务完成，共 1 处改动")

    def test_json_with_fence_and_chatter(self):
        script = [
            _msg('好的，我来处理：\n```json\n{"action": "read_file",'
                 ' "args": {"name": "POSCAR"}}\n```\n马上开始。'),
            _msg('{"final": "读完了"}'),
        ]
        events, _ = self.drive(script)
        tc = [e for e in events if e["event"] == "tool_call"]
        self.assertEqual(tc[0]["name"], "read_file")
        self.assert_finished(events)


class TestCancelAndWrapper(AgentBase):

    def test_cancel_check_stops(self):
        script = [_msg("任何输出")]  # 不会被用到
        with self.assertRaises(AgentError) as cm:
            self.drive(script, cancel_check=lambda: True)
        self.assertIn("停止", str(cm.exception))

    def test_run_once_returns_final_text(self):
        script = [
            _msg(None, calls=[("c1", "read_file", {"name": "INCAR"})]),
            _msg("INCAR 里 ENCUT = 400。"),
        ]
        calls = []

        def fake_call_model(*, base_url, api_key, model, messages, tools, timeout):
            calls.append(1)
            item = script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        from vasp_core.agent import TraceWriter
        trace = TraceWriter(self.ws.dir / "tw.jsonl")
        self.addCleanup(trace.close)  # 不关会留 ResourceWarning 与泄漏句柄
        buf = io.StringIO()
        with mock.patch.object(agent, "call_model", fake_call_model):
            with contextlib.redirect_stdout(buf):
                text = run_once(base_url="x", api_key=None, model="m", task="读 INCAR",
                                max_turns=4, yes_write=True, timeout=1.0,
                                trace=trace, ctx=self.ctx)
        self.assertEqual(text, "INCAR 里 ENCUT = 400。")

    def test_max_turns_out_of_range(self):
        with self.assertRaises(AgentError):
            list(run_agent(base_url="x", api_key=None, model="m", task="t",
                           max_turns=0, yes_write=True, timeout=1.0, ctx=self.ctx))


class TestExtractAction(AgentBase):

    def test_plain(self):
        self.assertEqual(agent._extract_action('{"action": "a", "args": {}}'),
                         {"action": "a", "args": {}})

    def test_fenced(self):
        self.assertEqual(agent._extract_action('```json\n{"final": "x"}\n```'),
                         {"final": "x"})

    def test_prefixed_chatter(self):
        self.assertEqual(agent._extract_action('先想想：{"final": "y"} 好的'),
                         {"final": "y"})

    def test_brace_inside_string(self):
        self.assertEqual(agent._extract_action('{"final": "这里有 } 括号"}'),
                         {"final": "这里有 } 括号"})

    def test_garbage(self):
        self.assertIsNone(agent._extract_action("完全没有 JSON"))
        self.assertIsNone(agent._extract_action('{"action": broken'))
        self.assertIsNone(agent._extract_action(""))


class TestContextBudget(AgentBase):
    """上下文预算：超限压缩 + 摘要注入 + 丢全文入记忆库（v4.5.0）。

    预算下限是 1000 字符，keep_recent 下限是 2，且要 3 个 assistant 块才能找到
    压缩边界——所以脚本都是"大结果 + 两个小结果"，第四轮请求前触发压缩。
    """

    def _big_incar(self):
        (self.ws.dir / "INCAR").write_text(
            "ENCUT = 500\n" + "# " + "x" * 1400 + "\n", encoding="utf-8")

    def test_compaction_notice_and_summary(self):
        self._big_incar()
        script = [
            _msg(None, calls=[("c1", "read_file", {"name": "INCAR"})]),   # 大结果
            _msg(None, calls=[("c2", "read_file", {"name": "POSCAR"})]),
            _msg(None, calls=[("c3", "read_file", {"name": "KPOINTS"})]),
            _msg("读完了，INCAR 里 ENCUT 是 500。"),
        ]
        events, calls = self.drive(script, context_chars=1000, keep_recent=2)
        notices = [e for e in events if e["event"] == "notice"
                   and "压缩" in (e.get("message") or "")]
        self.assertEqual(len(notices), 1)
        self.assertIn("未启用", notices[0]["message"])
        # 第四次请求：system + 任务重述/摘要 + 最近两轮，体量必须受控
        self.assertLessEqual(calls[3]["n_messages"], 6)
        joined = "\n".join(m.get("content") or "" for m in calls[3]["messages"])
        self.assertIn("【历史摘要】", joined)
        self.assertIn("原任务", joined)
        self.assertIn("read_file", joined)  # 被丢的调用进了一行摘要

    def test_dropped_fulltext_lands_in_memory(self):
        self._big_incar()
        from _fixtures import FakeEmbedClient
        from vasp_core.memory import VectorStore
        store = VectorStore(self.tmp / "mem.sqlite3", client=FakeEmbedClient())
        script = [
            _msg(None, calls=[("c1", "read_file", {"name": "INCAR"})]),
            _msg(None, calls=[("c2", "read_file", {"name": "POSCAR"})]),
            _msg(None, calls=[("c3", "read_file", {"name": "KPOINTS"})]),
            _msg("完成。"),
        ]
        events, _ = self.drive(script, context_chars=1000, keep_recent=2, memory=store)
        notices = [e for e in events if e["event"] == "notice"]
        self.assertTrue(notices and "存入记忆库" in notices[0]["message"])
        hits, reason = store.search("ENCUT", k=3)
        self.assertTrue(hits, f"被压缩的全文应入记忆库（reason={reason}）")
        self.assertEqual(hits[0]["kind"], "tool_result")
        self.assertIn("ENCUT", hits[0]["text"])

    def test_memory_off_still_compacts(self):
        # memory=None：压缩照常（只丢不入库），绝不因记忆层缺失而失败
        self._big_incar()
        script = [
            _msg(None, calls=[("c1", "read_file", {"name": "INCAR"})]),
            _msg(None, calls=[("c2", "read_file", {"name": "POSCAR"})]),
            _msg(None, calls=[("c3", "read_file", {"name": "KPOINTS"})]),
            _msg("完成。"),
        ]
        events, calls = self.drive(script, context_chars=1000, keep_recent=2)
        notices = [e for e in events if e["event"] == "notice"
                   and "压缩" in (e.get("message") or "")]
        self.assertEqual(len(notices), 1)
        self.assertIn("未启用", notices[0]["message"])
        self.assertIn("【历史摘要】",
                      "\n".join(m.get("content") or "" for m in calls[3]["messages"]))

    def test_seed_summary_injected(self):
        script = [_msg("收到前情，直接给结论。")]
        _events, calls = self.drive(script,
                                    seed_summary="- 调用 read_structure(结构 = MoS2)")
        first_user = [m for m in calls[0]["messages"] if m["role"] == "user"]
        self.assertTrue(any("【前情摘要】" in (m.get("content") or "")
                            and "MoS2" in (m.get("content") or "")
                            for m in first_user))

    def test_session_path_in_system_prompt(self):
        script = [_msg("好。")]
        _events, calls = self.drive(script)
        sysmsg = calls[0]["messages"][0]["content"]
        self.assertIn("暂存工作区", sysmsg)
        self.assertIn(str(self.ws.dir), sysmsg)
        self.assertIn("runs/", sysmsg)  # 提醒别去翻历史目录


class TestDedup(AgentBase):
    """同名同参数只读调用去重；暂存写成功后纪元 +1 放行重读（v4.5.0）。"""

    def test_same_readonly_call_deduped(self):
        poscar = str(self.src / "POSCAR")
        script = [
            _msg(None, calls=[("c1", "read_structure", {"path": poscar})]),
            _msg(None, calls=[("c2", "read_structure", {"path": poscar})]),
            _msg("第二次是复读，我知道了。"),
        ]
        events, _ = self.drive(script)
        trs = [e for e in events if e["event"] == "tool_result"]
        self.assertTrue(trs[0]["ok"], trs[0])
        self.assertTrue(trs[1]["ok"])
        self.assertTrue(trs[1].get("dedup"))
        self.assertIn("与第 1 轮", trs[1].get("note") or "")

    def test_staging_write_bumps_epoch(self):
        # 读 INCAR → 暂存改 ENCUT → 再读同名同参数：纪元已变，必须给新结果
        script = [
            _msg(None, calls=[("c1", "read_file", {"name": "INCAR"})]),
            _msg(None, calls=[("c2", "edit_incar", {"set": {"ENCUT": 520}})]),
            _msg(None, calls=[("c3", "read_file", {"name": "INCAR"})]),
            _msg("现在读到的是新值。"),
        ]
        events, _ = self.drive(script)
        trs = [e for e in events if e["event"] == "tool_result"]
        self.assertFalse(trs[0].get("dedup"))
        self.assertFalse(trs[2].get("dedup"), "写后重读被误去重")
        # 新结果必须反映 520（第一次读到的是 400）
        self.assertIn("520", json.dumps(trs[2]["result"], ensure_ascii=False))

    def test_different_args_not_deduped(self):
        script = [
            _msg(None, calls=[("c1", "read_file", {"name": "POSCAR"})]),
            _msg(None, calls=[("c2", "read_file", {"name": "INCAR"})]),
            _msg("两个文件都读了。"),
        ]
        events, _ = self.drive(script)
        trs = [e for e in events if e["event"] == "tool_result"]
        self.assertFalse(trs[1].get("dedup"))


class TestMemoryHook(AgentBase):
    """记忆层挂钩：最终答复入库；库挂掉不拖垮会话。"""

    def test_final_answer_remembered(self):
        from _fixtures import FakeEmbedClient
        from vasp_core.memory import VectorStore
        store = VectorStore(self.tmp / "mem.sqlite3", client=FakeEmbedClient())
        script = [_msg("ENCUT 已调到 520，任务完成。")]
        events, _ = self.drive(script, memory=store)
        self.assert_finished(events)
        hits, reason = store.search("ENCUT", k=3)
        self.assertTrue(hits, f"最终答复应入库（reason={reason}）")
        self.assertEqual(hits[0]["kind"], "session_summary")
        self.assertIn("520", hits[0]["text"])

    def test_broken_memory_does_not_break_loop(self):
        from _fixtures import FakeEmbedClient
        from vasp_core.memory import VectorStore
        store = VectorStore(self.tmp / "mem.sqlite3", client=FakeEmbedClient(fail=True))
        script = [_msg("完成。")]
        events, _ = self.drive(script, memory=store)
        self.assert_finished(events)  # 入库失败静默，循环照常结束


if __name__ == "__main__":
    unittest.main()
