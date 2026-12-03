#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""potcar.py —— 从赝势库目录拼 POTCAR，并校验"元素顺序"这个 VASP 头号沉默错误。

VASP 的规则（务必记住）：
  POTCAR 里的赝势顺序，必须与 POSCAR 第 6 行（元素行）的顺序完全一致。
  顺序错了 VASP 不会报错，它会用错的赝势把体系算完 —— 结果看起来正常，物理上全错。

所以本模块做三件事：
  1. 扫描赝势库（递归找名为 POTCAR 的文件，读 TITEL 得到元素与变体）；
  2. 按 POSCAR 的元素顺序挑文件并拼接；
  3. 拼完再读一遍 TITEL，逐行核对顺序，不一致就报错。

变体（Cu vs Cu_pv）是科学选择，默认按 Materials Project 习惯优先 `_pv`；
配方里可以用 potcar.map 显式指定，避免"默认帮我选了但选错"。
"""

from __future__ import annotations

import os
import re
import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

from .errors import FileConflict, StructureError, PolicyError

# 变体优先级：先找带 _pv 的（过渡金属常用），再找完全同名的，再其他
DEFAULT_PRIORITY = ["_pv", "", "_sv", "_d", "_h", "_3", "_2", "_s"]

_TITEL_RE = re.compile(r"^\s*(?:TITEL\s*=\s*)?([A-Za-z_]+)\s+([A-Za-z0-9_]+)\s+(\S+)?\s*$")
_ENMAX_RE = re.compile(r"ENMAX\s*=\s*([0-9.]+)")


@dataclass
class Entry:
    element: str      # 元素符号，如 Cu
    variant: str      # 变体后缀，如 _pv（无后缀就是 ""）
    title: str        # TITEL 的完整符号，如 Cu_pv
    path: Path
    enmax: float | None = None

    def as_dict(self) -> dict:
        return {"element": self.element, "variant": self.variant,
                "title": self.title, "path": str(self.path), "enmax": self.enmax}


def parse_potcar_header(path: str | Path) -> Entry | None:
    """读 POTCAR 头部，返回 (元素, 变体, TITEL, ENMAX)。

    POTCAR 头部两种写法都要认：
      `  PAW_PBE Cu_pv 06Sep2000`            （旧）
      `  TITEL  = PAW_PBE Cu_pv 06Sep2000`   （新）
    """
    p = Path(path)
    try:
        # 只读文件头 20 KB 足够找到 TITEL/ENMAX；不要用 [next(f)] 循环，
        # 因为文件短于 60 行时 StopIteration 会被外层 except 吞掉，导致整段解析被跳过。
        with p.open("r", encoding="utf-8", errors="replace") as f:
            text = f.read(20000)
    except OSError:
        return None
    head = text.splitlines()[:60]
    enmax = None
    m = _ENMAX_RE.search(text)
    if m:
        try:
            enmax = float(m.group(1))
        except ValueError:
            enmax = None

    for line in head:
        s = line.strip()
        if not s or s.startswith("!"):
            continue
        m = _TITEL_RE.match(line)
        if not m:
            continue
        # 需要第二段像 "Cu_pv" 或 "Cu"，第一段像 PAW_PBE / PAW_GGA / US
        func, sym = m.group(1), m.group(2)
        if not func.upper().startswith(("PAW", "US", "NC")):
            continue
        if not re.match(r"^[A-Z][a-z]?", sym):
            continue
        element = sym.split("_")[0]
        variant = sym[len(element):]
        return Entry(element=element, variant=variant, title=sym, path=p, enmax=enmax)
    return None


def scan_library(root: str | Path, *, max_depth: int = 5) -> dict[str, list[Entry]]:
    """递归扫描赝势库，返回 {元素: [Entry, ...]}。

    为什么限制深度：赝势库可能有几万个文件，全盘 os.walk 会很慢；
    正常布局（potpaw_PBE.54/Cu/POTCAR）深度不超过 3。
    """
    base = Path(root)
    if not base.exists():
        raise StructureError(f"赝势库目录不存在：{base}")
    lib: dict[str, list[Entry]] = {}
    base_depth = len(base.parts)
    for dirpath, dirnames, filenames in os.walk(base):
        depth = len(Path(dirpath).parts) - base_depth
        if depth >= max_depth:
            dirnames[:] = []
        for fn in filenames:
            if fn.upper() != "POTCAR":
                continue
            e = parse_potcar_header(Path(dirpath) / fn)
            if e is None:
                continue
            lib.setdefault(e.element, []).append(e)
    if not lib:
        raise StructureError(
            f"在 {base} 下没找到任何 POTCAR 文件。\n"
            f"检查：ls {base} 看是否有 potpaw_PBE.54/ 之类的子目录；\n"
            f"或者用 --potcar spec 只生成清单，人工拼接。"
        )
    # 同一元素可能有多个版本（不同泛函/日期），按路径排序保证可复现
    for k in lib:
        lib[k].sort(key=lambda e: (e.variant, str(e.path)))
    return lib


def choose(lib: dict[str, list[Entry]], species: list[str], *,
           mapping: dict[str, str] | None = None,
           priority: list[str] | None = None) -> list[Entry]:
    """按 POSCAR 元素顺序选出每个元素对应的 POTCAR。"""
    mapping = {str(k): str(v) for k, v in (mapping or {}).items()}
    prio = priority or DEFAULT_PRIORITY
    out: list[Entry] = []
    missing: list[str] = []
    for sym in species:
        cands = lib.get(sym, [])
        if sym in mapping:
            want = mapping[sym]
            hit = [e for e in cands if e.title == want]
            if not hit:
                raise StructureError(
                    f"potcar.map 指定了 {sym} → {want}，但库里没有这个 POTCAR。\n"
                    f"该元素可用：{[e.title for e in cands] or '（无）'}"
                )
            out.append(hit[0])
            continue
        if not cands:
            missing.append(sym)
            continue
        if len(cands) == 1:
            out.append(cands[0])
            continue
        picked = None
        for suffix in prio:
            hit = [e for e in cands if e.variant == suffix]
            if hit:
                picked = hit[0]
                break
        if picked is None:
            picked = cands[0]
        out.append(picked)
    if missing:
        raise StructureError(
            "赝势库里缺少这些元素的 POTCAR：" + ", ".join(missing) + "\n"
            "解决：① 用 --potcar spec 只生成清单；② 用 potcar.map 指定已有变体；"
            "③ 检查 --pp-dir 是否指到了 potpaw_PBE.54 这一层。"
        )
    return out


def concat(entries: list[Entry]) -> str:
    """把多个 POTCAR 拼成一个。每段之间保证有换行。"""
    parts: list[str] = []
    for e in entries:
        text = e.path.read_text(encoding="utf-8", errors="replace")
        parts.append(text.rstrip("\n") + "\n")
    return "\n".join(parts)


def spec_text(entries: list[Entry]) -> str:
    """POTCAR.spec：每行一个 TITEL 符号，人工拼 POTCAR 时的核对清单。"""
    return "".join(f"{e.title}\n" for e in entries)


def total_enmax(entries: list[Entry]) -> float | None:
    vals = [e.enmax for e in entries if e.enmax]
    return max(vals) if vals else None


def check_order(entries: list[Entry], species: list[str]) -> list[dict]:
    """核对 POTCAR 顺序与 POSCAR 元素顺序。返回 issue 列表。"""
    out: list[dict] = []
    titles = [e.title for e in entries]
    if len(entries) != len(species):
        out.append({"level": "ERROR", "code": "potcar-count",
                    "message": f"POTCAR 段数 {len(entries)} ≠ 元素种数 {len(species)}"})
        return out
    for i, (e, sym) in enumerate(zip(entries, species), 1):
        if e.element != sym:
            out.append({"level": "ERROR", "code": "potcar-order",
                        "message": f"第 {i} 段 POTCAR 是 {e.title}，POSCAR 第 6 行第 {i} 个元素是 {sym}"})
    if not out:
        out.append({"level": "PASS", "code": "potcar-order-ok",
                    "message": f"POTCAR 顺序与 POSCAR 一致：{titles}"})
    return out


# ---------------------------------------------------------------------------
# v4.9.0 —— 独立的"匹配 POSCAR"入口（不只服务写盘，也服务"先看看能不能配"）
# ---------------------------------------------------------------------------

# 库缓存：key = 库路径；value = (文件数, 最新 mtime_ns, 总字节数, max_depth, lib)。
# 指纹不一致才重新解析头部（解析是大头，纯目录遍历很便宜）。总字节数兜底
# mtime 粒度粗的卷（FAT/网络盘），同秒内改文件也能触发重建。
_LIB_CACHE: dict[str, tuple[int, int, int, int, dict[str, list[Entry]]]] = {}


def default_lib_root() -> str:
    """默认赝势库根：环境变量 VASP_PP_DIR（超算惯例）→ ~/Optpaw_PBE.54。"""
    return os.environ.get("VASP_PP_DIR") or "~/Optpaw_PBE.54"


def _library_fingerprint(base: Path, max_depth: int) -> tuple[int, int, int]:
    """数一遍 POTCAR 文件、取最新 mtime 与总字节数——不解析头部，纯目录遍历。"""
    n = 0
    latest = 0
    total_size = 0
    base_depth = len(base.parts)
    for dirpath, dirnames, filenames in os.walk(base):
        depth = len(Path(dirpath).parts) - base_depth
        if depth >= max_depth:
            dirnames[:] = []
        for fn in filenames:
            if fn.upper() != "POTCAR":
                continue
            n += 1
            try:
                st_ = (Path(dirpath) / fn).stat()
            except OSError:
                continue
            total_size += st_.st_size
            if st_.st_mtime_ns > latest:
                latest = st_.st_mtime_ns
    return (n, latest, total_size)


def scan_library_cached(root: str | Path, *, max_depth: int = 5) -> dict[str, list[Entry]]:
    """带 mtime+大小指纹缓存的 scan_library：库没变就不重新解析头部。"""
    base = Path(root)
    if not base.exists():
        raise StructureError(f"赝势库目录不存在：{base}")
    key = str(base)
    n, mt, sz = _library_fingerprint(base, max_depth)
    cached = _LIB_CACHE.get(key)
    if (cached and cached[0] == n and cached[1] == mt
            and cached[2] == sz and cached[3] == max_depth):
        return cached[4]
    lib = scan_library(base, max_depth=max_depth)
    _LIB_CACHE[key] = (n, mt, sz, max_depth, lib)
    return lib


def _resolve_poscar(source: str | Path) -> Path:
    """接受目录（找 POSCAR）或文件路径；返回 POSCAR 文件路径。"""
    p = Path(source).expanduser()
    if p.is_dir():
        cand = p / "POSCAR"
        if not cand.exists():
            raise StructureError(f"{p} 是目录但里面没有 POSCAR")
        return cand
    if not p.exists():
        raise StructureError(f"找不到 {source}：既不是目录，也没有这个文件")
    if p.name.upper() == "POSCAR" or p.suffix == "":
        return p
    # 其它名字（如 CONTCAR/POSCAR.vasp）也接受，只要能被 read_poscar 解析
    return p


def _select_entries(source: str | Path, lib_root: str | Path, *,
                    mapping: dict[str, str] | None = None,
                    priority: list[str] | None = None):
    """匹配的核心：返回 (poscar_path, structure, lib, entries, rows, issues)。

    缺元素不抛异常（匹配预览要能看到"缺什么"），rows 里以 missing 标记、
    issues 里给 ERROR；mapping 指定了库里不存在的 TITEL 仍抛错（用户显式
    指定错了就该硬报）。
    """
    from .poscar import read_poscar

    poscar_path = _resolve_poscar(source)
    st = read_poscar(poscar_path)
    # 元素行是"去重后的元素序列"（st.species 即首个出现顺序），不是逐原子
    # 的物种——POTCAR 按元素种数拼段，不按原子数。
    if st.species is None:
        raise StructureError(
            "这是 VASP4 格式的 POSCAR（没有元素行），无法自动匹配赝势。"
            "请先用 VASP5 格式重写。")
    species = list(st.species)
    mapping = {str(k): str(v) for k, v in (mapping or {}).items()}
    lib = scan_library_cached(lib_root)
    lib_n_files = sum(len(v) for v in lib.values())

    rows: list[dict] = []
    issues: list[dict] = []
    missing = [s for s in species if s not in lib and s not in mapping]
    if missing:
        issues.append({"level": "ERROR", "code": "pp-missing",
                       "message": "赝势库里缺少这些元素的 POTCAR：" + ", ".join(missing)})

    entries: list[Entry] = []
    for i, sym in enumerate(species, 1):
        cands = lib.get(sym, [])
        row = {
            "index": i,
            "element": sym,
            "n_candidates": len(cands),
            "candidates": [e.as_dict() for e in cands],
            "missing": sym in missing,
            "mapped": sym in mapping,
            "chosen": None,
        }
        if sym in mapping:
            want = mapping[sym]
            hit = [e for e in cands if e.title == want]
            if not hit:
                raise StructureError(
                    f"potcar.map 指定了 {sym} → {want}，但库里没有这个 POTCAR。\n"
                    f"该元素可用：{[e.title for e in cands] or '（无）'}")
            e = hit[0]
            row["mapped_to"] = want
        elif sym in missing:
            issues.append({"level": "ERROR", "code": "pp-missing-element",
                           "message": f"第 {i} 个元素 {sym}：库里没有匹配的 POTCAR"})
            rows.append(row)
            continue
        else:
            if len(cands) == 1:
                e = cands[0]
            else:
                picked = None
                for suffix in (priority or DEFAULT_PRIORITY):
                    h = [c for c in cands if c.variant == suffix]
                    if h:
                        picked = h[0]
                        break
                e = picked or cands[0]
        entries.append(e)
        row["chosen"] = e.as_dict()
        if e.variant and not row.get("mapped_to"):
            row["note"] = f"多个变体按默认优先级自动选了 {e.title}；可用 --map {sym}={e.title} 固定"
        rows.append(row)

    if entries:
        issues.extend(check_order(entries, [r["element"] for r in rows if r["chosen"]]))
    return poscar_path, st, lib, entries, rows, issues, lib_n_files


def match_poscar(source: str | Path, lib_root: str | Path, *,
                 mapping: dict[str, str] | None = None,
                 priority: list[str] | None = None) -> dict:
    """把一个 POSCAR 与赝势库配对，返回可展示/可入报告的 dict（不写盘）。"""
    poscar_path, st, _lib, entries, rows, issues, lib_n_files = _select_entries(
        source, lib_root, mapping=mapping, priority=priority)
    chosen = [e.title for e in entries]
    return {
        "source": str(poscar_path),
        "natoms": st.natoms,
        # 元素去重首现序（展示与 rows 对齐）；逐原子序列对元素行没有意义
        "species": list(dict.fromkeys(st.species)),
        "counts": list(st.counts),
        "lib_root": str(Path(lib_root)),
        "lib_n_files": lib_n_files,
        "rows": rows,
        "chosen": chosen,
        "total_enmax": total_enmax(entries) if entries else None,
        "issues": issues,
        "ok": all(i.get("level") != "ERROR" for i in issues),
    }


def write_potcar_for(source: str | Path, lib_root: str | Path, out_dir: str | Path, *,
                     mapping: dict[str, str] | None = None,
                     priority: list[str] | None = None,
                     overwrite: bool = False) -> dict:
    """匹配并落盘：out_dir/POTCAR（拼接）+ out_dir/POTCAR.spec（清单）。

    绝不覆盖已有 POTCAR（除非 overwrite=True）——v6 批量产出时每个算例
    一个新目录，天然不冲突。
    """
    poscar_path, _st, _lib, entries, _rows, issues, _n = _select_entries(
        source, lib_root, mapping=mapping, priority=priority)
    missing = [r["element"] for r in _rows if r["missing"]]
    if missing:
        raise StructureError(
            "赝势库里缺少这些元素的 POTCAR，无法拼 POTCAR：" + ", ".join(missing))
    if not entries:
        raise StructureError("没有选出一个赝势（元素行为空？）")
    out = Path(out_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    potcar_path = out / "POTCAR"
    if potcar_path.exists() and not overwrite:
        raise FileConflict(
            f"{potcar_path} 已存在；绝不静默覆盖。确要重写请显式允许（overwrite=True）")
    text = concat(entries)
    spec = spec_text(entries)
    # 原子写：临时文件 + os.replace，进程中断不留半个 POTCAR
    tmp = potcar_path.with_suffix(".potcar.tmp")
    tmp.write_text(text, encoding="utf-8", errors="replace")
    os.replace(tmp, potcar_path)
    spec_path = out / "POTCAR.spec"
    tmp2 = spec_path.with_suffix(".spec.tmp")
    tmp2.write_text(spec, encoding="utf-8")
    os.replace(tmp2, spec_path)
    order_issues = check_order(entries, _st.atom_species())
    return {
        "source": str(poscar_path),
        "out_dir": str(out),
        "potcar": str(potcar_path),
        "spec": str(spec_path),
        "bytes": potcar_path.stat().st_size,
        "titles": [e.title for e in entries],
        "total_enmax": total_enmax(entries),
        "issues": issues + order_issues,
        "ok": True,
    }


# ---------------------------------------------------------------------------
# CLI —— python -m vasp_core.potcar <POSCAR 或目录> [--lib DIR] [--write]
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m vasp_core.potcar",
        description="把 POSCAR 与本地赝势库配对：显示每个元素的候选与选择，可一键拼 POTCAR")
    p.add_argument("poscar", help="POSCAR 文件路径，或包含 POSCAR 的目录")
    p.add_argument("--lib", default=None,
                   help="赝势库根目录（potpaw_PBE.54 这一层）；默认读 VASP_PP_DIR 或 ~/Optpaw_PBE.54")
    p.add_argument("--write", action="store_true", help="把匹配结果拼成 POTCAR 落盘")
    p.add_argument("--out", default=None, help="落盘目录（默认 POSCAR 所在目录）")
    p.add_argument("--map", dest="maps", action="append", default=[],
                   metavar="元素=TITEL", help="显式指定某元素用哪个变体，如 Mo=Mo_sv；可多次")
    p.add_argument("--json", action="store_true", help="输出 JSON（给程序读）")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    lib = args.lib or default_lib_root()
    mapping: dict[str, str] = {}
    for m in args.maps:
        if "=" not in m:
            print(f"[错误] --map 需要 元素=TITEL 形式，收到：{m}", file=sys.stderr)
            return 2
        k, v = m.split("=", 1)
        mapping[k.strip()] = v.strip()
    try:
        result = match_poscar(args.poscar, lib, mapping=mapping or None)
        if args.json:
            import json
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"POSCAR：{result['source']}（{result['natoms']} 原子，"
                  f"{''.join(f'{s}{c}' for s, c in zip(result['species'], result['counts']))}）")
            print(f"赝势库：{result['lib_root']}（{result['lib_n_files']} 个 POTCAR）")
            for row in result["rows"]:
                if row["missing"]:
                    print(f"  {row['index']}. {row['element']}  ✗ 库里没有")
                else:
                    ch = row["chosen"]
                    enmax = f"{ch['enmax']:.0f}" if ch.get("enmax") else "?"
                    print(f"  {row['index']}. {row['element']}  → {ch['title']}（ENMAX {enmax} eV，"
                          f"{row['n_candidates']} 个候选）"
                          + (f"  [map→{row['mapped_to']}]" if row.get("mapped_to") else ""))
            for iss in result["issues"]:
                if iss["level"] != "PASS":
                    print(f"  [{iss['level']}] {iss['message']}")
            if not result["ok"]:
                return 1
            if args.write:
                out_dir = args.out or str(Path(_resolve_poscar(args.poscar)).parent)
                w = write_potcar_for(args.poscar, lib, out_dir, mapping=mapping or None)
                print(f"已写入：{w['potcar']}（{w['bytes']} 字节）")
                print(f"  清单：{w['spec']}")
        return 0
    except Exception as exc:  # noqa: BLE001 —— CLI 边界，统一转成退出码
        print(f"[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
