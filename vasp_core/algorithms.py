"""算法套件（v5.0.0）：一套算法 = 一次批量产出多个"可直接上超算"的算例目录。

【它在解决什么】
    滑移铁电这类对比计算，同一个结构要跑十几种色散方法（IVDW=1/2/3/…/
    263 加 optPBE/optB86b/SCAN+rVV10 等非 IVDW 系）。手写每个算例目录的
    INCAR 是纯体力活，还容易踩两个坑：
    ① IVDW 与 non-IVDW 色散互斥——用 vdW-DF 家族时 IVDW 必须注释；
    ② LUSE_VDW=.TRUE. 的算例需要 vdw_kernel.bindat 躺在算例目录里。
    本模块按固定算法表批量生成：POSCAR + INCAR + KPOINTS + POTCAR +
    sub.sh（+ vdw_kernel.bindat），目录命名 `<前缀>-序号-算法`。

【与 BN-input 实测样例的关系】
    目标目录结构完全对齐 C:\\Users\\<user>\\Desktop\\计算凝聚态\\project\\BN-input：
    每目录五件套，vdW 系多一个 kernel 文件。INCAR 键值取 VASP wiki 标准
    （BN 样例里的 PARAM1=0.1234 等疑似笔误，不照抄）。

【为什么不是 recipe op】
    算法改的是 INCAR/文件集，不动 Structure——op 体系表达不了"写盘出
    目录树"，所以是独立执行器（与 batch.py 同一形态），不是 apply_ops
    分支。结构算子（扩胞/旋转）通过 ops 参数前置施加。

【迭代】
    内置全部 suggest_iterations=1（vdW 对比计算的常规做法：一步弛豫）；
    用户可 --iterations 算法=N 覆盖。>1 时算例目录里写 ITERATION.md
    说明"第 N 轮用上一轮 CONTCAR 作 POSCAR"——前处理不伪造 CONTCAR，
    也不生成假的多轮目录。

用法：
    python -m vasp_core.algorithms <源目录> --algos ivdw-11,optPBE
        [--all] [--out 根目录] [--prefix BN] [--ops-json 文件]
        [--kpoints "20 20 1"] [--package-dir DIR] [--iterations 算法=N]
        [--json]
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .errors import InputError, PrepError, StructureError
from .incar import (DEFAULT_INCAR, INCAR_TYPES, Line, _fmt_value,
                    comment_keys, parse_incar, render_incar, upsert)
from .poscar import read_poscar, write_poscar_text, Structure
from .recipe import apply_ops
from . import kpoints as kpoints_mod
from . import potcar as potcar_mod


# ---------------------------------------------------------------------------
# 算法表
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Algorithm:
    """一个色散校正/泛函算法的全部产出规则。"""

    key: str                    # 稳定标识：ivdw-11 / optpbe / scan-rvv10 / pbe
    label: str                  # 展示名（BN 风格，如 optPBE）
    incar_set: dict = field(default_factory=dict)   # 要设置的键（走 _fmt_value 严校验）
    comment: tuple = ()         # 要注释掉的键（vdW-DF 系一律注释 IVDW）
    kernel: str | None = None   # 需要拷进算例目录的计算包文件
    suggest_iterations: int = 1 # 建议迭代轮数（1=不迭代）；用户可覆盖
    note: str = ""              # 给报告/ITERATION.md 的说明


def _ivdw_algorithms() -> dict[str, Algorithm]:
    """IVDW 白名单逐值生成算法（VASP wiki 的 15 个合法值）。"""
    out: dict[str, Algorithm] = {}
    names = {
        0: "不校正", 1: "D2", 2: "D3", 3: "ulg", 4: "dDsC",
        10: "D2', d=3.07", 11: "D3 零阻尼", 12: "D3(BJ)", 13: "D4",
        14: "libMBD", 15: "simple-D3", 20: "TS", 21: "TS/HI",
        202: "MBD@rsSCS", 263: "MBD@rSC/FI",
    }
    for n in names:
        out[f"ivdw-{n}"] = Algorithm(
            key=f"ivdw-{n}", label=f"IVDW={n}（{names[n]}）",
            incar_set={"IVDW": n}, note="内置 IVDW 色散，无需计算包")
    return out


_VDW_DF_FAMILY = {
    "optpbe": Algorithm(
        key="optpbe", label="optPBE",
        incar_set={"GGA": "OR", "LUSE_VDW": True, "AGGAC": 0.0, "LASPH": True},
        comment=("IVDW",), kernel="vdw_kernel.bindat",
        note="non-IVDW 色散：IVDW 已注释，需 vdw_kernel.bindat"),
    "optb86b": Algorithm(
        key="optb86b", label="optB86b",
        incar_set={"GGA": "MK", "PARAM1": 1.0571, "PARAM2": 0.5075,
                   "LUSE_VDW": True, "AGGAC": 0.0, "LASPH": True},
        comment=("IVDW",), kernel="vdw_kernel.bindat",
        note="non-IVDW 色散：IVDW 已注释，需 vdw_kernel.bindat"),
    "optb88": Algorithm(
        key="optb88", label="optB88",
        incar_set={"GGA": "MK", "PARAM1": 0.2984,
                   "LUSE_VDW": True, "AGGAC": 0.0, "LASPH": True},
        comment=("IVDW",), kernel="vdw_kernel.bindat",
        note="non-IVDW 色散：IVDW 已注释，需 vdw_kernel.bindat"),
    "vdw-df": Algorithm(
        key="vdw-df", label="vdW-DF",
        incar_set={"GGA": "RE", "LUSE_VDW": True, "AGGAC": 0.0, "LASPH": True},
        comment=("IVDW",), kernel="vdw_kernel.bindat",
        note="non-IVDW 色散：IVDW 已注释，需 vdw_kernel.bindat"),
    "vdw-df2": Algorithm(
        key="vdw-df2", label="vdW-DF2",
        incar_set={"GGA": "MK", "PARAM1": 0.1234, "PARAM2": 0.711357,
                   "ZAB_VDW": -1.8867, "LUSE_VDW": True, "AGGAC": 0.0,
                   "LASPH": True},
        comment=("IVDW",), kernel="vdw_kernel.bindat",
        note="non-IVDW 色散：IVDW 已注释，需 vdw_kernel.bindat"),
    "rev-vdw-df2": Algorithm(
        key="rev-vdw-df2", label="rev-vdW-DF2",
        incar_set={"GGA": "MK", "PARAM1": 0.1234, "PARAM2": 0.711357,
                   "ZAB_VDW": -1.8867, "LUSE_VDW": True, "AGGAC": 0.0,
                   "LASPH": True},
        comment=("IVDW",), kernel="vdw_kernel.bindat",
        note="non-IVDW 色散：IVDW 已注释，需 vdw_kernel.bindat"),
    "scan-rvv10": Algorithm(
        key="scan-rvv10", label="SCAN_rVV10",
        incar_set={"METAGGA": "SCAN", "BPARAM": 15.7,
                   "LUSE_VDW": True, "LASPH": True},
        comment=("IVDW",), kernel="vdw_kernel.bindat",
        note="meta-GGA+rVV10：IVDW 已注释，需 vdw_kernel.bindat"),
    "pbe": Algorithm(
        key="pbe", label="PBE",
        incar_set={}, comment=("IVDW",), kernel=None,
        note="纯 PBE 基线：只注释 IVDW，无附加键，无需计算包"),
}

ALGORITHMS: dict[str, Algorithm] = {**_ivdw_algorithms(), **_VDW_DF_FAMILY}

# 算法 key 的大小写宽容映射（optPBE / OPTPBE / optpbe 都指同一算法）
_ALGO_ALIASES: dict[str, str] = {}
for _k, _a in ALGORITHMS.items():
    _ALGO_ALIASES[_k.lower()] = _k
    _ALGO_ALIASES[_a.label.lower()] = _k
    _ALGO_ALIASES[_k] = _k


def resolve_algo(key: str) -> Algorithm:
    """算法名解析：大小写宽容，未知名报 InputError 并列出全部可选。"""
    k = _ALGO_ALIASES.get(str(key).strip().lower())
    if k is None:
        raise InputError(
            f"未知算法 {key!r}；可用算法见 available_algorithms()，"
            f"IVDW 系是 ivdw-<0..263 白名单值>，具名系有 "
            + ", ".join(a.label for a in _VDW_DF_FAMILY.values()))
    return ALGORITHMS[k]


def available_algorithms() -> list[dict]:
    """算法清单（网页下拉与智能体用）。"""
    return [
        {"key": a.key, "label": a.label, "incar_set": a.incar_set,
         "comment": list(a.comment), "kernel": a.kernel,
         "suggest_iterations": a.suggest_iterations, "note": a.note}
        for a in ALGORITHMS.values()
    ]


# ---------------------------------------------------------------------------
# INCAR 改写
# ---------------------------------------------------------------------------

def _default_incar_text() -> str:
    """没有源 INCAR 时的基线：内置 relax 预设逐键 upsert 渲染。"""
    lines = parse_incar("# vasp-prep 默认基线（relax 预设）\n")
    for k, v in DEFAULT_INCAR.items():
        lines, _ = upsert(lines, k, _fmt_value(v, INCAR_TYPES[k], None),
                          reason="baseline")
    return render_incar(lines)


def apply_algorithm(incar_text: str, algo: Algorithm, *,
                    iterations: int = 1) -> tuple[str, list[dict]]:
    """在基线 INCAR 上施加一个算法：注释 + 设键，返回 (新文本, 变更列表)。

    键值走 _fmt_value 严校验（类型/enum/范围）——算法表本身就是白名单。
    """
    lines = parse_incar(incar_text)
    _lines, comment_changes = comment_keys(lines, algo.comment)
    changes = [c.as_dict() for c in comment_changes]
    # 基线里没有 IVDW 也要留一行注释说明"这里故意不开 IVDW"——BN-input
    # 的 INCAR 就是这个风格（#   IVDW = 11），看文件的人不用猜。
    if "IVDW" in {c.upper() for c in algo.comment} and not comment_changes:
        _lines.append(Line(None, None,
                           "#   IVDW = （本算法不用 IVDW 色散，故意注释）", True))
    for k, v in algo.incar_set.items():
        if k not in INCAR_TYPES:
            raise InputError(f"算法 {algo.key} 的键 {k} 不在 INCAR_TYPES 中（表配错了）")
        rendered = _fmt_value(v, INCAR_TYPES[k], None)
        _lines, ch = upsert(_lines, k, rendered, reason=f"algorithm:{algo.key}")
        changes.append(ch.as_dict())
    text = render_incar(_lines)
    if iterations > 1:
        text += _iteration_note(algo, iterations)
    return text, changes


def _iteration_note(algo: Algorithm, iterations: int) -> str:
    """迭代说明直接写进 INCAR 末尾（注释行，VASP 忽略）。"""
    return (
        f"\n# 【迭代说明】{algo.label} 建议迭代 {iterations} 轮：\n"
        f"#   第 1 轮跑完后：cp CONTCAR POSCAR && 提交第 2 轮（INCAR 不变）。\n"
        f"#   若第 2 轮起要读电荷：加 ICHARG=1（static）或 ISTART=1（relax）。\n")


# ---------------------------------------------------------------------------
# 批量产出
# ---------------------------------------------------------------------------

def _parse_kpoints_arg(arg: str | None):
    """命令行 "20 20 1" / "gamma 20 20 1" → Kpoints 或 None。"""
    if not arg:
        return None
    parts = arg.split()
    nums = [int(p) for p in parts if p.isdigit()]
    if len(nums) != 3:
        raise InputError(f"--kpoints 要三个整数（如 \"20 20 1\"），收到 {arg!r}")
    return kpoints_mod.Kpoints(mode="mp", mesh=nums)


def run_algorithm_set(source: str | Path, out_root: str | Path, *,
                      algos: list[str], prefix: str = "case",
                      ops: list[dict] | None = None,
                      kpoints=None, cfg=None,
                      iterations_map: dict[str, int] | None = None,
                      package_dir: str | Path | None = None,
                      lib_root: str | Path | None = None,
                      dry_run: bool = False) -> list[dict]:
    """按算法表批量产出算例目录；单个算法失败不中断其他算法。

    返回逐算例结果 dict：dir/algo/label/files/iterations/note/issues/ok。
    """
    if cfg is None:
        from .config import load as config_load
        cfg = config_load()
    itmap = {str(k).lower(): int(v) for k, v in (iterations_map or {}).items()}
    src = Path(source).expanduser()
    if not src.is_dir():
        raise StructureError(f"源目录不存在：{src}")
    poscar_path = src / "POSCAR"
    if not poscar_path.exists():
        raise StructureError(f"源目录里没有 POSCAR：{src}")
    st = read_poscar(poscar_path)
    if ops:
        st, _log = apply_ops(st, ops)
    base_incar_path = src / "INCAR"
    base_incar = (base_incar_path.read_text(encoding="utf-8", errors="replace")
                  if base_incar_path.exists() else _default_incar_text())
    # sub.sh 模板：源目录有就拷，没有算缺失（不阻塞）
    sub_template = src / "sub.sh"
    # 计算包目录：显式参数 > 配置 [algorithms].package_dir > 源目录本身
    alg_cfg = getattr(cfg, "algorithms", None)
    pkg_dir = (Path(package_dir).expanduser() if package_dir
               else (Path(alg_cfg.package_dir).expanduser()
                     if alg_cfg is not None and alg_cfg.package_dir else src))
    root = Path(out_root).expanduser()
    results: list[dict] = []
    for i, raw_key in enumerate(algos, 1):
        algo = resolve_algo(raw_key)
        iterations = itmap.get(algo.key.lower(), algo.suggest_iterations)
        case_dir = root / f"{prefix}-{i:03d}-{algo.key}"
        issues: list[dict] = []
        files: list[str] = []
        if dry_run:
            results.append({"dir": str(case_dir), "algo": algo.key,
                            "label": algo.label, "iterations": iterations,
                            "note": algo.note, "files": [],
                            "issues": [], "ok": True, "dry_run": True})
            continue
        try:
            case_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise PrepError(
                f"{case_dir} 已存在：绝不覆盖。换 --out/--prefix 或清掉旧目录") from exc
        # 1) POSCAR
        poscar_out = case_dir / "POSCAR"
        poscar_out.write_text(write_poscar_text(st), encoding="utf-8")
        files.append("POSCAR")
        # 2) INCAR
        incar_text, changes = apply_algorithm(base_incar, algo,
                                              iterations=iterations)
        (case_dir / "INCAR").write_text(incar_text, encoding="utf-8")
        files.append("INCAR")
        # 3) KPOINTS
        kp = _parse_kpoints_arg(kpoints) if isinstance(kpoints, str) else kpoints
        kp = kp or _parse_kpoints_arg("20 20 1")
        if kp is not None:
            (case_dir / "KPOINTS").write_text(
                kpoints_mod.render_kpoints(kp), encoding="utf-8")
            files.append("KPOINTS")
        # 4) POTCAR（缺元素不中断：标 ERROR 跳过写盘）
        try:
            w = potcar_mod.write_potcar_for(
                poscar_out, (lib_root or cfg.potcar.pp_dir), case_dir)
            files += ["POTCAR", "POTCAR.spec"]
            if not w.get("ok"):
                issues.extend(w.get("issues", []))
        except Exception as exc:  # 缺元素/库不存在——只影响本算例
            issues.append({"level": "ERROR", "code": "potcar",
                           "message": f"POTCAR 没写成：{exc}"})
        # 5) 计算包（kernel）
        if algo.kernel:
            ksrc = pkg_dir / algo.kernel
            if ksrc.exists():
                shutil.copyfile(ksrc, case_dir / algo.kernel)
                files.append(algo.kernel)
            else:
                issues.append({"level": "ERROR", "code": "kernel",
                               "message": f"计算包 {algo.kernel} 在 {pkg_dir} 找不到；"
                                          f"把它放进去或用 --package-dir 指定"})
        # 6) sub.sh
        if sub_template.exists():
            shutil.copyfile(sub_template, case_dir / "sub.sh")
            files.append("sub.sh")
        else:
            issues.append({"level": "WARN", "code": "sub",
                           "message": "源目录没有 sub.sh 提交模板，本算例没带提交脚本"})
        if iterations > 1:
            (case_dir / "ITERATION.md").write_text(
                _iteration_md(algo, iterations), encoding="utf-8")
            files.append("ITERATION.md")
        results.append({"dir": str(case_dir), "algo": algo.key,
                        "label": algo.label, "files": files,
                        "incar_changes": changes, "iterations": iterations,
                        "note": algo.note, "issues": issues,
                        "ok": not any(x["level"] == "ERROR" for x in issues)})
    _write_iterations_summary(out_root, results, dry_run=dry_run)
    return results


def _write_iterations_summary(out_root: Path, results: list[dict],
                              *, dry_run: bool = False) -> None:
    """整批汇总 ITERATIONS.md：哪个算法迭代几轮、哪轮要 CONTCAR→POSCAR。

    用户要求 v6"说明哪个迭代哪个不迭代"——单算例有 ITERATION.md 还不够，
    上超算前要在根目录一眼看全。dry-run 不写。
    """
    if dry_run or not results:
        return
    out_root = Path(out_root)
    lines = ["# 迭代总表（本批算例）", "",
             "| 算例 | 算法 | 迭代轮数 | 要不要 CONTCAR 再算 | 状态 |",
             "| --- | --- | --- | --- | --- |"]
    for r in results:
        it = int(r.get("iterations") or 1)
        need = f"要（共 {it} 轮，`cp CONTCAR POSCAR` 后重提）" if it > 1 else "不用（1 轮收敛即完成）"
        mark = "✅" if r.get("ok") else "❌（看目录内 issues）"
        lines.append(f"| {Path(r['dir']).name} | {r.get('label')} | {it} | {need} | {mark} |")
    lines += ["",
              "来源：内置建议（ALGORITHMS.suggest_iterations）或提交时显式指定的"
              " iterations_map；单算例目录里的 ITERATION.md 有完整操作步骤。"]
    (out_root / "ITERATIONS.md").write_text("\n".join(lines) + "\n",
                                            encoding="utf-8")


def _iteration_md(algo: Algorithm, iterations: int) -> str:
    return (
        f"# {algo.label} 迭代说明\n\n"
        f"本算例建议迭代 **{iterations}** 轮：\n\n"
        f"1. 第 1 轮：直接提交（当前目录就是第 1 轮）。\n"
        f"2. 第 2~{iterations} 轮：上一轮跑完后 `cp CONTCAR POSCAR`，再提交。\n"
        f"3. static 算例若要读上一轮电荷，INCAR 加 `ICHARG = 1`；"
        f"relax 算例加 `ISTART = 1`（视需要）。\n\n"
        f"算法备注：{algo.note}\n")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m vasp_core.algorithms",
        description="按算法套件批量产出算例目录（POSCAR/INCAR/KPOINTS/POTCAR/sub.sh/kernel）")
    p.add_argument("source", help="源目录（含 POSCAR，可选 INCAR 与 sub.sh 模板）")
    p.add_argument("--algos", default="",
                   help="逗号分隔算法名，如 ivdw-11,ivdw-12,optPBE")
    p.add_argument("--all", action="store_true", help="跑全部内置算法")
    p.add_argument("--out", default="", help="输出根目录（默认 <源>/algorithm_runs）")
    p.add_argument("--prefix", default="case", help="目录名前缀（BN 风格如 BN）")
    p.add_argument("--ops-json", default="", help="结构算子 JSON 文件（先扩胞/旋转再出算例）")
    p.add_argument("--kpoints", default="", help='如 "20 20 1"（默认 20 20 1）')
    p.add_argument("--package-dir", default="", help="计算包目录（vdw_kernel.bindat 所在）")
    p.add_argument("--lib", default="", help="赝势库根目录（默认走配置）")
    p.add_argument("--iterations", action="append", default=[],
                   help="算法=轮数，如 --iterations optPBE=2（可多次）")
    p.add_argument("--dry-run", action="store_true", help="只列出将生成的目录")
    p.add_argument("--json", action="store_true", help="机器可读输出")
    return p


def main(argv: list[str] | None = None) -> int:
    from .config import load as config_load
    args = build_parser().parse_args(argv)
    cfg = config_load()
    if args.all:
        algos = list(ALGORITHMS)
    else:
        algos = [a.strip() for a in args.algos.split(",") if a.strip()]
    if not algos:
        print("没给算法：--algos ivdw-11,optPBE 或 --all（可用清单：python -m "
              "vasp_core.algorithms --list）", file=sys.stderr)
        return 2
    itmap = {}
    for kv in args.iterations:
        if "=" not in kv:
            print(f"--iterations 要 算法=轮数，收到 {kv!r}", file=sys.stderr)
            return 2
        k, v = kv.split("=", 1)
        itmap[k.strip()] = int(v)
    ops = None
    if args.ops_json:
        data = json.loads(Path(args.ops_json).read_text(encoding="utf-8"))
        ops = data.get("ops", data) if isinstance(data, dict) else data
    out_root = args.out or str(Path(args.source) / "algorithm_runs")
    try:
        results = run_algorithm_set(
            args.source, out_root, algos=algos, prefix=args.prefix,
            ops=ops, kpoints=_parse_kpoints_arg(args.kpoints), cfg=cfg,
            iterations_map=itmap,
            package_dir=args.package_dir or None,
            lib_root=args.lib or None, dry_run=args.dry_run)
    except (InputError, StructureError, PrepError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return getattr(exc, "code", 1) if isinstance(getattr(exc, "code", 1), int) else 1
    if args.json:
        print(json.dumps({"ok": True, "results": results},
                         ensure_ascii=False, indent=2))
        return 0
    for r in results:
        mark = "OK " if r.get("ok", True) else "ERR"
        print(f"[{mark}] {r['dir']}  {r['label']}  迭代={r.get('iterations', 1)}")
        for x in r.get("issues", []):
            print(f"      {x['level']}: {x['message']}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
