#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""layers.py —— 二维滑移铁电前处理：层识别与层间平移（v4.2.0，纯标准库）。

为什么要单独一个模块，而不是塞进 poscar.py：
  【做】"层"是比"原子"高一层的概念：先把原子按堆垛方向聚成原子面，
        再把成键（或间隙够小）的原子面合并成范德华层，最后只平移选中的层
  【因】二维滑移铁电计算要扫"一层相对另一层滑了多少"，op_translate 是整体平移，
        会连真空里的参考系一起动，没法做层间相对位移
  【坑】分层有三个经典错误：
        1) z≈0 和 z≈1 的原子其实是同一层（周期性边界）——必须先在环上"剪开"；
        2) MoS2 的 S-Mo-S 是 3 个原子面但算 1 个材料层——按层内间距去重会把
           一个层拆成三份，平移时只动了 S 平面，结构直接废掉；
        3) 斜晶胞里"沿 c 方向平移"和"保持层间距不变"不是一回事——
           层间距是沿倒格矢 b_c 方向量的，平移矢量必须垂直于 b_c 才严格不动层间距
  【替】pymatgen 有 SpacegroupAnalyzer / SiteCollection 分层，但目标机 RHEL6.5
        无第三方库，且"层"对滑移计算来说必须有明确可控的语义（auto/plane 两档）

算法总览（detect_layers）：
  1) 原子沿轴 k 的分数坐标 q = frac[k] % 1.0，投影高度 h = q * d_k，
     其中 d_k = 1/|b_k| 是 (k 轴) 晶面族的垂直面间距，b_k 是 inv(lattice) 的第 k 列；
  2) 周期剪开：把 q 排序，算 m-1 个相邻间隙 + 1 个环回间隙，在**最大**间隙里剪一刀，
     所有 q' = (q - 切口) % 1 之后保证线性单调——原子正好跨 z=0/1 时不会被劈成两层；
  3) 原子面聚类：相邻 q' 间隙 > PLANE_TOL/d 开新面（PLANE_TOL=0.35 Å，容得下层内褶皱）；
  4) 原子面合并成层，两种方式可切换：
     - method="auto"（默认）：相邻面之间只要有**任意一对原子**的三维最小镜像距离
       < 1.2×(r_i+r_j)（Cordero 2008 共价半径）就算成键，连通的面并成一层。
       MoS2 的 S-Mo(1.55 Å) 会合并，层间 S-S(3.09 Å) 不会——自动得到正确的层数；
     - method="plane"（手动）：相邻面间隙 ≤ tol（默认 2.0 Å）就合并，不查化学键。
       元素不在半径表里、或想自己控制"多近算同一层"时用这个；
  5) 层按剪开后的高度从低到高编号 1..n（1=bottom，n=top），
     层间间隙用相邻层的 h_min/h_max 差（面与面之间必然有序），环回间隙是真空。

op_shift_layer 的平移几何：
  - mode="direct"：shift=[u,v] 直接加到两个面内**分数**分量上。
    Δf = (u, v, 0) 是精确的（晶格矢量乘 inv(lattice) = 单位向量），
    所以任何晶胞（包括斜的）层间距都严格不变；
  - mode="cart"：shift=[s0,s1] 是 Å。构造面内正交基：
    e2 = b_k/|b_k|（垂直于层面），e1 = 第一个面内晶格矢量在 ⊥e2 平面上的投影。
    Δr = s0·e1 + s1·e2 与 b_k 点乘恒为 0，所以 Δf[k] = 0 精确成立——
    层间距严格不变。（对正交/六方晶胞，b_k 与 c 同向，结果与"垂直于 c 平移"一致。）
  平移只改选中层原子的分数坐标，然后 % 1.0 折回；晶格、元素、原子顺序、
  Selective flags、速度块全部不动（刚体平移不需要 _regroup）。

安全网：平移后算"移动层 × 未动层"的三维最小镜像最近距离（沿轴分量 |Δh|>6 Å 的对
  直接跳过），写进返回说明；< 0.8 Å 时附上重叠警告。只有一层 / 选了全部层 /
  元素缺半径 / 参数非法，一律报错而不是猜。
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
from dataclasses import dataclass, field

from .errors import PrepError, StructureError
from .poscar import (Structure, inv3, normalize_mode, read_poscar,
                     vec_add, vec_len, vec_mat, vec_scale)

# ---------------------------------------------------------------------------
# 常量与共价半径（Cordero et al., Dalton Trans. 2008）
# ---------------------------------------------------------------------------

PLANE_TOL = 0.35      # Å：原子面聚类阈值（层内褶皱超过它才会被拆成两个面）
BOND_FACTOR = 1.2     # 成键判据：距离 < 1.2×(r_i+r_j) 算成键
PLANE_GAP_DEFAULT = 2.0   # method="plane" 的默认合并阈值（Å）：MoS2 层内 1.55、层间 3.09
TOL_MIN, TOL_MAX = 0.2, 10.0   # tol 的允许范围，防手滑
COLLISION_SCAN = 6.0  # Å：碰撞检查时沿轴分量超过它就跳过（别扫真空对岸）
COLLISION_WARN = 0.8  # Å：最近距离低于它就警告原子重叠
NO_VACUUM_HINT = 5.0  # Å：环回（真空）间隙小于它就提醒"切口可能落在层内"

_AXIS_LETTERS = ("a", "b", "c")

COVALENT_RADII: dict[str, float] = {
    "H": 0.31, "He": 0.28,
    "Li": 1.28, "Be": 0.96, "B": 0.84, "C": 0.76, "N": 0.71, "O": 0.66,
    "F": 0.57, "Ne": 0.58,
    "Na": 1.66, "Mg": 1.41, "Al": 1.21, "Si": 1.11, "P": 1.07, "S": 1.05,
    "Cl": 1.02, "Ar": 1.06,
    "K": 2.03, "Ca": 1.76, "Sc": 1.70, "Ti": 1.60, "V": 1.53, "Cr": 1.39,
    "Mn": 1.39, "Fe": 1.32, "Co": 1.26, "Ni": 1.24, "Cu": 1.32, "Zn": 1.22,
    "Ga": 1.22, "Ge": 1.20, "As": 1.19, "Se": 1.20, "Br": 1.20, "Kr": 1.16,
    "Rb": 2.20, "Sr": 1.95, "Y": 1.90, "Zr": 1.75, "Nb": 1.64, "Mo": 1.54,
    "Tc": 1.47, "Ru": 1.46, "Rh": 1.42, "Pd": 1.39, "Ag": 1.45, "Cd": 1.44,
    "In": 1.42, "Sn": 1.39, "Sb": 1.39, "Te": 1.38, "I": 1.39, "Xe": 1.40,
    "Cs": 2.44, "Ba": 2.15,
    "La": 2.07, "Ce": 2.04, "Pr": 2.03, "Nd": 2.01, "Pm": 1.99, "Sm": 1.98,
    "Eu": 1.98, "Gd": 1.96, "Tb": 1.94, "Dy": 1.92, "Ho": 1.92, "Er": 1.89,
    "Tm": 1.90, "Yb": 1.87, "Lu": 1.87,
    "Hf": 1.61, "Ta": 1.43, "W": 1.62, "Re": 1.51, "Os": 1.44, "Ir": 1.41,
    "Pt": 1.36, "Au": 1.36, "Hg": 1.32,
    "Tl": 1.45, "Pb": 1.46, "Bi": 1.48, "Po": 1.40, "At": 1.50, "Rn": 1.50,
    "Fr": 2.60, "Ra": 2.21, "Ac": 2.15, "Th": 2.06, "Pa": 2.00, "U": 1.96,
    "Np": 1.90, "Pu": 1.87,
}


# ---------------------------------------------------------------------------
# 参数归一化
# ---------------------------------------------------------------------------

def normalize_axis(axis) -> int:
    """把 axis 归一成 0/1/2；接受 0/1/2 或 "a"/"b"/"c"（大小写不敏感）。"""
    if isinstance(axis, bool):
        raise StructureError(f"axis 只能是 0/1/2 或 a/b/c，收到 {axis!r}")
    if isinstance(axis, int):
        if axis in (0, 1, 2):
            return axis
        raise StructureError(f"axis 只能是 0/1/2 或 a/b/c，收到 {axis!r}")
    if isinstance(axis, str):
        s = axis.strip().lower()
        if s in _AXIS_LETTERS:
            return _AXIS_LETTERS.index(s)
        if s in ("0", "1", "2"):
            return int(s)
        raise StructureError(f"axis 只能是 0/1/2 或 a/b/c，收到 {axis!r}")
    raise StructureError(f"axis 只能是 0/1/2 或 a/b/c，收到 {axis!r}")


def _normalize_method(method) -> str:
    """method 归一：auto / plane（gap 是 plane 的别名）。"""
    s = str(method or "").strip().lower()
    if s == "auto":
        return "auto"
    if s in ("plane", "gap"):
        return "plane"
    raise StructureError("method 只能是 auto（按化学键自动分层）或 plane（按间隙手动分层），"
                         f"收到 {method!r}")


def _resolve_tol(method: str, tol) -> float | None:
    """校验 tol：plane 有默认 2.0；auto 不允许给（避免静默忽略）。"""
    if method == "auto":
        if tol is not None:
            raise StructureError("method=auto 按化学键分层，不接受 tol；"
                                 "要用间隙阈值请改 method='plane'")
        return None
    t = PLANE_GAP_DEFAULT if tol is None else float(tol)
    if not (TOL_MIN <= t <= TOL_MAX):
        raise StructureError(
            f"tol 要在 {TOL_MIN}~{TOL_MAX} Å 之间（太小会把一个层拆成原子面，太大全并成一层），收到 {tol!r}")
    return t


_FRACTION_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*/\s*([+-]?\d+(?:\.\d+)?)$")


def _parse_shift_component(x) -> float:
    """一个位移分量：数字，或 "1/3" 这类分数字符串（1 基外的第 2 种人性化写法）。

    【为什么接受分数】滑移铁电的高对称堆叠位常是 1/3、1/2、2/3；
        "0.333333333" 这种十进制既难写又不精确，直接写 1/3 最不容易错。
    """
    if isinstance(x, str):
        s = x.strip()
        m = _FRACTION_RE.match(s)
        if m:
            den = float(m.group(2))
            if den == 0:
                raise StructureError(f"shift 的分数分母不能是 0，收到 {x!r}")
            return float(m.group(1)) / den
        try:
            return float(s)
        except ValueError:
            raise StructureError(
                f"shift 分量要是数字或分数（如 \"1/3\"、\"-1/6\"、\"0.5\"），收到 {x!r}") from None
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise StructureError(f"shift 只能是数字或分数字符串，收到 {x!r}")
    return float(x)


def _validate_shift(shift) -> list[float]:
    """shift 必须是 2 个分量：数字，或 "1/3" 这类分数字符串。"""
    if not (isinstance(shift, (list, tuple)) and len(shift) == 2):
        raise StructureError(
            f"shift 需要 2 个数（两个面内方向的位移），收到 {shift!r}")
    out: list[float] = []
    for x in shift:
        v = _parse_shift_component(x)
        if not math.isfinite(v):
            raise StructureError(f"shift 必须是有限数，收到 {shift!r}")
        out.append(v)
    return out


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class Layer:
    """一层材料：若干原子面合并的结果。

    atom_indices 是 0 基原子下标（按文件原顺序，升序）；h_* 是沿堆垛方向、
    以切口平面为 0 量的垂直高度（Å），范围 [0, d_axis)。
    """

    index: int                     # 1 基层号（1=bottom，n=top）
    atom_indices: list[int]
    species: list[str]             # 与 atom_indices 对齐
    h_values: list[float]          # Å

    @property
    def natoms(self) -> int:
        return len(self.atom_indices)

    @property
    def formula(self) -> str:
        """按元素首次出现顺序拼化学式，如 Mo2S4；单原子不带数字。"""
        order: list[str] = []
        counts: dict[str, int] = {}
        for sym in self.species:
            if sym not in counts:
                counts[sym] = 0
                order.append(sym)
            counts[sym] += 1
        return "".join(f"{s}{counts[s] if counts[s] > 1 else ''}" for s in order)

    @property
    def h_min(self) -> float:
        return min(self.h_values)

    @property
    def h_max(self) -> float:
        return max(self.h_values)

    @property
    def thickness(self) -> float:
        return self.h_max - self.h_min


@dataclass
class LayerTable:
    """一次分层识别的完整结果（给 op_shift_layer 和网页共用）。"""

    axis: int                  # 0/1/2
    method: str                # auto / plane
    tol: float | None          # 仅 plane 有值
    d_axis: float              # 沿轴晶面族的面间距（Å）
    n_layers: int
    layers: list[Layer]        # 已按 h_min 升序排好，index 1..n
    gaps: list[dict] = field(default_factory=list)   # 相邻层间隙 + 环回（真空）间隙
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """给网页/CLI 的 JSON 形状；原子下标转成 1 基。"""
        return {
            "axis": self.axis,
            "axis_label": _AXIS_LETTERS[self.axis],
            "method": self.method,
            "tol": self.tol,
            "plane_spacing": round(self.d_axis, 4),
            "n_layers": self.n_layers,
            "layers": [{
                "index": lyr.index,
                "natoms": lyr.natoms,
                "formula": lyr.formula,
                "species": sorted(set(lyr.species)),
                "atom_indices": [i + 1 for i in lyr.atom_indices],
                "h_min": round(lyr.h_min, 4),
                "h_max": round(lyr.h_max, 4),
                "thickness": round(lyr.thickness, 4),
                "h_center": round((lyr.h_min + lyr.h_max) / 2.0, 4),
            } for lyr in self.layers],
            "gaps": self.gaps,
            "warnings": list(self.warnings),
        }


# ---------------------------------------------------------------------------
# 分层识别
# ---------------------------------------------------------------------------

def _cut_point(q_sorted: list[float]) -> float:
    """在 q 的"最大环向间隙"里选一个切口值。

    【为什么剪最大间隙】切口必须落在一段没有任何原子的弧上，剪开后所有 q'
        才严格落在 [0, 1-间隙) 里、保持线性有序；最大间隙几乎总是真空
        （或最大的层间隙），绝不会落在原子面内部。
    """
    m = len(q_sorted)
    best_gap, best_cut = -1.0, q_sorted[0]
    for i in range(m):
        low = q_sorted[i]
        high = q_sorted[(i + 1) % m] + (1.0 if i + 1 == m else 0.0)
        gap = high - low
        if gap > best_gap:
            best_gap = gap
            best_cut = low + gap / 2.0   # 切在间隙正中间，两侧各留一半余量
    return best_cut % 1.0


def _min_image_distance(fa: list[float], fb: list[float], lattice) -> float:
    """两个原子（分数坐标）的三维最小镜像距离（Å）。"""
    df = [fb[x] - fa[x] for x in range(3)]
    df = [x - round(x) for x in df]
    return vec_len(vec_mat(df, lattice))


def _bonded(a: int, b: int, fracs: list[list[float]], lattice,
            species: list[str]) -> bool:
    """a、b 两原子是否成键（距离 < 1.2×共价半径之和）。元素缺半径返回 False。"""
    ra = COVALENT_RADII.get(species[a])
    rb = COVALENT_RADII.get(species[b])
    if ra is None or rb is None:
        return False
    return _min_image_distance(fracs[a], fracs[b], lattice) < BOND_FACTOR * (ra + rb)


def detect_layers(st: Structure, axis=2, method: str = "auto", tol=None) -> LayerTable:
    """把结构沿堆垛轴分成"材料层"，返回 LayerTable（只读，不改结构）。

    抛错情形：VASP4 无元素行、axis/method/tol/参数非法、auto 模式遇到
    半径表里没有的元素（提示改用 plane）。
    """
    k = normalize_axis(axis)
    method_n = _normalize_method(method)
    tol_v = _resolve_tol(method_n, tol)

    species = st.atom_species()   # VASP4 会在这里抛"无法知道元素"
    if method_n == "auto":
        missing = sorted({s for s in species if s not in COVALENT_RADII})
        if missing:
            raise StructureError(
                f"共价半径表里没有这些元素：{' '.join(missing)}；"
                f"自动分层没法判断它们跟谁成键。请改用 method='plane'（手动间隙阈值）"
            )

    lattice = st.lattice
    inv = inv3(lattice)
    # 倒格矢 b_k = inv(lattice) 的第 k 列；面间距 d = 1/|b_k|。
    # 【坑】层间距是沿 b_k 方向量的（垂直于等 frac 面），不是沿晶格矢量 c！
    b_axis = [inv[x][k] for x in range(3)]
    d_axis = 1.0 / vec_len(b_axis)

    fracs = st.frac()
    n = len(fracs)
    if n == 0:
        raise StructureError("结构里没有原子，无法分层")

    q = [f[k] % 1.0 for f in fracs]
    cut = _cut_point(sorted(q))
    qh = [(x - cut) % 1.0 for x in q]          # 剪开后全部落在 [0, 1) 且有序
    order = sorted(range(n), key=lambda i: qh[i])
    h = [qh[i] * d_axis for i in range(n)]     # 以切口为 0 的垂直高度（Å）

    # 2) 原子面聚类：按 qh 排序线性扫描，相邻间隙 > PLANE_TOL 就开新面。
    #    剪口两侧的"间隙"已经被最大间隙剪开排除，不会误切原子面。
    t_plane = PLANE_TOL / d_axis
    planes: list[list[int]] = [[]]
    prev: int | None = None
    for idx in order:
        if prev is not None and (qh[idx] - qh[prev]) > t_plane:
            planes.append([])
        planes[-1].append(idx)
        prev = idx

    warnings: list[str] = []

    # 3) 相邻原子面合并成层
    #    auto：任意原子对成键就合并（连通即一层）；
    #    plane：面间隙 ≤ tol 就合并。都只看线性相邻（剪口两侧是真空，永不合并）。
    def _plane_gap(p1: list[int], p2: list[int]) -> float:
        """相邻两个原子面沿轴的间隙（Å）；调用方保证 p2 整体在 p1 上方。"""
        return h[min(p2, key=lambda i: h[i])] - h[max(p1, key=lambda i: h[i])]

    def _planes_bonded(p1: list[int], p2: list[int]) -> bool:
        return any(_bonded(i, j, fracs, lattice, species) for i in p1 for j in p2)

    groups: list[list[int]] = []     # 每层 = 若干连续原子面
    cur: list[list[int]] = [planes[0]]
    for p_next in planes[1:]:
        p_prev = cur[-1]
        ok = (_planes_bonded(p_prev, p_next) if method_n == "auto"
              else _plane_gap(p_prev, p_next) <= tol_v)
        if ok:
            cur.append(p_next)
        else:
            groups.append(cur)
            cur = [p_next]
    groups.append(cur)

    # 4) 组装 Layer：原子下标按文件原顺序排，保证输出稳定
    #    注意 groups 里存的是"原子面列表"（cur = [planes[0]]），要先摊平成原子号
    layer_objs: list[Layer] = []
    for atoms in groups:
        idxs = sorted(idx for plane in atoms for idx in plane)
        layer_objs.append(Layer(index=0, atom_indices=idxs,
                                species=[species[i] for i in idxs],
                                h_values=[h[i] for i in idxs]))
    layer_objs.sort(key=lambda lyr: lyr.h_min)
    for i, lyr in enumerate(layer_objs, 1):
        lyr.index = i

    # 5) 层间间隙：相邻层用 h_max/h_min 差（分层保证有序）；环回间隙是真空
    gaps: list[dict] = []
    for i in range(len(layer_objs) - 1):
        gaps.append({"between": [layer_objs[i].index, layer_objs[i + 1].index],
                     "gap": round(layer_objs[i + 1].h_min - layer_objs[i].h_max, 4)})
    if len(layer_objs) >= 2:
        vacuum = layer_objs[0].h_min + d_axis - layer_objs[-1].h_max
        gaps.append({"between": [layer_objs[-1].index, layer_objs[0].index],
                     "gap": round(vacuum, 4), "vacuum": True})
        if vacuum < NO_VACUUM_HINT:
            warnings.append(
                f"沿 {_AXIS_LETTERS[k]} 方向没有检测到明显真空（最大环回间隙 {vacuum:.2f} Å）；"
                f"切口选在最大间隙处，若结果异常请加真空或改用 method='plane' 并核对层数"
            )

    return LayerTable(axis=k, method=method_n, tol=tol_v, d_axis=d_axis,
                      n_layers=len(layer_objs), layers=layer_objs,
                      gaps=gaps, warnings=warnings)


# ---------------------------------------------------------------------------
# 层间平移算子
# ---------------------------------------------------------------------------

def _select_layers(table: LayerTable, layers) -> list[int]:
    """把 layers 参数归一成 0 基层号列表（升序去重校验）。"""
    n = table.n_layers

    def _as_int(x, what: str) -> int:
        if isinstance(x, bool) or not isinstance(x, int):
            raise StructureError(f"layers 里的 {what} 必须是整数层号（1~{n}），收到 {x!r}")
        return x

    if isinstance(layers, bool):
        raise StructureError(f"layers 只能是层号、层号列表、\"top\" 或 \"bottom\"，收到 {layers!r}")
    if isinstance(layers, int):
        req = [layers]
    elif isinstance(layers, str):
        s = layers.strip().lower()
        if s == "top":
            req = [n]
        elif s == "bottom":
            req = [1]
        else:
            raise StructureError(
                f"layers 只能是层号、层号列表、\"top\" 或 \"bottom\"，收到 {layers!r}")
    elif isinstance(layers, list):
        if not layers:
            raise StructureError("layers 是空的：请至少选一层（1~%d，或 \"top\"/\"bottom\"）" % n)
        req = [_as_int(x, "每一项") for x in layers]
    else:
        raise StructureError(f"layers 只能是层号、层号列表、\"top\" 或 \"bottom\"，收到 {layers!r}")

    if len(set(req)) != len(req):
        raise StructureError(f"layers 里有重复的层号：{req}")
    for x in req:
        if not 1 <= x <= n:
            raise StructureError(f"层号 {x} 越界：当前检测到 {n} 层（1~{n}）")
    out = sorted({x - 1 for x in req})
    if len(out) == n:
        raise StructureError(
            f"选择了全部 {n} 层，等于整体平移；请改用 translate，或只选部分层")
    return out


def _inplane_components(k: int) -> tuple[int, int]:
    """堆垛轴是 k 时，两个面内分数分量的下标。"""
    ip = [i for i in range(3) if i != k]
    return ip[0], ip[1]


def _shift_to_delta(st: Structure, shift: list[float], mode: str, k: int) -> list[float]:
    """把 shift 换成三分量分数增量 df，保证 df[k] == 0（层间距严格不变）。

    direct：shift 就是两个面内分数分量，df[k]=0 天然成立；
    cart：shift 是两个面内方向各平移多少 Å——面内方向取"晶格矢量去掉层法向
          分量"的单位向量（a、b 一般不垂直，这不影响"沿各自方向走多远"的语义，
          与 direct 的"沿 a/b 各走多少分数"一一对应）。两个方向都 ⊥ 层法向，
          因此 Δf[k]=0 精确成立，斜晶胞同样正确（见模块 docstring）。
    """
    if mode == "direct":
        c0, c1 = _inplane_components(k)
        df = [0.0, 0.0, 0.0]
        df[c0], df[c1] = shift
        return df

    # cart
    lattice = st.lattice
    inv = inv3(lattice)
    b_axis = [inv[x][k] for x in range(3)]
    blen = vec_len(b_axis)
    if blen <= 0:
        raise StructureError("晶格退化（倒格矢长度为 0），无法构造面内方向")
    n_hat = vec_scale(b_axis, 1.0 / blen)         # 单位层法向（倒格矢 b_k 方向）
    c0, c1 = _inplane_components(k)
    dirs: list[list[float]] = []
    for ci in (c0, c1):
        a = lattice[ci]                               # 面内晶格矢量
        proj = sum(a[x] * n_hat[x] for x in range(3))
        a_perp = vec_add(a, vec_scale(n_hat, -proj))  # 去掉法向分量
        ln = vec_len(a_perp)
        if ln <= 1e-12:
            raise StructureError(
                f"面内晶格矢量与堆垛方向 {_AXIS_LETTERS[k]} 平行，晶格退化，无法定义面内位移")
        dirs.append(vec_scale(a_perp, 1.0 / ln))
    v = vec_add(vec_scale(dirs[0], shift[0]), vec_scale(dirs[1], shift[1]))
    df = vec_mat(v, inv)
    if abs(df[k]) > 1e-8:   # 理论上恒为 0；走到这里说明数值出了问题
        raise StructureError(
            f"内部错误：cart 平移的堆垛方向分量 {df[k]:.2e} 不为 0（请反馈此错误）")
    df[k] = 0.0
    return df


def _collision_distance(fracs_after: list[list[float]],
                        moved: set[int], lattice, k: int, d_axis: float) -> float | None:
    """移动层与未动层的三维最小镜像最近距离（Å）；没有可比对时返回 None。

    【为什么只查"移动 × 未动"】移动层内部是刚体（内距不变），未动层之间也没变，
        只有这两组之间可能出现新的近距对。
    【为什么沿轴预筛】超胞大时全对比太慢；|Δh|>COLLISION_SCAN 的对不可能是最近对。
        注意 Δh 也做最小镜像——层离自己的周期镜像太近（真空不够）同样会被抓到。
    """
    best: float | None = None
    for i in sorted(moved):
        fi = fracs_after[i]
        for j, fj in enumerate(fracs_after):
            if j in moved:
                continue
            dh = fj[k] - fi[k]
            dh -= round(dh)
            if abs(dh) * d_axis > COLLISION_SCAN:
                continue
            dist = _min_image_distance(fi, fj, lattice)
            if best is None or dist < best:
                best = dist
    return best


def op_shift_layer(st: Structure, layers, shift, axis=2, mode: str = "direct",
                   method: str = "auto", tol=None) -> tuple[Structure, str]:
    """把选中的层沿面内方向刚体平移（二维滑移铁电核心算子）。

    参数：
      layers : 层号（1 基）、层号列表，或 "top"/"bottom"
      shift  : [s0, s1] 两个面内方向的位移
      axis   : 堆垛轴 0/1/2 或 "a"/"b"/"c"，默认 2（c 轴堆垛）
      mode   : direct（分数，默认）/ cart（Å）
      method : auto（按化学键分层，默认）/ plane（按间隙 tol 分层）
      tol    : 仅 method="plane" 使用，默认 2.0 Å

    返回 (新 Structure, 中文说明)；不改入参。
    层号是"执行到这一步时"的分层结果——和其它 op 一样，顺序很重要。
    """
    k = normalize_axis(axis)
    mode_n = normalize_mode(mode)
    method_n = _normalize_method(method)
    tol_v = _resolve_tol(method_n, tol)
    shift_v = _validate_shift(shift)

    table = detect_layers(st, axis=k, method=method_n, tol=tol_v)
    if table.n_layers < 2:
        raise StructureError(
            "只检测到 1 层，无法做层间平移：整体平移请用 translate；"
            "或改用 method='plane' 并调整 tol（MoS2 双层建议 2.0 Å）")
    sel = _select_layers(table, layers)

    new = copy.deepcopy(st)
    fracs_before = st.frac()
    df = _shift_to_delta(st, shift_v, mode_n, k)

    moved: set[int] = set()
    for li in sel:
        moved.update(table.layers[li].atom_indices)

    fracs_after = [list(f) for f in fracs_before]
    for i in moved:
        f = fracs_after[i]
        fracs_after[i] = [(f[0] + df[0]) % 1.0, (f[1] + df[1]) % 1.0, (f[2] + df[2]) % 1.0]
    new.set_frac(fracs_after)   # 只动 coords；flags/velocities/元素/顺序原样

    # 说明文本
    layer_names = []
    for li in sel:
        lyr = table.layers[li]
        layer_names.append(f"第 {lyr.index} 层（{lyr.formula}，{lyr.natoms} 原子）")
    c0, c1 = _inplane_components(k)
    unit = "分数" if mode_n == "direct" else "Å"
    dirs = f"{_AXIS_LETTERS[c0]}/{_AXIS_LETTERS[c1]}"
    amount = f"{shift_v[0]:+.4f}/{shift_v[1]:+.4f}（{unit}，{dirs} 方向）"
    if abs(shift_v[0]) < 1e-12 and abs(shift_v[1]) < 1e-12:
        detail = f"平移量为 0，结构未变化（{'、'.join(layer_names)}）"
    else:
        detail = f"把 {'、'.join(layer_names)} 面内平移 {amount}，已折回 [0,1)"
        mind = _collision_distance(fracs_after, moved,
                                   st.lattice, k, table.d_axis)
        if mind is not None:
            detail += f"；移动层与未动层最近距离 {mind:.2f} Å"
            if mind < COLLISION_WARN:
                detail += (f"；警告：最近距离 {mind:.2f} Å < {COLLISION_WARN} Å，"
                           f"可能出现原子重叠，请检查结构或先加大真空")
    return new, detail


# ---------------------------------------------------------------------------
# 只读 CLI：python -m vasp_core.layers POSCAR [--axis c] [--method auto] [--tol 2.0] [--json]
# ---------------------------------------------------------------------------

def _print_table(t: LayerTable) -> None:
    ax = _AXIS_LETTERS[t.axis]
    extra = f"，tol={t.tol} Å" if t.tol is not None else ""
    print(f"沿 {ax} 方向识别到 {t.n_layers} 层（method={t.method}{extra}，"
          f"面间距 {t.d_axis:.3f} Å）：")
    for lyr in t.layers:
        print(f"  层 {lyr.index}  {lyr.formula:<12s} {lyr.natoms:>4d} 原子  "
              f"h {lyr.h_min:.3f}~{lyr.h_max:.3f} Å（厚 {lyr.thickness:.3f}）")
    for g in t.gaps:
        a, b = g["between"]
        tag = "（真空/环回）" if g.get("vacuum") else ""
        print(f"  间隙 {a}↔{b}: {g['gap']:.3f} Å{tag}")
    for w in t.warnings:
        print(f"  [警告] {w}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m vasp_core.layers",
        description="识别 POSCAR 里的材料层（二维滑移铁电前处理，只读不改文件）")
    p.add_argument("poscar", help="POSCAR 文件路径")
    p.add_argument("--axis", default="c", help="堆垛轴：a/b/c 或 0/1/2（默认 c）")
    p.add_argument("--method", default="auto", choices=["auto", "plane"],
                   help="分层方式：auto=化学键自动（默认），plane=手动间隙阈值")
    p.add_argument("--tol", type=float, default=None,
                   help="plane 模式的合并阈值（Å，默认 2.0）")
    p.add_argument("--json", action="store_true", help="输出 JSON（给程序用）")
    args = p.parse_args(argv)

    st = read_poscar(args.poscar)
    table = detect_layers(st, axis=args.axis, method=args.method, tol=args.tol)
    if args.json:
        print(json.dumps(table.to_dict(), ensure_ascii=False, indent=2))
    else:
        _print_table(table)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PrepError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        sys.exit(exc.code)
