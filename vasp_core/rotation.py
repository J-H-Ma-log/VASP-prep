#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""rotation.py —— 二维滑移铁电前处理：层间旋转（v4.3.0，纯标准库）。

为什么要单独一个模块（和 layers.py 平行，而不是塞进去）：
  【做】滑移铁电的第二类堆叠自由度：把选中的层当刚体，绕堆叠轴法向转
        （高对称堆叠位，如 1H 层的 60° 倍数）或绕面内晶格矢量翻 180°
        （Janus 材料 MoSSe 的 S 面/Se 面朝上朝下互换）。
  【因】VASPilot 的 rotate_structure 是整体旋转（pymatgen
        RotationTransformation），晶格跟着一起转；滑移铁电要的是
        "晶胞不动、只转层"——晶格一动，K 点、应变参考、slab 方向全变。
  【坑】"晶胞不动只转层"有一个绕不过去的数学约束：
        旋转后的两个面内晶格矢量必须还能写成原矢量组的整数组合
        （行列式 ±1），否则层和晶胞不再公度，2D 周期性直接破坏。
        这就是"公度角"：六方晶胞是 60° 的倍数、正交是 90° 的倍数、
        四方是 90° 的倍数。非公度角度一律报错，绝不静默转完拉倒；
        想扫非公度角度请先扩超胞（twist_moire 是后续版本的事）。
  【坑2】绕面内轴只支持 180°：其他角度会把层转出层面平面（层斜着插进
        晶胞），2D 周期性同样破缺；180° 时旋转轴方向的晶格矢量不动，
        层在层面平面内镜像，格子仍是自己的（六方绕 a 翻 180° 实测
        映射矩阵 [[1,0],[1,-1]]，行列式 -1，合法）。

数学（Rodrigues 旋转公式，行矢量约定）：
  轴单位矢量 n、角 θ、支点 p（笛卡尔 Å）：
      v = r - p
      v' = v·cosθ + (n×v)·sinθ + n·(n·v)·(1-cosθ)
      r' = p + v'
  两个轴来源：
      about="stack"：n = 倒格矢 b_k / |b_k|（垂直于等 frac 面——层间距
          沿它量的，不是沿晶格矢量 c；与 layers.py 的约定一致）。
          此时旋转保持每个原子的 frac[k] 精确不变（r'-r ⊥ b_k，展开后
          Δf[k]=0），层间距严格不动；
      about="a"/"b"：n = 第 idx 个晶格矢量的单位向量（idx 必须不是堆叠轴）。
  支点三种：
      pivot="center"：每层绕**自己的**质心转（多选层时各转各的）；
      pivot="origin"：绕晶胞原点（所有选中层共用一个支点）；
      pivot=[fx,fy,fz]：绕该分数坐标点（接受 "1/3" 这类分数字符串）。
      质心用最小镜像算（避免层内原子分数坐标跨 0/1 时质心飞到真空里）。

复用 layers.py 的分层/选层/碰撞检查：分层语义、层号、"移动×未动"最近距离
  全部和 v4.2.0 的平移一模一样，用户不用学第二套概念。
原子数、元素、顺序不变 → Selective flags / 速度块原地跟随，不需要 _regroup。
"""

from __future__ import annotations

import copy
import math
import re

from .errors import StructureError
from .poscar import Structure, inv3, vec_add, vec_len, vec_mat, vec_scale
from .layers import (COLLISION_WARN, _AXIS_LETTERS, _collision_distance,
                     _min_image_distance, _normalize_method, _resolve_tol,
                     _select_layers, detect_layers, normalize_axis)

_ANGLE_EPS = 1e-6      # 公度校验与 180° 判定的数值容差（系数 ~1 的量级）
_INTERNAL_EPS = 1e-8   # 内部自检（理论恒为 0 的量，超出就是 bug）


# ---------------------------------------------------------------------------
# 参数归一化
# ---------------------------------------------------------------------------

def normalize_unit(unit) -> str:
    """角度单位归一：deg（默认）/ rad。"""
    s = str(unit if unit is not None else "deg").strip().lower()
    if s in ("deg", "degree", "degrees"):
        return "deg"
    if s in ("rad", "radian", "radians"):
        return "rad"
    raise StructureError(
        f"unit 只能是 deg（度，默认）或 rad（弧度），收到 {unit!r}")


def _validate_angle(angle, unit_n: str) -> float:
    """angle 必须是有限数字，返回弧度。"""
    if isinstance(angle, bool) or not isinstance(angle, (int, float)):
        raise StructureError(f"angle 必须是数字，收到 {angle!r}")
    v = float(angle)
    if not math.isfinite(v):
        raise StructureError(f"angle 必须是有限数，收到 {angle!r}")
    return math.radians(v) if unit_n == "deg" else v


def _resolve_about(about, k: int, lattice) -> tuple[str, list[float]]:
    """把 about 归一成 ("stack"|"a"|"b"|"c", 单位轴矢量)。

    字母轴取对应晶格矢量的方向（不是分数轴）；字母与堆叠轴相同直接报错，
    避免和 "stack" 语义打架（斜晶胞里 c 矢量方向 ≠ 层法向）。
    """
    s = str(about if about is not None else "stack").strip().lower()
    if s == "stack":
        inv = inv3(lattice)
        b_axis = [inv[x][k] for x in range(3)]
        blen = vec_len(b_axis)
        if blen <= 0:
            raise StructureError("晶格退化（倒格矢长度为 0），无法确定层法向")
        return "stack", vec_scale(b_axis, 1.0 / blen)
    if s in _AXIS_LETTERS:
        idx = _AXIS_LETTERS.index(s)
        if idx == k:
            raise StructureError(
                f"about={s} 与堆叠轴相同：绕堆叠方向旋转请用 about='stack'（层面法向）")
        a = lattice[idx]
        alen = vec_len(a)
        if alen <= 0:
            raise StructureError(f"晶格矢量 {_AXIS_LETTERS[idx]} 长度为 0，晶格退化")
        return s, vec_scale(a, 1.0 / alen)
    raise StructureError(
        'about 只能是 "stack"（绕层面法向旋转，默认）或 "a"/"b"/"c"'
        f"（绕第 1/2/3 个晶格矢量方向翻转 180°），收到 {about!r}")


def _parse_pivot_component(x) -> float:
    """支点的分数分量：数字，或 "1/3" 这类分数字符串（与 shift 的写法一致）。"""
    if isinstance(x, str):
        s = x.strip()
        m = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*/\s*([+-]?\d+(?:\.\d+)?)$", s)
        if m:
            den = float(m.group(2))
            if den == 0:
                raise StructureError(f"pivot 的分数分母不能是 0，收到 {x!r}")
            return float(m.group(1)) / den
        try:
            return float(s)
        except ValueError:
            raise StructureError(
                f"pivot 分量要是数字或分数（如 \"1/3\"、\"0.25\"），收到 {x!r}") from None
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise StructureError(
            f"pivot 分量要是数字或分数（如 \"1/3\"、\"0.25\"），收到 {x!r}")
    v = float(x)
    if not math.isfinite(v):
        raise StructureError(f"pivot 必须是有限数，收到 {x!r}")
    return v


def _resolve_pivot(pivot, lattice) -> tuple[str, list[float] | None]:
    """把 pivot 归一成 ("center"|"origin"|"point", 笛卡尔支点或 None)。"""
    if pivot is None:
        return "center", None
    if isinstance(pivot, str):
        s = pivot.strip().lower()
        if s == "center":
            return "center", None
        if s in ("origin", "cell", "原点"):
            return "origin", [0.0, 0.0, 0.0]
        raise StructureError(
            'pivot 只能是 "center"（层质心，默认）、"origin"（晶胞原点）'
            f"或分数坐标 [fx,fy,fz]，收到 {pivot!r}")
    if isinstance(pivot, (list, tuple)) and len(pivot) == 3:
        f = [_parse_pivot_component(x) for x in pivot]
        return "point", vec_mat(f, lattice)
    raise StructureError(
        'pivot 只能是 "center"（层质心，默认）、"origin"（晶胞原点）'
        f"或分数坐标 [fx,fy,fz]，收到 {pivot!r}")


# ---------------------------------------------------------------------------
# 旋转数学
# ---------------------------------------------------------------------------

def _cross(u: list[float], v: list[float]) -> list[float]:
    return [u[1] * v[2] - u[2] * v[1],
            u[2] * v[0] - u[0] * v[2],
            u[0] * v[1] - u[1] * v[0]]


def _dot(u: list[float], v: list[float]) -> float:
    return u[0] * v[0] + u[1] * v[1] + u[2] * v[2]


def _rodrigues(v: list[float], n: list[float], theta: float) -> list[float]:
    """把矢量 v 绕单位轴 n 转 theta（行矢量约定，Rodrigues 公式）。"""
    s, c = math.sin(theta), math.cos(theta)
    nv = _cross(n, v)
    dn = _dot(n, v)
    return [v[x] * c + nv[x] * s + n[x] * dn * (1.0 - c) for x in range(3)]


def _check_commensurate(lattice, k: int, n: list[float], theta: float,
                        deg: float) -> None:
    """公度校验：旋转后的两个面内晶格矢量必须是原格子的整数组合（|det|=1）。

    晶胞不动只转层时，层平面内的周期性 {a_i, a_j} 被旋转映射成 {a_i', a_j'}；
    它们必须仍张成同一个 2D 格子，否则"转完的层"和晶胞对不上，VASP 一算就错。
    顺带自检：stack 旋转后 f[k] 应恒为 0（轴 ⊥ 层面），超出容差说明内部出错。
    """
    ip = [i for i in range(3) if i != k]
    inv = inv3(lattice)
    mat: list[list[float]] = []
    for ci in ip:
        a = lattice[ci]
        a2 = _rodrigues(a, n, theta)
        f = vec_mat(a2, inv)          # 旋转后矢量在原格子下的分数系数
        if abs(f[k]) > _INTERNAL_EPS:
            raise StructureError(
                f"内部错误：旋转后面内晶格矢量的堆垛分量 {f[k]:.2e} 不为 0（请反馈此错误）")
        mat.append(f)
    for row, ci in zip(mat, ip):
        bad = [(x, abs(x - round(x))) for x in (row[ip[0]], row[ip[1]])
               if abs(x - round(x)) > _ANGLE_EPS]
        if bad:
            c0, c1 = row[ip[0]], row[ip[1]]
            raise StructureError(
                f"旋转 {deg:g}° 不是公度角：面内晶格矢量 {_AXIS_LETTERS[ci]} 旋转后映射为 "
                f"{c0:.4g}·{_AXIS_LETTERS[ip[0]]} + {c1:.4g}·{_AXIS_LETTERS[ip[1]]}，"
                "不是原格子的整数组合——晶胞不动只转层会破坏二维周期性。"
                "六方晶胞的公度角是 60° 的倍数，正交/四方晶胞是 90° 的倍数；"
                "请改用公度角，或先把晶胞扩成能容纳该角度的超胞")
    det = mat[0][ip[0]] * mat[1][ip[1]] - mat[0][ip[1]] * mat[1][ip[0]]
    if abs(abs(det) - 1.0) > _ANGLE_EPS:
        raise StructureError(
            f"旋转 {deg:g}° 的面内映射行列式 {det:.4g} ≠ ±1（面积变了），不是公度角；"
            "请改用 60°/90°/120°/180° 等公度角，或先扩超胞")


def _layer_centroid(fracs: list[list[float]], idxs: list[int],
                    lattice, inv) -> list[float]:
    """一层的质心（笛卡尔），用最小镜像避免跨 0/1 的分数坐标把质心算飞。"""
    r0 = vec_mat(fracs[idxs[0]], lattice)
    acc = [0.0, 0.0, 0.0]
    for i in idxs:
        ri = vec_mat(fracs[i], lattice)
        f = vec_mat([ri[x] - r0[x] for x in range(3)], inv)
        f = [x - round(x) for x in f]                      # 最小镜像
        acc = vec_add(acc, vec_mat(f, lattice))
    return vec_add(r0, vec_scale(acc, 1.0 / len(idxs)))


# ---------------------------------------------------------------------------
# 层间旋转算子
# ---------------------------------------------------------------------------

def op_rotate_layer(st: Structure, layers, angle, axis=2, about: str = "stack",
                    pivot="center", unit: str = "deg", method: str = "auto",
                    tol=None) -> tuple[Structure, str]:
    """把选中的层当刚体旋转（二维滑移铁电第二类堆叠自由度）。

    参数：
      layers : 层号（1 基）、层号列表，或 "top"/"bottom"
      angle  : 旋转角（数字；配合 unit）
      axis   : 堆叠轴 0/1/2 或 "a"/"b"/"c"，默认 2（c 轴堆垛）
      about  : "stack"（绕层面法向转任意公度角，默认）
               / "a"/"b"/"c"（绕面内晶格矢量方向翻转 180°，Janus 翻层用）
      pivot  : "center"（每层绕自己质心，默认）/ "origin"（晶胞原点）
               / [fx,fy,fz]（分数坐标点，接受 "1/3" 这类分数）
      unit   : deg（默认）/ rad
      method : auto（按化学键分层，默认）/ plane（按间隙 tol 分层）
      tol    : 仅 method="plane" 使用，默认 2.0 Å

    返回 (新 Structure, 中文说明)；不改入参。
    公度约束：晶胞不动只转层，角度必须是公度角（六方 60° 倍数、
    正交/四方 90° 倍数）；绕面内轴只支持 180°（或 360° 的倍数=不变）。
    层号是"执行到这一步时"的分层结果——和其它 op 一样，顺序很重要。
    """
    k = normalize_axis(axis)
    unit_n = normalize_unit(unit)
    theta = _validate_angle(angle, unit_n)
    method_n = _normalize_method(method)
    tol_v = _resolve_tol(method_n, tol)
    about_n, n_hat = _resolve_about(about, k, st.lattice)
    pivot_kind, pivot_point = _resolve_pivot(pivot, st.lattice)

    deg = math.degrees(theta)

    table = detect_layers(st, axis=k, method=method_n, tol=tol_v)
    if table.n_layers < 2:
        raise StructureError(
            "只检测到 1 层，无法做层间旋转：请先准备双层/多层结构；"
            "或改用 method='plane' 并调整 tol（MoS2 双层建议 2.0 Å）")
    sel = _select_layers(table, layers)

    # 绕面内轴只支持 180°（360° 倍数=不变也放行）：其他角度层会转出层面平面
    deg_mod = deg % 360.0
    if about_n != "stack" and not (abs(deg_mod - 180.0) < _ANGLE_EPS
                                   or abs(deg_mod) < _ANGLE_EPS):
        raise StructureError(
            f"绕面内轴 {about_n} 只支持 180° 翻层（收到 {deg:g}°）："
            "其他角度会把层转出层面平面，破坏二维周期性")

    # 公度校验（对 stack 与面内轴都成立；0°/360° 自然通过）
    _check_commensurate(st.lattice, k, n_hat, theta, deg)

    # θ ≡ 0 (mod 360°)：恒等旋转，直接原样返回
    if abs(math.sin(theta)) < _INTERNAL_EPS and math.cos(theta) > 0:
        layer_names = [f"第 {table.layers[li].index} 层" for li in sel]
        return copy.deepcopy(st), (
            f"旋转角 {deg:g}° 等价于 360° 的整数倍，结构未变化（{'、'.join(layer_names)}）")

    fracs = st.frac()
    inv = inv3(st.lattice)
    lattice = st.lattice

    moved: set[int] = set()
    for li in sel:
        moved.update(table.layers[li].atom_indices)

    fracs_after = [list(f) for f in fracs]
    for li in sel:
        idxs = table.layers[li].atom_indices
        p = (_layer_centroid(fracs, idxs, lattice, inv) if pivot_kind == "center"
             else pivot_point)
        for i in idxs:
            r = vec_mat(fracs[i], lattice)
            v = [r[x] - p[x] for x in range(3)]
            r2 = _rodrigues(v, n_hat, theta)
            fracs_after[i] = vec_mat([p[x] + r2[x] for x in range(3)], inv)

    # stack 旋转自检：frac[k] 理论上精确不变（r'-r ⊥ b_k）
    if about_n == "stack":
        for i in sorted(moved):
            dfk = fracs_after[i][k] - fracs[i][k]
            if abs(dfk) > _INTERNAL_EPS:
                raise StructureError(
                    f"内部错误：stack 旋转的堆垛分量变化 {dfk:.2e} 不为 0（请反馈此错误）")

    fracs_after = [[x % 1.0 for x in f] for f in fracs_after]
    new = copy.deepcopy(st)
    new.set_frac(fracs_after)   # 只动 coords；flags/velocities/元素/顺序原样

    # 说明文本（与 op_shift_layer 同风格）
    layer_names = [f"第 {table.layers[li].index} 层（{table.layers[li].formula}，"
                   f"{table.layers[li].natoms} 原子）" for li in sel]
    if about_n == "stack":
        rot_desc = f"绕堆叠轴 {_AXIS_LETTERS[k]} 的法向旋转 {deg:g}°"
    else:
        rot_desc = f"绕面内晶格矢量 {about_n} 方向翻转 180°"
    if pivot_kind == "center":
        pivot_desc = "支点：层质心"
    elif pivot_kind == "origin":
        pivot_desc = "支点：晶胞原点"
    else:
        pv = pivot_point
        # 支点的分数坐标回读（p = f @ lattice → f = p @ inv）
        fp = vec_mat(pv, inv)
        pivot_desc = ("支点：分数 ({:.4g}, {:.4g}, {:.4g})".format(
            fp[0] % 1.0, fp[1] % 1.0, fp[2] % 1.0))
    detail = f"把 {'、'.join(layer_names)} {rot_desc}（{pivot_desc}），已折回 [0,1)"
    if about_n == "stack":
        detail += "；层间距不变"
    else:
        detail += "；层高度已镜像，请核对层间距与真空"
    mind = _collision_distance(fracs_after, moved, lattice, k, table.d_axis)
    if mind is not None:
        detail += f"；移动层与未动层最近距离 {mind:.2f} Å"
        if mind < COLLISION_WARN:
            detail += (f"；警告：最近距离 {mind:.2f} Å < {COLLISION_WARN} Å，"
                       f"可能出现原子重叠，请检查结构或先加大真空")
    return new, detail
