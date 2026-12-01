#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""workspace.py —— 智能体模式的暂存工作区（v4.4.0）。

它做什么
--------
把源目录里的 POSCAR / INCAR / KPOINTS 复制一份到 `.tmp_agent/<会话>/workspace/`，
智能体的所有编辑（施加 ops、改 INCAR 键、改 KPOINTS、整文替换）都只发生在这份
副本上；**源目录从头到尾只读**。最终落盘由 commit() 完成：目标目录必须不存在，
绝不覆盖。

【为什么要有暂存层】
    模型是多轮干活的：改一步看一步。如果每一步都直接写用户目录，
    一次幻觉就能毁掉原始数据。暂存层让"改错"只毁副本，
    用户看到满意的结果才点写入——和网页预览→写入是同一套哲学。

【与 recipe 路径的关系】
    结构操作直接复用 recipe.apply_ops（同一套算子、同一套报错），
    这里不复制第二套物理逻辑；INCAR/KPOINTS 的解析与校验复用
    incar.py / kpoints.py 已有函数。

【与 recipe 白名单的关系（重要，v4.4.0 设计决定）】
    recipe 路径对未知 INCAR 键是硬拒（build_incar 抛 PolicyError），这个行为
    保持不变；本模块面向智能体改**已有文件**，允许未知键写入但必须产生 WARN
    （"不在常用表里，请确认拼写"）——VASP 对未知键只打 WARNING 然后忽略，
    静默无效比报错更危险，所以宁可吵。危险键（DFT+U/电荷/泛函类）仍然默认拒绝。
"""

from __future__ import annotations

import difflib
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import FileConflict, InputError, PolicyError, StructureError
from .incar import (
    DANGEROUS_KEYS,
    INCAR_TYPES,
    DEFAULT_INCAR,
    build_incar,
    check_consistency,
    incar_dict,
    parse_incar,
    render_incar,
    upsert,
)
from .kpoints import check_kpoints, from_recipe, parse_kpoints_text, render_kpoints
from .poscar import Structure, read_poscar, read_poscar_text, write_poscar, write_poscar_text
from .recipe import apply_ops as core_apply_ops

__all__ = ["Workspace", "create", "AGENTS_TMP"]

# 智能体会话的暂存根目录：与 tools.py 的 .tmp_build 同级、同哲学——
# 集中在一个可整目录清理的位置，不散落系统临时目录。
AGENTS_TMP = Path(__file__).resolve().parent.parent / ".tmp_agent"

FILE_NAMES = ("POSCAR", "INCAR", "KPOINTS")

_MAX_DIFF_LINES = 160  # 返回给模型的 diff 上限：太长会挤爆小模型上下文


@dataclass
class Workspace:
    """一个智能体会话的暂存文件集。

    dir/ 下放着正在编辑的副本；originals 记录会话开始时源目录的文本，
    用于生成"从头到现在"的 diff（内存持有，文本量只有几百 KB）。
    """

    session_id: str
    source: Path
    dir: Path
    originals: dict[str, str] = field(default_factory=dict)

    # ---- 基础 ----

    def has(self, name: str) -> bool:
        return (self.dir / name.upper()).exists()

    def read_text(self, name: str) -> str:
        name = _check_name(name)
        if not self.has(name):
            raise StructureError(f"暂存区没有 {name}（源目录里也不存在）")
        return (self.dir / name).read_text(encoding="utf-8-sig", errors="replace")

    def structure(self) -> Structure:
        """当前暂存 POSCAR 的结构（必有：建会话时校验过）。"""
        return read_poscar(self.dir / "POSCAR")

    def incar_text(self) -> str:
        """当前 INCAR 文本；没有就生成内置默认底稿并落盘（幂等）。"""
        if self.has("INCAR"):
            return self.read_text("INCAR")
        st = self.structure()
        text, _changes, _issues, _lines = build_incar(
            base_text=None, preset=None, overrides={}, natoms=st.natoms)
        (self.dir / "INCAR").write_text(text, encoding="utf-8")
        self.originals.setdefault("INCAR", "")
        return text

    def diff_for(self, name: str) -> str:
        """某个文件"会话开始时 → 现在"的 unified diff（有变化才返回）。"""
        name = _check_name(name)
        before = self.originals.get(name)
        if before is None:
            return ""  # 会话开始时就没有这个文件：不是 diff，是"新增"，说明里讲
        if not self.has(name):
            return ""  # 理论上不会删文件；防御
        now = self.read_text(name)
        if before == now:
            return ""
        dl = list(difflib.unified_diff(
            before.splitlines(), now.splitlines(),
            fromfile=f"源目录/{name}", tofile=f"暂存/{name}", lineterm="", n=2))
        if len(dl) > _MAX_DIFF_LINES:
            dl = dl[:_MAX_DIFF_LINES] + [f"…（diff 共 {len(dl)} 行，已截断）"]
        return "\n".join(dl)

    def changed_files(self) -> list[str]:
        """相对源目录发生变化的文件名列表（含新增）。"""
        out: list[str] = []
        for name in FILE_NAMES:
            if not self.has(name):
                continue
            before = self.originals.get(name)
            if before is None or before != self.read_text(name):
                out.append(name)
        return out


# ---------------------------------------------------------------------------
# 会话创建
# ---------------------------------------------------------------------------

def create(source: str | Path, session_id: str) -> Workspace:
    """从源目录建暂存工作区。POSCAR 必须存在；INCAR/KPOINTS 有就复制。

    【为什么 POSCAR 必须存在】智能体的一切结构操作都以它为起点；没有结构
            就没有"前处理"，此时应该走数据库下载建结构，而不是空手起会话。
    """
    src = Path(source).expanduser()
    if not src.is_dir():
        raise InputError(f"源目录不存在：{src}")
    poscar_src = src / "POSCAR"
    if not poscar_src.exists():
        raise InputError(f"源目录里没有 POSCAR：{src}")

    ws_dir = AGENTS_TMP / session_id / "workspace"
    if ws_dir.exists():  # 会话 id 是 uuid 短码，撞名意味着旧的没清理——清掉重建
        shutil.rmtree(ws_dir)
    ws_dir.mkdir(parents=True)

    ws = Workspace(session_id=session_id, source=src, dir=ws_dir)
    for name in FILE_NAMES:
        p = src / name
        if p.exists():
            text = p.read_text(encoding="utf-8-sig", errors="replace")
            ws.originals[name] = text
            (ws_dir / name).write_text(text, encoding="utf-8")
    # 建 POSCAR 副本后立刻解析一遍：损坏/超界的 POSCAR 在会话开始时就拦下，
    # 不让模型拿着一个解析不了的东西空转十几轮。
    read_poscar(ws_dir / "POSCAR")
    return ws


def _check_name(name: str) -> str:
    """文件名白名单 + 大小写归一；防路径注入（模型可能传 '../POSCAR'）。"""
    if not isinstance(name, str):
        raise InputError(f"文件名必须是字符串，收到 {type(name).__name__}")
    up = name.strip().upper()
    if up not in FILE_NAMES:
        raise InputError(f"只能操作 POSCAR/INCAR/KPOINTS，收到 {name!r}")
    return up


# ---------------------------------------------------------------------------
# 结构操作
# ---------------------------------------------------------------------------

def apply_ops(ws: Workspace, ops: list[dict]) -> tuple[list[dict], dict, dict]:
    """对暂存 POSCAR 施加 ops 列表，返回 (op 详情, 前后摘要)。

    【为什么最后才写盘】recipe.apply_ops 是先算完再返回的；万一第 3 步
            抛错，前 2 步也不该留在暂存里——写盘放在全部成功之后，
            失败时暂存 POSCAR 保持原样，天然回滚。
    """
    if not isinstance(ops, list) or not ops:
        raise InputError("ops 必须是非空列表（结构操作至少要一个）")
    st = ws.structure()
    before = st.summary()
    new_st, log = core_apply_ops(st, ops)  # 失败直接抛 InputError，上面说过不落盘
    write_poscar(new_st, ws.dir / "POSCAR")
    return log, before, new_st.summary()


# ---------------------------------------------------------------------------
# INCAR 编辑
# ---------------------------------------------------------------------------

def _render_unknown_value(v: Any) -> str:
    """白名单外键值的渲染：没有类型表，按最保守的规则转文本。"""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return f"{v:g}" if isinstance(v, float) else str(v)
    if isinstance(v, (list, tuple)):
        return " ".join(_render_unknown_value(x) for x in v)
    return str(v)


def edit_incar(ws: Workspace, *, set_: dict[str, Any] | None = None,
               remove: list[str] | None = None,
               allow_dangerous: bool = False) -> tuple[list[dict], list[dict]]:
    """键值级改 INCAR，返回 (变更列表, 警告列表)。

    【策略（v4.4.0 定稿）】
      * 白名单内的键：走 incar.py 的类型表严格校验，类型错直接拒绝；
      * 白名单外的键：允许写入但记 WARN（VASP 对未知键只警告并忽略，
        静默无效最危险；宁可吵让用户看到拼写错误）；
      * 危险键（DFT+U/NELECT/泛函/电荷类）：默认拒绝，除非 allow_dangerous=true，
        且 WARN 升级说明"这是危险键"；
      * remove 不受危险键限制（删掉总是安全的）。
    【为什么整批校验、成功才写】模型传 5 个键错 1 个时，写 4 个留 1 个
            是最难排查的状态；要么全成、要么原样。
    """
    if (not isinstance(set_, dict) or not set_) and (not isinstance(remove, list) or not remove):
        raise InputError("edit_incar 需要 set（键值对象）或 remove（键列表）至少一个")
    text = ws.incar_text()
    lines = parse_incar(text)
    st = ws.structure()
    changes: list[dict] = []
    warnings: list[dict] = []

    set_norm: dict[str, Any] = {}
    if set_:
        if not all(isinstance(k, str) for k in set_.keys()):
            raise InputError("set 的键必须是字符串（INCAR 键名）")
        set_norm = {k.strip().upper(): v for k, v in set_.items()}

    # 先整批校验，有任何错误就不动文件
    errors: list[str] = []
    for ku, v in set_norm.items():
        if ku in DANGEROUS_KEYS and not allow_dangerous:
            errors.append(f"{ku} 属于危险键（DFT+U/电荷/泛函类）：默认拒绝；"
                          "确要写入请带 allow_dangerous=true 并在任务里说明理由")
            continue
        if ku in INCAR_TYPES:
            try:
                from .incar import _fmt_value  # noqa: PLC0415 - 类型校验要用内部渲染器
                _fmt_value(v, INCAR_TYPES[ku], st.natoms)
            except PolicyError as exc:
                errors.append(f"{ku}：{exc}")
        else:
            warnings.append({"key": ku, "message":
                             f"{ku} 不在常用键表里：VASP 对未知键只警告并忽略，请确认拼写"
                             "（可用键如 ENCUT/ISMEAR/NSW 等）"})
        if ku in DANGEROUS_KEYS and allow_dangerous:
            warnings.append({"key": ku, "message":
                             f"{ku} 是危险键：已在 allow_dangerous=true 下写入，"
                             "这类参数写错不会报错但结果物理上不可信，请人工复核"})
    if errors:
        raise InputError("INCAR 编辑被拒绝（没有任何改动写入）：\n  " + "\n  ".join(errors))

    # 校验全过：先处理 remove，再 upsert set
    removed: set[str] = set()
    if remove:
        for k in remove:
            if not isinstance(k, str) or not k.strip():
                raise InputError(f"remove 的元素必须是键名字符串，收到 {k!r}")
            ku = k.strip().upper()
            before = len(lines)
            lines = [ln for ln in lines
                     if not (ln.key and ln.key.upper() == ku)]
            if len(lines) != before:
                removed.add(ku)
                changes.append({"key": ku, "old": "（有）", "new": "（已删除）",
                                "reason": "agent:remove"})
    for ku, v in set_norm.items():
        sval = (_render_unknown_value(v) if ku not in INCAR_TYPES
                else _render_set_value(ku, v, st.natoms))
        lines, ch = upsert(lines, ku, sval, reason="agent")
        changes.append({"key": ku, "old": ch.old, "new": ch.new, "reason": "agent:set"})
    (ws.dir / "INCAR").write_text(render_incar(lines), encoding="utf-8")
    if not removed and not changes:
        raise InputError("没有实际改动：set/remove 里没有匹配到任何键")
    return changes, warnings


def _render_set_value(ku: str, v: Any, natoms: int) -> str:
    """白名单键的值渲染；失败时给出带键名的报错。"""
    from .incar import _fmt_value  # noqa: PLC0415 - 延迟导入避免模块顶层循环
    try:
        return _fmt_value(v, INCAR_TYPES[ku], natoms)
    except PolicyError as exc:
        raise InputError(f"{ku}：{exc}") from exc


# ---------------------------------------------------------------------------
# KPOINTS 编辑
# ---------------------------------------------------------------------------

def edit_kpoints(ws: Workspace, cfg: dict) -> dict:
    """按结构化描述重写暂存 KPOINTS，返回摘要。

    cfg 形如 {"mode":"gamma","mesh":[3,3,1]} 或 line/explicit 全参，
    与 recipe 的 kpoints 段完全同构——校验复用 kpoints.from_recipe。
    """
    if not isinstance(cfg, dict) or not cfg:
        raise InputError("kpoints 必须是非空对象（mode/mesh 或 mode/segments 等）")
    kp = from_recipe(cfg)  # 校验失败抛 StructureError
    text = render_kpoints(kp)
    (ws.dir / "KPOINTS").write_text(text, encoding="utf-8")
    return {"kpoints": kp.as_dict(), "text": text}


def parse_current_kpoints(ws: Workspace) -> dict | None:
    """读当前暂存 KPOINTS 并解析；没有文件返回 None，坏文件抛错。"""
    if not ws.has("KPOINTS"):
        return None
    kp = parse_kpoints_text(ws.read_text("KPOINTS"),
                            source=str(ws.dir / "KPOINTS"))
    return kp.as_dict()


# ---------------------------------------------------------------------------
# 整文替换（断路器工具的后端）
# ---------------------------------------------------------------------------

_REPLACE_MAX_BYTES = 2 * 1024 * 1024  # 2 MB：三个文件正常不会超过

def replace_text(ws: Workspace, name: str, text: str, *, reason: str,
                 allow_structure_change: bool = False,
                 allow_dangerous: bool = False) -> list[dict]:
    """整体替换某个暂存文件；写入前必须通过对应解析器。

    【为什么是"断路器"】结构化工具（apply_ops/edit_*）覆盖 95% 需求；
            剩下的（手工微调一个坐标、修一个损坏文件）才需要整文替换。
            它权限最大，所以约束最严：
      * name 只能是三个文件之一；
      * POSCAR：必须能解析；natoms/元素构成与当前不一致时，必须显式
        allow_structure_change=true（换元素请走 substitute，扩胞请走 supercell，
        不允许整文静默改构成）；
      * INCAR：必须能解析（键语法）；出现危险键需要 allow_dangerous；
        未知键记 WARN（与 edit_incar 同策略）；
      * KPOINTS：必须能解析；
      * reason 必填：进会话记录，事后能回答"为什么当时整文替换"。
    """
    name = _check_name(name)
    if not isinstance(text, str) or not text.strip():
        raise InputError(f"{name} 的新文本是空的：整文替换必须给出完整内容")
    if len(text.encode("utf-8")) > _REPLACE_MAX_BYTES:
        raise InputError(f"{name} 的新文本超过 {_REPLACE_MAX_BYTES // 1024} KB："
                         "POSCAR/INCAR/KPOINTS 不需要这么大，先确认是不是贴错了内容")
    if not isinstance(reason, str) or not reason.strip():
        raise InputError("replace_file_text 必须给 reason（一句话说明为什么整文替换）")

    warnings: list[dict] = []
    if name == "POSCAR":
        new_st = read_poscar_text(text, source="agent-replace")
        try:
            cur = ws.structure()
        except StructureError:
            cur = None
        if cur is not None:
            old_comp = (cur.species, cur.counts)
            new_comp = (new_st.species, new_st.counts)
            if old_comp != new_comp and not allow_structure_change:
                raise InputError(
                    "整文替换会改变原子构成（元素/个数变了），默认拒绝："
                    f"{old_comp} → {new_comp}。确要如此请带 allow_structure_change=true；"
                    "换元素请改用 substitute 算子，扩胞请改用 supercell")
            if old_comp != new_comp:
                warnings.append({"key": "POSCAR", "message":
                                 f"原子构成已变化 {old_comp} → {new_comp}"
                                 "（allow_structure_change=true）：MAGMOM/选择性固定等"
                                 "逐原子设置很可能需要同步修改"})
    elif name == "INCAR":
        lines = parse_incar(text)
        d = incar_dict(lines)
        for ku in d:
            if ku in DANGEROUS_KEYS:
                if not allow_dangerous:
                    raise InputError(f"新 INCAR 含危险键 {ku}：默认拒绝；"
                                     "确要写入请带 allow_dangerous=true")
                warnings.append({"key": ku, "message":
                                 f"{ku} 是危险键（allow_dangerous=true 下写入），请人工复核"})
            elif ku not in INCAR_TYPES:
                warnings.append({"key": ku, "message":
                                 f"{ku} 不在常用键表里：VASP 对未知键只警告并忽略，请确认拼写"})
    else:  # KPOINTS
        parse_kpoints_text(text, source="agent-replace")

    (ws.dir / name).write_text(text, encoding="utf-8")
    if not ws.has(name) or name not in ws.originals:
        # 新增文件（源目录本来没有）也要有 diff 基线：空串 → unified diff 全是 +
        ws.originals.setdefault(name, "")
    return warnings


# ---------------------------------------------------------------------------
# 校验与落盘
# ---------------------------------------------------------------------------

def validate(ws: Workspace) -> dict:
    """对暂存的三个文件做交叉校验，返回 issues/摘要（供模型与用户看）。

    复用 check_consistency（INCAR 跨键）与 check_kpoints（网格合理性）；
    这里不发明新的检查——第二套检查必然和 prep.py 漂移。
    """
    st = ws.structure()
    issues: list[dict] = []
    kp_dict = parse_current_kpoints(ws)
    if ws.has("INCAR"):
        incar = incar_dict(parse_incar(ws.read_text("INCAR")))
        for i in check_consistency(
                incar=incar, natoms=st.natoms, counts=st.counts,
                species=st.species, has_kpoints_file=ws.has("KPOINTS")):
            issues.append({"level": i.level, "code": i.code, "message": i.message})
        for ku in incar:
            if ku in DANGEROUS_KEYS:
                issues.append({"level": "WARN", "code": "dangerous-key",
                               "message": f"{ku} 是危险键（DFT+U/电荷/泛函类），确认是人工意图"})
            elif ku not in INCAR_TYPES:
                issues.append({"level": "WARN", "code": "unknown-key",
                               "message": f"{ku} 不在常用键表里：VASP 只会警告并忽略，请确认拼写"})
    if kp_dict is not None:
        from .kpoints import Kpoints  # noqa: PLC0415 - 仅用于把 dict 转回对象
        kp = Kpoints(**{k: v for k, v in kp_dict.items()})
        for w in check_kpoints(kp, lattice=st.lattice):
            issues.append({"level": w["level"], "code": w["code"], "message": w["message"]})
    if not ws.has("INCAR"):
        issues.append({"level": "WARN", "code": "no-incar",
                       "message": "还没有 INCAR：写入后 VASP 会全用默认值，建议先用 edit_incar 生成底稿"})
    return {"structure": st.summary(), "issues": issues, "kpoints": kp_dict}


def commit(ws: Workspace, out_dir: str | Path, *, report: str | None = None) -> list[str]:
    """把暂存文件写成全新算例目录；目标必须不存在（绝不覆盖）。

    【为什么不让 commit 自动改名】网页层用 _run_output_path 的"重名加 _2"
            逻辑；CLI/工具层保持"冲突就报错"，把决定权留给人——
            自动改名写错了地方比报错难发现得多。
    """
    dst = Path(out_dir).expanduser()
    # 双保险：目标不得在源目录里（源目录只读是智能体模式的第一原则）。
    # tools.commit_job 也查一次；下层再查一次，防止以后新增调用方漏掉这条。
    src_res = ws.source.resolve()
    dst_res = dst.resolve()
    if dst_res == src_res or src_res in dst_res.parents:
        raise InputError(f"目标目录在源目录里（{src_res}）：源目录只读，绝不写入 {dst}")
    if dst.exists():
        raise FileConflict(f"目标目录已存在，绝不覆盖：{dst}（换一个名字，或删掉旧目录）")
    dst.mkdir(parents=True)
    written: list[str] = []
    for name in FILE_NAMES:
        if ws.has(name):
            shutil.copyfile(ws.dir / name, dst / name)
            written.append(str(dst / name))
    if report:
        rp = dst / "agent_report.md"
        rp.write_text(report, encoding="utf-8")
        written.append(str(rp))
    return written
