"""rotate_layer 的单元测试（v4.3.0）。

核心断言三条：
1. 刚体性——层内原子两两距离在旋转后逐位不变（MoS2 层内键长 ~2.41/3.12 Å）；
2. 堆叠轴旋转不动层间距——每个原子的分数 z 精确不变；
3. 公度校验——六方晶胞拒绝 30°/45°/90°，绕面内轴只接受 180°。
"""

import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fixtures import Base, MOS2_LAYER2
from vasp_core.errors import StructureError
from vasp_core.poscar import read_poscar, vec_mat
from vasp_core.rotation import (_parse_pivot_component, _resolve_about,
                                _resolve_pivot, normalize_unit,
                                op_rotate_layer, _validate_angle)


def _layer_internal_distances(st, atom_indices):
    """层内原子两两最小镜像距离（Å），排序后返回，用于刚体性断言。"""
    cart = st.cart()
    lat = st.lattice
    idxs = [i - 1 for i in atom_indices]
    out = []
    for i in range(len(idxs)):
        for j in range(i + 1, len(idxs)):
            d = [cart[idxs[i]][k] - cart[idxs[j]][k] for k in range(3)]
            # 最小镜像：分数差折到 [-0.5, 0.5)
            fi = st.frac()[idxs[i]]
            fj = st.frac()[idxs[j]]
            df = [fi[k] - fj[k] for k in range(3)]
            df = [x - round(x) for x in df]
            d = [sum(df[t] * lat[t][k] for t in range(3)) for k in range(3)]
            out.append(round((sum(x * x for x in d)) ** 0.5, 6))
    return sorted(out)


class TestNormalizeUnit(Base):
    def test_aliases(self):
        for raw, want in [("deg", "deg"), ("degree", "deg"), ("degrees", "deg"),
                          ("DEG", "deg"), ("rad", "rad"), ("radian", "rad"),
                          ("radians", "rad")]:
            self.assertEqual(normalize_unit(raw), want, raw)

    def test_bogus(self):
        with self.assertRaises(StructureError) as ctx:
            normalize_unit("grad")
        self.assertIn("unit", str(ctx.exception))


class TestValidateAngle(Base):
    def test_ok(self):
        self.assertAlmostEqual(_validate_angle(60.0, "deg"), 1.0471975512, places=9)
        self.assertAlmostEqual(_validate_angle(3.141592653589793, "rad"), 3.141592653589793)

    def test_bad(self):
        for bad in ["abc", None, float("inf")]:
            with self.assertRaises(StructureError):
                _validate_angle(bad, "deg")


class TestAbout(Base):
    """about 的三种取值与非法值。"""

    def setUp(self):
        super().setUp()
        self.st = read_poscar(self.mos2() / "POSCAR")

    def test_stack_is_reciprocal_normal(self):
        name, vec = _resolve_about("stack", 2, self.st.lattice)
        self.assertEqual(name, "stack")
        # 堆叠轴法向 = 倒格矢方向：与笛卡尔 z 同向（六方 c 沿 z）
        self.assertAlmostEqual(vec[0], 0.0, places=12)
        self.assertAlmostEqual(vec[1], 0.0, places=12)
        self.assertAlmostEqual(abs(vec[2]), 1.0, places=12)

    def test_inplane_axes(self):
        for letter, idx in (("a", 0), ("b", 1)):
            name, vec = _resolve_about(letter, 2, self.st.lattice)
            self.assertEqual(name, letter)
            lat = self.st.lattice
            v = lat[idx]
            want = [x / (sum(t * t for t in v) ** 0.5) for x in v]
            for k in range(3):
                self.assertAlmostEqual(vec[k], want[k], places=12)

    def test_axis_letter_same_as_stack_rejected(self):
        with self.assertRaises(StructureError) as ctx:
            _resolve_about("c", 2, self.st.lattice)
        self.assertIn("堆叠轴", str(ctx.exception))

    def test_bad_letter(self):
        with self.assertRaises(StructureError):
            _resolve_about("d", 2, self.st.lattice)


class TestPivot(Base):
    def setUp(self):
        super().setUp()
        self.st = read_poscar(self.mos2() / "POSCAR")

    def test_variants(self):
        # _resolve_pivot 接收晶格（不收 Structure）
        self.assertEqual(_resolve_pivot("center", self.st.lattice)[0], "center")
        self.assertEqual(_resolve_pivot("origin", self.st.lattice), ("origin", [0.0, 0.0, 0.0]))
        self.assertEqual(_resolve_pivot("cell", self.st.lattice)[0], "origin")
        self.assertEqual(_resolve_pivot(None, self.st.lattice), ("center", None))  # 默认值
        kind, p = _resolve_pivot([0.5, "1/3", 0.5], self.st.lattice)
        self.assertEqual(kind, "point")
        want = vec_mat([0.5, 1.0 / 3.0, 0.5], self.st.lattice)
        for a, b in zip(p, want):
            self.assertAlmostEqual(a, b, places=10)

    def test_bad(self):
        for bad in ("middle",):
            with self.assertRaises(StructureError):
                _resolve_pivot(bad, self.st.lattice)
        with self.assertRaises(StructureError):
            _resolve_pivot([0.5, 0.5], self.st.lattice)   # 少一个分量
        with self.assertRaises(StructureError):
            _parse_pivot_component("1/0")                 # 分母 0
        with self.assertRaises(StructureError):
            _parse_pivot_component("abc")


class TestRotateStack(Base):
    """绕堆叠轴：刚体、层高不变、公度角、支点语义。"""

    def setUp(self):
        super().setUp()
        self.st = read_poscar(self.mos2() / "POSCAR")

    def test_60_deg_is_rigid_and_keeps_heights(self):
        before = _layer_internal_distances(self.st, MOS2_LAYER2)
        z_before = [f[2] for f in self.st.frac()]
        new, detail = op_rotate_layer(self.st, "top", 60.0)
        after = _layer_internal_distances(new, MOS2_LAYER2)
        self.assertEqual(before, after)                 # 刚体：层内距离逐位不变
        z_after = [f[2] for f in new.frac()]
        for a, b in zip(z_before, z_after):
            self.assertAlmostEqual(a, b, places=10)     # 层间距不变
        self.assertIn("60", detail)
        self.assertIn("层间距不变", detail)
        self.assertNotIn("重叠警告", detail)

    def test_60_deg_changes_registry(self):
        new, _ = op_rotate_layer(self.st, "top", 60.0)
        changed = any(abs(a[k] - b[k]) > 1e-9
                      for a, b in zip(self.st.frac(), new.frac()) for k in range(3))
        self.assertTrue(changed)
        for f in new.frac():
            for x in f:
                self.assertGreaterEqual(x, 0.0)
                self.assertLess(x, 1.0)                 # 已折回 [0,1)

    def test_zero_and_full_turn_noop(self):
        for ang in (0.0, 360.0):
            new, detail = op_rotate_layer(self.st, "top", ang)
            self.assertEqual(new.frac(), self.st.frac())
            self.assertIn("结构未变化", detail)

    def test_non_commensurate_rejected(self):
        for ang in (30.0, 45.0, 90.0):
            with self.assertRaises(StructureError) as ctx:
                op_rotate_layer(self.st, "top", ang)
            self.assertIn("公度", str(ctx.exception))

    def test_negative_commensurate_ok(self):
        new, _ = op_rotate_layer(self.st, "top", -60.0)
        self.assertEqual(len(new.species), len(self.st.species))

    def test_pivot_variants_differ(self):
        c, _ = op_rotate_layer(self.st, "top", 60.0, pivot="center")
        o, _ = op_rotate_layer(self.st, "top", 60.0, pivot="origin")
        p, _ = op_rotate_layer(self.st, "top", 60.0, pivot=[0.0, 0.0, 0.5])
        fr = [s.frac() for s in (c, o, p)]
        self.assertFalse(all(f1 == f2 for f1, f2 in [(fr[0], fr[1]), (fr[0], fr[2])]))

    def test_flags_and_input_untouched(self):
        snapshot = copy.deepcopy(self.st)
        new, _ = op_rotate_layer(self.st, "top", 60.0)
        self.assertEqual(new.flags, self.st.flags)
        self.assertEqual(self.st.frac(), snapshot.frac())

    def test_all_layers_rejected(self):
        with self.assertRaises(StructureError) as ctx:
            op_rotate_layer(self.st, [1, 2], 60.0)
        self.assertIn("全部", str(ctx.exception))

    def test_bad_layers(self):
        for bad in ("middle", 0, 3, True):
            with self.assertRaises(StructureError):
                op_rotate_layer(self.st, bad, 60.0)

    def test_bad_unit(self):
        with self.assertRaises(StructureError):
            op_rotate_layer(self.st, "top", 60.0, unit="grad")

    def test_bad_pivot(self):
        with self.assertRaises(StructureError):
            op_rotate_layer(self.st, "top", 60.0, pivot="corner")


class TestFlip(Base):
    """绕面内轴 180° 翻层（Janus 场景）：其他角度必须拒绝。"""

    def setUp(self):
        super().setUp()
        self.st = read_poscar(self.mos2() / "POSCAR")

    def test_flip_about_a_180(self):
        z_before = [f[2] for f in self.st.frac()]
        new, detail = op_rotate_layer(self.st, "top", 180.0, about="a")
        z_after = [f[2] for f in new.frac()]
        # 底层（1 基 2,5,6 → 0 基 1,4,5）纹丝不动
        for i in (1, 4, 5):
            self.assertAlmostEqual(z_before[i], z_after[i], places=10)
        # 顶层高度确实变了（镜像）
        self.assertNotAlmostEqual(z_before[0], z_after[0], places=6)
        self.assertIn("180", detail)
        self.assertIn("镜像", detail)
        # 刚体性
        before = _layer_internal_distances(self.st, MOS2_LAYER2)
        after = _layer_internal_distances(new, MOS2_LAYER2)
        self.assertEqual(before, after)

    def test_flip_about_b_180_ok(self):
        new, _ = op_rotate_layer(self.st, "top", 180.0, about="b")
        self.assertEqual(len(new.species), len(self.st.species))

    def test_inplane_non_180_rejected(self):
        for ang in (60.0, 90.0, 120.0):
            with self.assertRaises(StructureError) as ctx:
                op_rotate_layer(self.st, "top", ang, about="a")
            self.assertIn("180", str(ctx.exception))


class TestRecipeIntegration(Base):
    """配方层：白名单、参数透传、错误消息。"""

    def setUp(self):
        super().setUp()
        self.st = read_poscar(self.mos2() / "POSCAR")

    def test_apply_ops_minimal(self):
        from vasp_core.recipe import apply_ops
        new, log = apply_ops(self.st, [{"op": "rotate_layer", "layers": "top", "angle": 60}])
        self.assertIn("rotate_layer", log[0]["op"])
        self.assertIn("60", log[0]["detail"])

    def test_apply_ops_full_params(self):
        from vasp_core.recipe import apply_ops
        new, log = apply_ops(self.st, [{
            "op": "rotate_layer", "layers": [2], "angle": 180,
            "axis": "c", "about": "a", "pivot": [0.5, "1/3", 0.5],
            "unit": "deg", "method": "plane", "tol": 2.0}])
        self.assertIn("翻转 180°", log[0]["detail"])

    def test_whitelist_rejects_unknown_field(self):
        from vasp_core.recipe import _parse_ops
        from vasp_core.errors import InputError
        with self.assertRaises(InputError) as ctx:
            _parse_ops([{"op": "rotate_layer", "layers": "top", "angle": 60, "bogus": 1}])
        self.assertIn("bogus", str(ctx.exception))

    def test_whitelist_requires_angle_and_layers(self):
        from vasp_core.recipe import _parse_ops
        from vasp_core.errors import InputError
        with self.assertRaises(InputError) as ctx:
            _parse_ops([{"op": "rotate_layer", "layers": "top"}])
        self.assertIn("angle", str(ctx.exception))
        with self.assertRaises(InputError):
            _parse_ops([{"op": "rotate_layer", "angle": 60}])
