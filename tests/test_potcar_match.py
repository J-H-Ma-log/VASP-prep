#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""tests/test_potcar_match.py —— v4.9.0「匹配 POSCAR」回归测试（核心/服务/工具三层）。

覆盖：
1. potcar.py 新增函数（match_poscar / write_potcar_for / scan_library_cached /
   default_lib_root）：变体优先级、缓存、缺元素不炸只标 ERROR、mapping 硬校验、
   写盘链（拒绝覆盖 / 已有 POTCAR 拒绝）、POSCAR 目录/文件两种定位。
2. service.py：potcar_status / match_potcar_service / write_potcar_service。
3. tools.py：match_potcar（只读、行瘦身）与 write_potcar（confirm 闸、
   缺元素拒绝、已有 POTCAR 拒绝、坏路径）两个工具。

网页端到端（/api/pp/*）在 test_webui.py 里（共用那边的服务器夹具）。
测试用迷你假库（tmp 内 Mo/S/Mo_sv/Cu 各一个 POTCAR），不依赖真库；
全程走 tests/_tmp（仓库内，结束即删）。
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _fixtures import Base, MOS2_POSCAR  # noqa: E402
from vasp_core import potcar as potcar_mod  # noqa: E402
from vasp_core.errors import FileConflict, StructureError  # noqa: E402
from vasp_core.tools import dispatch  # noqa: E402

HEAD = "  TITEL  = PAW_PBE {title} 06Sep2000\n   ENMAX  =  {enmax:.3f} eV\n"


class PPLibFixture(Base):
    """迷你赝势库 + 双层 MoS2 POSCAR，四层测试共用。

    库：pp/Cu(368) pp/Mo(244) pp/Mo_sv(300) pp/S(213)。
    变体优先级（DEFAULT_PRIORITY ["_pv","","_sv",...]）下 Mo 默认选纯 Mo
    （"" 排在 _sv 前）；要 Mo_sv 得显式 mapping。
    """

    def setUp(self) -> None:
        super().setUp()
        self.lib = self.tmp / "pp"
        for elem, title, enmax in (("Cu", "Cu", 368.0), ("Mo", "Mo", 244.0),
                                   ("Mo_sv", "Mo_sv", 300.0), ("S", "S", 213.0)):
            (self.lib / elem).mkdir(parents=True)
            (self.lib / elem / "POTCAR").write_text(
                HEAD.format(title=title, enmax=enmax), encoding="utf-8")
        self.case_dir = self.tmp / "case"
        self.case_dir.mkdir()
        (self.case_dir / "POSCAR").write_text(MOS2_POSCAR, encoding="utf-8")

    # -- 断言助手 -------------------------------------------------------

    def assertRow(self, rows, element, title):
        """断言某元素的 chosen TITEL。"""
        row = next(r for r in rows if r["element"] == element)
        self.assertEqual(row["chosen"]["title"], title)
        return row

    def _lib_without(self, *elements: str) -> Path:
        """复制一份库但去掉指定元素（缺元素路径测试用）。"""
        other = self.tmp / "pp_no_s"
        for src in self.lib.iterdir():
            if src.name not in elements:
                (other / src.name).mkdir(parents=True, exist_ok=True)
                (other / src.name / "POTCAR").write_text(
                    (src / "POTCAR").read_text(encoding="utf-8"), encoding="utf-8")
        return other


# ---------------------------------------------------------------------------
# 1. potcar.py 核心
# ---------------------------------------------------------------------------

class MatchTests(PPLibFixture):
    def test_match_variants_and_enmax(self) -> None:
        d = potcar_mod.match_poscar(self.case_dir, self.lib)
        self.assertTrue(d["ok"], d["issues"])
        self.assertEqual(d["species"], ["Mo", "S"])   # 结构首现序，不是逐原子
        self.assertEqual(d["lib_n_files"], 4)
        self.assertRow(d["rows"], "Mo", "Mo")         # 优先级："" 在 _sv 前
        self.assertRow(d["rows"], "S", "S")
        self.assertGreater(d["total_enmax"], 0.0)
        # Mo 行应列出两个候选
        row = self.assertRow(d["rows"], "Mo", "Mo")
        self.assertEqual({c["title"] for c in row["candidates"]}, {"Mo", "Mo_sv"})

    def test_match_file_source(self) -> None:
        """传文件路径（POSCAR/CONTCAR 均可）也能匹配。"""
        d = potcar_mod.match_poscar(self.case_dir / "POSCAR", self.lib)
        self.assertTrue(d["ok"])
        self.assertEqual(d["source"], str((self.case_dir / "POSCAR").resolve()))

    def test_missing_element_flags_not_raises(self) -> None:
        """库缺元素：rows 标 missing + issues ERROR，不抛——预览要看得见缺什么。"""
        lib = self._lib_without("S")
        d = potcar_mod.match_poscar(self.case_dir, lib)
        self.assertFalse(d["ok"])
        row = next(r for r in d["rows"] if r["element"] == "S")
        self.assertTrue(row["missing"])
        self.assertTrue(any(i["level"] == "ERROR" for i in d["issues"]))

    def test_mapping_explicit_and_hard_check(self) -> None:
        d = potcar_mod.match_poscar(self.case_dir, self.lib,
                                    mapping={"Mo": "Mo_sv"})
        self.assertRow(d["rows"], "Mo", "Mo_sv")
        with self.assertRaises(StructureError):
            potcar_mod.match_poscar(self.case_dir, self.lib,
                                    mapping={"Mo": "Mo_svx"})  # 库里没有

    def test_cache_same_dir_and_rebuild_after_change(self) -> None:
        a = potcar_mod.scan_library_cached(self.lib)
        b = potcar_mod.scan_library_cached(self.lib)
        self.assertIs(a, b)                      # 同一对象 = 缓存命中
        (self.lib / "Cu" / "POTCAR").write_text(
            HEAD.format(title="Cu_pv", enmax=368.0), encoding="utf-8")
        c = potcar_mod.scan_library_cached(self.lib)
        self.assertIsNot(a, c)                   # 文件变了 → 重建
        self.assertIn("Cu_pv", {e.title for e in c["Cu"]})

    def test_write_potcar_and_no_overwrite(self) -> None:
        out = self.tmp / "case_out"
        w = potcar_mod.write_potcar_for(self.case_dir, self.lib, out)
        self.assertTrue((out / "POTCAR").exists())
        self.assertTrue((out / "POTCAR.spec").exists())
        self.assertGreater(w["bytes"], 0)
        # 缺元素 → 写盘必须拒绝（match 可以只警告，写盘不行）
        with self.assertRaises(StructureError):
            potcar_mod.write_potcar_for(self.case_dir, self._lib_without("S"),
                                        self.tmp / "o2")
        # 已有 POTCAR 不覆盖
        with self.assertRaises(FileConflict):
            potcar_mod.write_potcar_for(self.case_dir, self.lib, out)

    def test_default_lib_root_falls_back(self) -> None:
        """没配置时给一个非空默认（用户主目录下的默认库名）。"""
        root = potcar_mod.default_lib_root()
        self.assertTrue(root)
        self.assertIn("PBE", root)


# ---------------------------------------------------------------------------
# 2. service 层
# ---------------------------------------------------------------------------

class ServiceTests(PPLibFixture):
    def test_status_and_match_and_write(self) -> None:
        from vasp_core import service as service_mod
        from vasp_core.config import load as config_load
        cfg = config_load()
        st = service_mod.potcar_status(cfg)
        self.assertIn("exists", st)              # 没配真库时 exists=False 不炸
        m = service_mod.match_potcar_service(str(self.case_dir), str(self.lib),
                                             mapping=None, cfg=cfg)
        self.assertIn("rows", m)
        w = service_mod.write_potcar_service(str(self.case_dir), str(self.lib),
                                             str(self.tmp / "out"),
                                             mapping=None, overwrite=False,
                                             cfg=cfg)
        self.assertTrue((self.tmp / "out" / "POTCAR").exists())


# ---------------------------------------------------------------------------
# 3. tools 层
# ---------------------------------------------------------------------------

class ToolTests(PPLibFixture):
    def test_match_potcar_tool(self) -> None:
        r = dispatch("match_potcar", {"source": str(self.case_dir),
                                      "lib": str(self.lib)})
        self.assertTrue(r["ok"], r.get("error"))
        rows = r["result"]["rows"]
        # 行瘦身：candidates 不带 path，只留 title/enmax
        self.assertFalse(any("path" in c for row in rows for c in row["candidates"]))

    def test_match_potcar_missing_element_is_ok_false(self) -> None:
        lib = self._lib_without("S")
        r = dispatch("match_potcar", {"source": str(self.case_dir),
                                      "lib": str(lib)})
        self.assertTrue(r["ok"])                 # 调用成功……
        self.assertFalse(r["result"]["ok"])      # ……但匹配结果有问题
        self.assertTrue(any(i["level"] == "ERROR" for i in r["result"]["issues"]))

    def test_write_potcar_confirm_and_flow(self) -> None:
        out = self.tmp / "tool_out"
        # confirm=false（显式传）→ 闸在 handler；confirm 缺失 → schema 层先拦
        r = dispatch("write_potcar", {"source": str(self.case_dir),
                                      "out_dir": str(out), "lib": str(self.lib),
                                      "confirm": False})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "write-not-confirmed")
        r = dispatch("write_potcar", {"source": str(self.case_dir),
                                      "out_dir": str(out), "lib": str(self.lib)})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "missing-argument")
        r = dispatch("write_potcar", {"source": str(self.case_dir),
                                      "out_dir": str(out), "lib": str(self.lib),
                                      "confirm": True})
        self.assertTrue(r["ok"], r.get("error"))  # 库里有 S → 写盘成功
        self.assertTrue((out / "POTCAR").exists())

    def test_write_potcar_rejects_existing(self) -> None:
        out = self.tmp / "ex"
        out.mkdir()
        (out / "POTCAR").write_text("旧的", encoding="utf-8")
        r = dispatch("write_potcar", {"source": str(self.case_dir),
                                      "out_dir": str(out), "lib": str(self.lib),
                                      "confirm": True})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "potcar-exists")
        self.assertEqual((out / "POTCAR").read_text(encoding="utf-8"), "旧的")

    def test_write_potcar_bad_out_dir(self) -> None:
        r = dispatch("write_potcar", {"source": str(self.case_dir),
                                      "out_dir": "../bad", "lib": str(self.lib),
                                      "confirm": True})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid-path")


if __name__ == "__main__":
    unittest.main()
