# -*- coding: utf-8 -*-
"""test_agent_tools.py —— v4.4.0 智能体工具（dispatch + ctx）。

覆盖：无会话拒绝、读文件/读 K 点、apply_ops/edit_incar/edit_kpoints/
replace_file_text、validate_inputs、commit_job 的 confirm 闸与路径安全。
"""

from __future__ import annotations

import shutil
import sys
import unittest
import uuid
from pathlib import Path

from vasp_core.tools import dispatch, TOOLS
from vasp_core.workspace import AGENTS_TMP, create

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fixtures import MOS2_POSCAR  # noqa: E402


class ToolsBase(unittest.TestCase):
    """建好暂存工作区 + ctx 的基类。"""

    def setUp(self) -> None:
        tmp_root = ROOT / "tests" / "_tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp_root / f"agt_{uuid.uuid4().hex[:10]}"
        self.tmp.mkdir(parents=True, exist_ok=False)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

        self.src = self.tmp / "src"
        self.src.mkdir()
        (self.src / "POSCAR").write_text(MOS2_POSCAR, encoding="utf-8")
        # INCAR 不放 SYSTEM 之类的注释性未知键，"干净"用例才能得到 通过
        (self.src / "INCAR").write_text("ENCUT = 400\n", encoding="utf-8")

        self.sid = f"t{uuid.uuid4().hex[:8]}"
        self.addCleanup(lambda: shutil.rmtree(AGENTS_TMP / self.sid, ignore_errors=True))
        self.ws = create(self.src, self.sid)
        self.ctx = {"workspace": self.ws, "meta": {"task": "测试任务", "model": "fake"}}

    def call(self, name: str, args: dict | None = None, ctx=None) -> dict:
        return dispatch(name, args or {}, ctx=ctx)


class TestRegistry(ToolsBase):

    def test_23_tools_registered(self):
        # v4.5.0：8 智能体流 + search_history = 9，加 8 配方流 = 17
        # v4.9.0：+ 赝势匹配 match_potcar / write_potcar = 19
        # v5.0.0：+ 算法套件 list_algorithms / run_algorithms = 21
        # v6.0.0：+ 相似材料 find/download_similar_materials = 23
        self.assertEqual(len(TOOLS), 23)

    def test_staging_tools_flagged(self):
        staging = {n for n, t in TOOLS.items() if t["staging"]}
        self.assertEqual(staging,
                         {"apply_ops", "edit_incar", "edit_kpoints", "replace_file_text"})

    def test_ctx_tools_flagged(self):
        ctx_tools = {n for n, t in TOOLS.items() if t["takes_ctx"]}
        self.assertEqual(ctx_tools, {
            "read_file", "read_kpoints", "apply_ops", "edit_incar",
            "edit_kpoints", "replace_file_text", "validate_inputs",
            "commit_job", "search_history"})


class TestNoSession(ToolsBase):

    def test_staging_tool_without_ctx_rejected(self):
        r = self.call("edit_incar", {"set": {"ENCUT": 520}}, ctx=None)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "no-session")

    def test_commit_job_without_ctx_rejected(self):
        r = self.call("commit_job", {"out_dir": str(self.tmp / "o"),
                                     "confirm": True}, ctx=None)
        self.assertEqual(r["error"]["code"], "no-session")

    def test_ctx_not_a_workspace_rejected(self):
        r = self.call("read_file", {"name": "POSCAR"}, ctx={"workspace": "fake"})
        self.assertEqual(r["error"]["code"], "no-session")

    def test_unknown_tool(self):
        r = self.call("no_such_tool")
        self.assertFalse(r["ok"])


class TestReadTools(ToolsBase):

    def test_read_file_poscar(self):
        r = self.call("read_file", {"name": "POSCAR"}, ctx=self.ctx)
        self.assertTrue(r["ok"])
        res = r["result"]
        self.assertTrue(res["exists"])
        self.assertFalse(res["truncated"])
        self.assertIn("MoS2", res["text"])

    def test_read_file_missing(self):
        r = self.call("read_file", {"name": "KPOINTS"}, ctx=self.ctx)
        self.assertTrue(r["ok"])
        self.assertFalse(r["result"]["exists"])

    def test_read_file_truncated(self):
        r = self.call("read_file", {"name": "POSCAR", "max_chars": 200}, ctx=self.ctx)
        res = r["result"]
        self.assertTrue(res["truncated"])
        self.assertEqual(len(res["text"]), 200)
        self.assertIn("只显示前", res["hint"])

    def test_read_kpoints_absent(self):
        r = self.call("read_kpoints", {}, ctx=self.ctx)
        self.assertFalse(r["result"]["exists"])

    def test_read_kpoints_ok_after_edit(self):
        self.call("edit_kpoints", {"kpoints": {"mode": "gamma", "mesh": [4, 4, 1]}},
                  ctx=self.ctx)
        r = self.call("read_kpoints", {}, ctx=self.ctx)
        res = r["result"]
        self.assertTrue(res["parsed"])
        self.assertEqual(res["kpoints"]["mesh"], [4, 4, 1])

    def test_read_kpoints_broken_text(self):
        (self.ws.dir / "KPOINTS").write_text("瞎写的", encoding="utf-8")
        r = self.call("read_kpoints", {}, ctx=self.ctx)
        res = r["result"]
        self.assertTrue(res["exists"])
        self.assertFalse(res["parsed"])
        self.assertIn("parse_error", res)


class TestEditTools(ToolsBase):

    def test_apply_ops(self):
        r = self.call("apply_ops",
                      {"ops": [{"op": "shift_layer", "layers": "top",
                                "shift": [0.5, 0.0]}]}, ctx=self.ctx)
        self.assertTrue(r["ok"])
        res = r["result"]
        self.assertEqual(res["ops_log"][0]["op"], "shift_layer")
        self.assertEqual(res["after"]["natoms"], 6)
        self.assertIn("POSCAR", res["changed_files"])
        self.assertIn("diff_poscar", res)

    def test_apply_ops_failure_keeps_staging(self):
        text_before = self.ws.read_text("POSCAR")
        r = self.call("apply_ops",
                      {"ops": [{"op": "rotate_layer", "layers": "top",
                                "angle": 45}]}, ctx=self.ctx)
        self.assertFalse(r["ok"])
        self.assertEqual(self.ws.read_text("POSCAR"), text_before)

    def test_edit_incar(self):
        r = self.call("edit_incar", {"set": {"ENCUT": 520}}, ctx=self.ctx)
        self.assertTrue(r["ok"])
        res = r["result"]
        self.assertEqual(res["changes"][0]["new"], "520")
        self.assertIn("diff_incar", res)

    def test_edit_incar_invalid_args_shape(self):
        r = self.call("edit_incar", {"set": "not-a-dict"}, ctx=self.ctx)
        self.assertFalse(r["ok"])

    def test_edit_kpoints(self):
        r = self.call("edit_kpoints",
                      {"kpoints": {"mode": "mp", "mesh": [5, 5, 2]}}, ctx=self.ctx)
        self.assertTrue(r["ok"])
        self.assertEqual(r["result"]["kpoints"]["mesh"], [5, 5, 2])

    def test_replace_file_text_needs_reason(self):
        r = self.call("replace_file_text",
                      {"name": "INCAR", "text": "ENCUT = 500\n", "reason": "  "},
                      ctx=self.ctx)
        self.assertFalse(r["ok"])

    def test_replace_file_text_ok(self):
        r = self.call("replace_file_text",
                      {"name": "INCAR", "text": "ENCUT = 500\n", "reason": "整文重写"},
                      ctx=self.ctx)
        self.assertTrue(r["ok"])
        self.assertIn("diff_incar", r["result"])


class TestValidateAndCommit(ToolsBase):

    def test_validate_inputs_clean(self):
        self.call("edit_incar", {"set": {"ENCUT": 520}}, ctx=self.ctx)
        r = self.call("validate_inputs", {}, ctx=self.ctx)
        self.assertTrue(r["ok"])
        # check_consistency 对没写 ISPIN 的 INCAR 恒有 ispin-missing WARN——
        # "干净"的判定是"没有 ERROR"，而不是零警告
        self.assertEqual(r["result"]["verdict"], "通过（有警告）")
        codes = [i["code"] for i in r["result"]["issues"]]
        self.assertIn("ispin-missing", codes)
        self.assertFalse(any(i["level"] == "ERROR" for i in r["result"]["issues"]))

    def test_validate_inputs_with_warnings(self):
        self.call("edit_incar", {"set": {"MY_FLAG": 1}}, ctx=self.ctx)
        r = self.call("validate_inputs", {}, ctx=self.ctx)
        self.assertEqual(r["result"]["verdict"], "通过（有警告）")
        codes = [i["code"] for i in r["result"]["issues"]]
        self.assertIn("unknown-key", codes)

    def test_commit_job_needs_confirm(self):
        # confirm=false 明确传进来：schema 过了、被 handler 的写盘闸拦下
        r = self.call("commit_job", {"out_dir": str(self.tmp / "out"),
                                     "confirm": False}, ctx=self.ctx)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "write-not-confirmed")

    def test_commit_job_rejects_dotdot(self):
        r = self.call("commit_job",
                      {"out_dir": str(self.tmp / "a" / ".." / "b"), "confirm": True},
                      ctx=self.ctx)
        self.assertEqual(r["error"]["code"], "invalid-path")

    def test_commit_job_rejects_into_source(self):
        r = self.call("commit_job",
                      {"out_dir": str(self.src / "sub"), "confirm": True},
                      ctx=self.ctx)
        self.assertEqual(r["error"]["code"], "invalid-path")
        self.assertFalse((self.src / "sub").exists())

    def test_commit_job_writes_with_report(self):
        self.call("edit_incar", {"set": {"ENCUT": 520}}, ctx=self.ctx)
        out = self.tmp / "committed"
        r = self.call("commit_job", {"out_dir": str(out), "confirm": True},
                      ctx=self.ctx)
        self.assertTrue(r["ok"])
        self.assertTrue(out.is_dir())
        names = {p.name for p in out.iterdir()}
        self.assertEqual(names, {"POSCAR", "INCAR", "agent_report.md"})
        report = (out / "agent_report.md").read_text(encoding="utf-8")
        self.assertIn("智能体会话报告", report)
        self.assertIn("测试任务", report)


if __name__ == "__main__":
    unittest.main()
