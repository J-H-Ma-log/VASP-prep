#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""test_layers.py —— 层间平移（v4.2.0）的测试。

覆盖三类"算错了 VASP 不报错"的点：
  · 分层错误：把一层拆成两层 / 把两层并成一层（后续平移就整体错位）
  · 周期边界：跨 q=0/1 的层被剪口拆散（识别结果看起来"对"，其实漏原子）
  · 面外分量：平移把层间距也改了（滑移铁电的对比计算就没有意义了）

跑法（在 vasp-prep 目录下）：python -m unittest discover -s tests -v
"""

import copy
import sys
from pathlib import Path

# 既能被 `python -m unittest discover -s tests` 跑（它会把 tests/ 放进 sys.path），
# 也能被 `python -m unittest tests.test_layers` 直接点名跑（那时不在）。
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fixtures import (Base, MOS2_D_AXIS, MOS2_GAP, MOS2_LAYER1, MOS2_LAYER2,
                       MOS2_POSCAR, MOS2_VACUUM)
from vasp_core.errors import StructureError
from vasp_core.layers import detect_layers, op_shift_layer
from vasp_core.poscar import normalize_mode, read_poscar


class TestDetectLayers(Base):
    """auto/plane 分层与周期边界。"""

    def test_auto_two_layers(self):
        st = read_poscar(self.mos2() / "POSCAR")
        t = detect_layers(st)
        self.assertEqual(t.n_layers, 2)
        self.assertEqual(t.axis, 2)
        self.assertEqual(t.method, "auto")
        self.assertIsNone(t.tol)
        # 面间距/间隙/真空（手算核对过的真值）
        self.assertAlmostEqual(t.d_axis, MOS2_D_AXIS, places=3)
        d = t.to_dict()
        self.assertEqual(d["axis_label"], "c")
        self.assertAlmostEqual(d["gaps"][0]["gap"], MOS2_GAP, places=2)
        self.assertTrue(d["gaps"][1]["vacuum"])
        self.assertAlmostEqual(d["gaps"][1]["gap"], MOS2_VACUUM, places=2)
        self.assertEqual(d["warnings"], [])
        # 每层 MoS2、3 原子，原子归属与手算一致
        self.assertEqual(d["layers"][0]["index"], 1)
        self.assertEqual(d["layers"][0]["atom_indices"], MOS2_LAYER1)
        self.assertEqual(d["layers"][1]["atom_indices"], MOS2_LAYER2)
        for lyr in d["layers"]:
            self.assertEqual(lyr["natoms"], 3)
            self.assertEqual(lyr["formula"], "MoS2")
            self.assertEqual(sorted(lyr["species"]), ["Mo", "S"])

    def test_plane_tol_faces_and_layers(self):
        st = read_poscar(self.mos2() / "POSCAR")
        # tol=1.0：层内 Mo-S 面间隙 1.55 > 1.0 → 拆成 6 个原子面
        t1 = detect_layers(st, method="plane", tol=1.0)
        self.assertEqual(t1.n_layers, 6)
        # tol=2.0：Mo-S 面间隙 1.55 ≤ 2.0 合并，S-S 间隙 3.09 > 2.0 分层
        t2 = detect_layers(st, method="plane", tol=2.0)
        self.assertEqual(t2.n_layers, 2)
        for lyr in t2.layers:
            self.assertEqual(lyr.formula, "MoS2")

    def test_plane_tol_validation(self):
        st = read_poscar(self.mos2() / "POSCAR")
        # plane 不给 tol → 用默认 2.0（文档语义），不报错
        t = detect_layers(st, method="plane", tol=None)
        self.assertEqual(t.tol, 2.0)
        with self.assertRaises(StructureError):
            detect_layers(st, method="plane", tol=0.1)       # 低于下限
        with self.assertRaises(StructureError):
            detect_layers(st, method="plane", tol=20.0)      # 高于上限
        with self.assertRaises(StructureError):
            detect_layers(st, method="auto", tol=2.0)        # auto 不收 tol

    def test_cross_boundary_layer_not_split(self):
        """整体平移 +0.5 让顶层跨过 q=0/1 晶界——周期回绕不能把它拆成两半。"""
        st = read_poscar(self.mos2() / "POSCAR")
        fr = st.frac()
        st.set_frac([[f[0], f[1], (f[2] + 0.5) % 1.0] for f in fr])
        t = detect_layers(st)
        self.assertEqual(t.n_layers, 2)
        got = {lyr.formula: sorted(i + 1 for i in lyr.atom_indices)
               for lyr in t.layers}
        self.assertIn("MoS2", got)
        self.assertEqual(len(got), 1, "两层都被识别成 MoS2 才对")
        # 两层的原子集合应该还是 {2,5,6} 和 {1,3,4}（集合相等，与编号顺序无关）
        sets = sorted(sorted(i + 1 for i in lyr.atom_indices) for lyr in t.layers)
        self.assertEqual(sets,
                         sorted([sorted(MOS2_LAYER1), sorted(MOS2_LAYER2)]))

    def test_no_vacuum_warns(self):
        """四个原子面均匀铺满（最大环回间隙 3.0 Å）→ 提醒用户人工确认。"""
        text = """S4
1.0
  1.0  0  0
  0  1.0  0
  0  0  10.0
  S
  4
Direct
  0  0  0.05
  0  0  0.35
  0  0  0.65
  0  0  0.95
"""
        st = read_poscar(self.write("POSCAR", text))
        t = detect_layers(st, method="plane", tol=0.3)
        self.assertEqual(t.n_layers, 4)
        self.assertTrue(any("真空" in w for w in t.warnings))

    def test_axis_ab_accepted(self):
        st = read_poscar(self.mos2() / "POSCAR")
        for ax, label in (("a", "a"), ("b", "b"), (0, "a")):
            t = detect_layers(st, axis=ax)
            self.assertEqual(t.to_dict()["axis_label"], label)


class TestShiftLayer(Base):
    """选层、平移、面外分量守恒、错误参数。"""

    def _st(self):
        return read_poscar(self.mos2() / "POSCAR")

    def test_shift_top_direct_half_a(self):
        st = self._st()
        before = st.frac()
        new, msg = op_shift_layer(st, "top", [0.5, 0.0])
        after = new.frac()
        moved = set(MOS2_LAYER2)
        for i in range(st.natoms):
            dz = after[i][2] - before[i][2]
            dz -= round(dz)
            self.assertAlmostEqual(dz, 0.0, places=10, msg="堆垛方向分量必须为 0")
            if (i + 1) in moved:
                self.assertAlmostEqual((after[i][0] - before[i][0]) % 1.0, 0.5, places=10)
                self.assertAlmostEqual((after[i][1] - before[i][1]) % 1.0, 0.0, places=10)
            else:
                for j in range(3):
                    self.assertAlmostEqual(after[i][j], before[i][j], places=10)
        # 结构其余部分原样：晶格/元素/计数/flags/速度
        self.assertEqual(new.lattice_raw, st.lattice_raw)
        self.assertEqual(new.species, st.species)
        self.assertEqual(new.counts, st.counts)
        self.assertEqual(new.flags, st.flags)
        self.assertEqual(new.velocities, st.velocities)
        self.assertIn("第 2 层", msg)
        self.assertIn("MoS2", msg)
        self.assertIn("最近距离", msg)

    def test_shift_full_lattice_is_identity_after_wrap(self):
        st = self._st()
        new, _ = op_shift_layer(st, "top", [1.0, 0.0])   # 平移一整个 a → 折回原位
        a, b = st.frac(), new.frac()
        for i in range(st.natoms):
            for j in range(3):
                self.assertAlmostEqual((a[i][j] - b[i][j]) % 1.0, 0.0, places=8)

    def test_shift_cart(self):
        st = self._st()
        before = st.frac()
        # c⊥ab：沿 a 方向走半个晶格常数 = 分数 +0.5
        new, _ = op_shift_layer(st, "top", [3.1905640694 / 2, 0.0], mode="cart")
        after = new.frac()
        for i in MOS2_LAYER2:
            self.assertAlmostEqual((after[i - 1][0] - before[i - 1][0]) % 1.0,
                                   0.5, places=8)
            dz = after[i - 1][2] - before[i - 1][2]
            self.assertAlmostEqual(dz - round(dz), 0.0, places=10)

    def test_shift_fraction_string(self):
        st = self._st()
        before = st.frac()
        new, _ = op_shift_layer(st, "top", ["1/3", 0])
        after = new.frac()
        for i in MOS2_LAYER2:
            self.assertAlmostEqual((after[i - 1][0] - before[i - 1][0]) % 1.0,
                                   1.0 / 3.0, places=8)

    def test_shift_zero_allowed(self):
        st = self._st()
        new, msg = op_shift_layer(st, "top", [0.0, 0.0])
        self.assertEqual(new.frac(), st.frac())
        self.assertIn("平移量为 0", msg)

    def test_shift_by_index_and_list(self):
        st = self._st()
        ref, _ = op_shift_layer(st, "top", [0.25, 0.0])
        for sel in (2, [2], "top"):
            new, _ = op_shift_layer(st, sel, [0.25, 0.0])
            self.assertEqual(new.frac(), ref.frac(), msg=f"选层 {sel!r} 应与 top 等价")

    def test_layer_gap_unchanged_after_shift(self):
        st = self._st()
        new, _ = op_shift_layer(st, "top", [0.37, 0.11])
        t = detect_layers(new)
        self.assertEqual(t.n_layers, 2)
        self.assertAlmostEqual(t.to_dict()["gaps"][0]["gap"], MOS2_GAP, places=2)

    def test_select_errors(self):
        st = self._st()
        cases = [
            (0, "越界"), (3, "越界"), (True, "层号"),
            ("middle", "层号"), ([1, 2], "全部"), ([1, 1], "重复"),
        ]
        for sel, word in cases:
            with self.assertRaises(StructureError, msg=f"选层 {sel!r} 应报错"):
                op_shift_layer(st, sel, [0.1, 0.0])
            # 每条错误消息里都应出现对应的提示词（用户能看懂为什么）
        with self.assertRaisesRegex(StructureError, "越界"):
            op_shift_layer(st, 0, [0.1, 0.0])
        with self.assertRaisesRegex(StructureError, "全部"):
            op_shift_layer(st, [1, 2], [0.1, 0.0])
        with self.assertRaisesRegex(StructureError, "重复"):
            op_shift_layer(st, [1, 1], [0.1, 0.0])

    def test_shift_errors(self):
        st = self._st()
        with self.assertRaisesRegex(StructureError, "2 个数"):
            op_shift_layer(st, "top", [0.1])
        with self.assertRaisesRegex(StructureError, "分数"):
            op_shift_layer(st, "top", ["abc", 0])
        with self.assertRaisesRegex(StructureError, "分母"):
            op_shift_layer(st, "top", ["1/0", 0])
        with self.assertRaisesRegex(StructureError, "mode"):
            op_shift_layer(st, "top", [0.1, 0.0], mode="bogus")

    def test_mode_alias_cartesian(self):
        st = self._st()
        ref, _ = op_shift_layer(st, "top", [1.0, 0.0], mode="cart")
        new, _ = op_shift_layer(st, "top", [1.0, 0.0], mode="cartesian")
        self.assertEqual(new.frac(), ref.frac())

    def test_collision_warning(self):
        """层间隙极小（0.5 Å）+ 平移后对角逼近 → 触发重叠警告。"""
        text = """S2
1.0
  1.0  0  0
  0  1.0  0
  0  0  10.0
  S
  2
Direct
  0  0  0.025
  0  0  0.975
"""
        st = read_poscar(self.write("POSCAR", text))
        # 切口在 9.5 Å 大间隙里 → 0.975 的原子成了第 1 层，0.025 的成了第 2 层
        new, msg = op_shift_layer(st, 2, [0.5, 0.0], method="plane", tol=0.3)
        self.assertIn("警告", msg)
        self.assertIn("重叠", msg)
        self.assertIn("0.71", msg)   # sqrt(0.5^2 + 0.5^2) ≈ 0.71 Å

    def test_single_layer_rejected(self):
        text = """Cu
1.0
  2.0  0  0
  0  2.0  0
  0  0  20.0
  Cu
  1
Direct
  0  0  0.5
"""
        st = read_poscar(self.write("POSCAR", text))
        with self.assertRaisesRegex(StructureError, "1 层"):
            op_shift_layer(st, "top", [0.1, 0.0])

    def test_input_not_mutated(self):
        st = self._st()
        snapshot = copy.deepcopy(st)
        op_shift_layer(st, "top", [0.5, 0.3])
        self.assertEqual(st.frac(), snapshot.frac())
        self.assertEqual(st.lattice_raw, snapshot.lattice_raw)


class TestNormalizeMode(Base):
    """translate 的 mode 别名统一（v4.2.0 顺手修的三处不一致）。"""

    def test_direct_aliases(self):
        for m in ("direct", "d", "frac", "fractional", "fraction", "DIRECT", " Frac "):
            self.assertEqual(normalize_mode(m), "direct", msg=m)

    def test_cart_aliases(self):
        for m in ("cart", "cartesian", "angstrom", "ang", "angstroem",
                  "c", "CART", " Cartesian "):
            self.assertEqual(normalize_mode(m), "cart", msg=m)

    def test_bad_mode(self):
        with self.assertRaises(StructureError):
            normalize_mode("bogus")


class TestRecipeIntegration(Base):
    """shift_layer 走配方白名单 + translate 的 mode 别名端到端。"""

    def test_apply_ops_shift_layer(self):
        from vasp_core.recipe import apply_ops
        st = read_poscar(self.mos2() / "POSCAR")
        new, log = apply_ops(st, [
            {"op": "shift_layer", "layers": "top", "shift": ["1/3", 0.0]},
        ])
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]["op"], "shift_layer")
        before, after = st.frac(), new.frac()
        for i in MOS2_LAYER2:
            self.assertAlmostEqual((after[i - 1][0] - before[i - 1][0]) % 1.0,
                                   1.0 / 3.0, places=8)

    def test_apply_ops_shift_layer_with_optional_keys(self):
        from vasp_core.recipe import apply_ops
        st = read_poscar(self.mos2() / "POSCAR")
        # mode 别名 + plane 方法都要能透传（apply_ops 只传用户写了的键）
        new, _ = apply_ops(st, [
            {"op": "shift_layer", "layers": [2], "shift": [1.0, 0.0],
             "mode": "cartesian", "method": "plane", "tol": 2.0},
        ])
        ref, _ = apply_ops(st, [
            {"op": "shift_layer", "layers": [2], "shift": [1.0, 0.0], "mode": "cart"},
        ])
        self.assertEqual(new.frac(), ref.frac())

    def test_translate_mode_aliases_in_recipe(self):
        from vasp_core.recipe import apply_ops
        st = read_poscar(self.mos2() / "POSCAR")
        # v4.2.0 前 README 写 frac、llm 提示词写 cartesian、实现只认 cart——
        # 现在统一：frac ≡ direct（分数），cartesian ≡ cart（Å），两套单位各自等价
        a, _ = apply_ops(st, [{"op": "translate", "vector": [0.1, 0.2, 0.0],
                               "mode": "frac"}])
        b, _ = apply_ops(st, [{"op": "translate", "vector": [0.1, 0.2, 0.0],
                               "mode": "direct"}])
        self.assertEqual(a.frac(), b.frac())
        c, _ = apply_ops(st, [{"op": "translate", "vector": [1.0, 2.0, 0.0],
                               "mode": "cartesian"}])
        d, _ = apply_ops(st, [{"op": "translate", "vector": [1.0, 2.0, 0.0],
                               "mode": "cart"}])
        self.assertEqual(c.frac(), d.frac())


if __name__ == "__main__":
    unittest.main()
