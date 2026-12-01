# -*- coding: utf-8 -*-
"""test_workspace.py —— 智能体暂存工作区（v4.4.0）。

覆盖：create 的校验、apply_ops 的原子性、edit_incar 的三档键策略、
edit_kpoints、replace_text 的断路器、validate、commit 的"绝不覆盖"。

运行：python -m unittest discover -s tests
"""

from __future__ import annotations

import shutil
import sys
import unittest
import uuid
from pathlib import Path

from vasp_core.errors import (FileConflict, InputError, PolicyError,
                              StructureError)
from vasp_core.workspace import (AGENTS_TMP, apply_ops, commit, create,
                                 edit_incar, edit_kpoints, parse_current_kpoints,
                                 replace_text, validate)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fixtures import MOS2_POSCAR  # noqa: E402


class WsBase(unittest.TestCase):
    """暂存工作区测试基类：真实双层 MoS2 + 仓库内 .tmp_agent。"""

    def setUp(self) -> None:
        tmp_root = ROOT / "tests" / "_tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp_root / f"ws_{uuid.uuid4().hex[:10]}"
        self.tmp.mkdir(parents=True, exist_ok=False)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

        self.src = self.tmp / "src"
        self.src.mkdir()
        (self.src / "POSCAR").write_text(MOS2_POSCAR, encoding="utf-8")
        (self.src / "INCAR").write_text("SYSTEM = mos2\nENCUT = 400\n", encoding="utf-8")

        self.sid = f"t{uuid.uuid4().hex[:8]}"
        self.addCleanup(self._cleanup_session)
        self.ws = create(self.src, self.sid)

    def _cleanup_session(self) -> None:
        shutil.rmtree(AGENTS_TMP / self.sid, ignore_errors=True)


class TestCreate(WsBase):

    def test_copies_poscar_and_incar(self):
        self.assertTrue(self.ws.has("POSCAR"))
        self.assertTrue(self.ws.has("INCAR"))
        self.assertFalse(self.ws.has("KPOINTS"))
        st = self.ws.structure()
        self.assertEqual(st.natoms, 6)
        # 源目录文本与暂存一致
        self.assertEqual(self.ws.read_text("INCAR"), "SYSTEM = mos2\nENCUT = 400\n")

    def test_source_directory_untouched(self):
        # 建暂存不许动源文件
        self.assertEqual((self.src / "POSCAR").read_text(encoding="utf-8"),
                         MOS2_POSCAR)

    def test_missing_poscar_rejected(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        with self.assertRaises(InputError):
            create(empty, f"t{uuid.uuid4().hex[:8]}")

    def test_missing_source_dir_rejected(self):
        with self.assertRaises(InputError):
            create(self.tmp / "nope", f"t{uuid.uuid4().hex[:8]}")

    def test_changed_files_initially_empty(self):
        self.assertEqual(self.ws.changed_files(), [])


class TestApplyOps(WsBase):

    def test_shift_layer_changes_poscar_only(self):
        log, before, after = apply_ops(
            self.ws, [{"op": "shift_layer", "layers": "top", "shift": [0.5, 0.0]}])
        self.assertEqual(len(log), 1)
        self.assertEqual(before["natoms"], after["natoms"])
        self.assertIn("POSCAR", self.ws.changed_files())
        self.assertEqual(self.ws.structure().natoms, 6)

    def test_failed_ops_leave_poscar_unchanged(self):
        # 非法角度：apply_ops 抛错后暂存 POSCAR 必须还是原样（原子性）
        before_text = self.ws.read_text("POSCAR")
        with self.assertRaises(Exception):
            apply_ops(self.ws, [{"op": "rotate_layer", "layers": "top",
                                 "angle": 45}])
        self.assertEqual(self.ws.read_text("POSCAR"), before_text)
        self.assertNotIn("POSCAR", self.ws.changed_files())

    def test_unknown_op_rejected(self):
        with self.assertRaises(Exception):
            apply_ops(self.ws, [{"op": "no_such_op"}])


class TestEditIncar(WsBase):

    def test_set_whitelisted_key(self):
        changes, warnings = edit_incar(self.ws, set_={"ENCUT": 520})
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["key"], "ENCUT")
        self.assertEqual(changes[0]["new"], "520")
        self.assertEqual(warnings, [])
        self.assertIn("ENCUT = 520", self.ws.read_text("INCAR"))

    def test_unknown_key_warns_but_writes(self):
        # v4.4.0 智能体策略：白名单外的键允许写，但要警告"VASP 会忽略"。
        # NCORE/KPAR 在白名单里；挑一个真不在表里的键。
        changes, warnings = edit_incar(self.ws, set_={"MY_MAGIC_FLAG": True})
        self.assertEqual(len(changes), 1)
        self.assertTrue(any("MY_MAGIC_FLAG" in w.get("message", "") for w in warnings))

    def test_dangerous_key_rejected_by_default(self):
        before = self.ws.read_text("INCAR")
        with self.assertRaises(InputError):
            edit_incar(self.ws, set_={"NELECT": 40})
        self.assertEqual(self.ws.read_text("INCAR"), before)

    def test_dangerous_key_with_flag_warns(self):
        changes, warnings = edit_incar(self.ws, set_={"NELECT": 40},
                                       allow_dangerous=True)
        self.assertEqual(len(changes), 1)
        self.assertTrue(any("NELECT" in w.get("message", "") for w in warnings))
        self.assertIn("NELECT", self.ws.read_text("INCAR"))

    def test_remove_key(self):
        edit_incar(self.ws, remove=["ENCUT"])
        self.assertNotIn("ENCUT", self.ws.read_text("INCAR"))
        self.assertNotIn("ENCUP", self.ws.read_text("INCAR"))

    def test_both_empty_rejected(self):
        with self.assertRaises(InputError):
            edit_incar(self.ws)

    def test_batch_all_or_nothing(self):
        # 一批里有一个坏值 → 整批不写（先校验后写）
        before = self.ws.read_text("INCAR")
        with self.assertRaises(Exception):
            edit_incar(self.ws, set_={"ENCUT": 520, "SIGMA": "not-a-number"})
        self.assertEqual(self.ws.read_text("INCAR"), before)


class TestEditKpoints(WsBase):

    def test_write_gamma_mesh(self):
        out = edit_kpoints(self.ws, {"mode": "gamma", "mesh": [4, 4, 1]})
        self.assertEqual(out["kpoints"]["mode"], "gamma")
        self.assertTrue(self.ws.has("KPOINTS"))
        got = parse_current_kpoints(self.ws)
        self.assertEqual(got["mode"], "gamma")
        self.assertEqual(got["mesh"], [4, 4, 1])

    def test_mesh_validated(self):
        with self.assertRaises(StructureError):
            edit_kpoints(self.ws, {"mode": "gamma", "mesh": [0, 0, 0]})

    def test_parse_back(self):
        edit_kpoints(self.ws, {"mode": "mp", "mesh": [5, 5, 2]})
        got = parse_current_kpoints(self.ws)
        self.assertIsNotNone(got)
        self.assertEqual(got["mode"], "mp")
        self.assertEqual(got["mesh"], [5, 5, 2])

    def test_parse_when_absent(self):
        self.assertIsNone(parse_current_kpoints(self.ws))


class TestReplaceText(WsBase):

    def test_incar_valid_text(self):
        warnings = replace_text(self.ws, "INCAR",
                                "SYSTEM = replaced\nENCUT = 600\n",
                                reason="整文重写测试")
        self.assertIn("SYSTEM = replaced", self.ws.read_text("INCAR"))
        # SYSTEM 不在常用键表：与 edit_incar 同策略，WARN 不拦
        self.assertTrue(any(w.get("key") == "SYSTEM" for w in warnings))

    def test_reason_required(self):
        with self.assertRaises(InputError):
            replace_text(self.ws, "INCAR", "SYSTEM = x\n", reason="  ")

    def test_poscar_composition_change_needs_flag(self):
        text = MOS2_POSCAR.replace("  2  4", "  2  3", 1)
        with self.assertRaises(InputError):
            replace_text(self.ws, "POSCAR", text, reason="删个原子试试")
        # 明确声明后才放行
        replace_text(self.ws, "POSCAR", text, reason="故意删一个 S",
                     allow_structure_change=True)
        self.assertEqual(self.ws.structure().natoms, 5)

    def test_poscar_broken_text_rejected(self):
        with self.assertRaises(StructureError):
            replace_text(self.ws, "POSCAR", "这不是一个 POSCAR",
                         reason="坏文本")

    def test_kpoints_broken_text_rejected(self):
        with self.assertRaises(StructureError):
            replace_text(self.ws, "KPOINTS", "瞎写的 K 点", reason="坏文本")

    def test_unknown_file_name_rejected(self):
        with self.assertRaises(InputError):
            replace_text(self.ws, "CONTCAR", "x", reason="越界文件")

    def test_path_injection_rejected(self):
        with self.assertRaises(InputError):
            replace_text(self.ws, "../POSCAR", "x", reason="路径注入")


class TestValidateAndCommit(WsBase):

    def test_validate_reports_issues(self):
        edit_incar(self.ws, set_={"ENCUT": 520})
        out = validate(self.ws)
        self.assertEqual(out["structure"]["natoms"], 6)
        self.assertTrue(any(i["level"] in ("PASS", "WARN", "ERROR")
                            for i in out["issues"]))

    def test_commit_writes_new_dir(self):
        edit_incar(self.ws, set_={"ENCUT": 520})
        out_dir = self.tmp / "out1"
        written = commit(self.ws, out_dir, report="# report\n")
        names = {Path(p).name for p in written}
        self.assertEqual(names, {"POSCAR", "INCAR", "agent_report.md"})
        self.assertIn("ENCUT = 520", (out_dir / "INCAR").read_text(encoding="utf-8"))
        self.assertEqual((out_dir / "agent_report.md").read_text(encoding="utf-8"),
                         "# report\n")

    def test_commit_refuses_existing_dir(self):
        out_dir = self.tmp / "out2"
        out_dir.mkdir()
        with self.assertRaises(FileConflict):
            commit(self.ws, out_dir)
        # 目录里没有被塞进文件
        self.assertEqual(list(out_dir.iterdir()), [])

    def test_commit_refuses_into_source(self):
        with self.assertRaises(Exception):
            commit(self.ws, self.src / "sub")
        self.assertFalse((self.src / "sub").exists())


if __name__ == "__main__":
    unittest.main()
