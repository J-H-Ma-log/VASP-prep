"""v6.0.0 相似材料检索（find_similar）+ 批量下载（download_similar）。

MP 官方 API 的 /materials/summary/ 端点本身就带元素/性质过滤参数
（2026-12 实测）：elements= 任一包含、nelements= 元素数、
band_gap_min/max、is_stable、nsites_max、chemsys= 精确组合。
"相似"在这里拆成可配置的检索维度，由智能体把自然语言翻译成参数。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import Config
from .db import Candidate, _mp_get, elements_of
from .errors import PrepError

_FIELDS = ("material_id,formula_pretty,chemsys,nsites,symmetry,"
           "is_stable,band_gap")

# 每页最多 100（MP 端点硬上限）；similar 检索默认封顶 200 条足够铺算例
_PAGE_LIMIT = 100


def build_params(source_elems: list[str], *, mode: str = "subset",
                 max_elements: int | None = None, gap_min: float | None = None,
                 gap_max: float | None = None, stable: bool = True,
                 nsites_max: int | None = None) -> dict:
    """把检索维度翻译成 MP 查询参数。

    mode：
      subset    —— 含任一源元素的材料（elements=逗号连接；最宽的"相似体系"）
      same      —— 与源同元素组合（chemsys=Mo-S 精确体系）
      元素数字面量 "2"/"3" —— 含任一源元素且恰好 N 元（elements+nelements）
    """
    mode = str(mode or "subset").strip().lower()
    elems = sorted({e.capitalize() for e in source_elems})
    params: dict = {"_fields": _FIELDS, "_sort_fields": "material_id"}
    if mode == "same":
        params["chemsys"] = "-".join(elems)
    else:
        params["elements"] = ",".join(elems)
        ne = None
        if mode.isdigit():
            ne = int(mode)
        elif max_elements:
            ne = int(max_elements)
        if ne:
            params["nelements"] = ne
    if stable:
        params["is_stable"] = True
    if gap_min is not None:
        params["band_gap_min"] = float(gap_min)
    if gap_max is not None:
        params["band_gap_max"] = float(gap_max)
    if nsites_max:
        params["nsites_max"] = int(nsites_max)
    return params


def find_similar(source: str, *, mode: str = "subset",
                 max_elements: int | None = None,
                 gap_min: float | None = None, gap_max: float | None = None,
                 stable: bool = True, nsites_max: int | None = None,
                 limit: int = 50, cfg: Config | None = None) -> dict:
    """按源 POSCAR 的元素组合检索相似材料，返回候选清单（不落盘）。

    limit 封顶 200：算例批量产出不是数据挖掘，够铺 BN 式目录即可。
    """
    from .config import load as config_load
    from .poscar import read_poscar
    cfg = cfg or config_load()
    st = read_poscar(source)
    elems = elements_of("".join(st.species))
    limit = max(1, min(int(limit), 200))
    params = build_params(elems, mode=mode, max_elements=max_elements,
                          gap_min=gap_min, gap_max=gap_max, stable=stable,
                          nsites_max=nsites_max)
    items: list[Candidate] = []
    offset = 0
    while len(items) < limit:
        page = dict(params, _limit=min(_PAGE_LIMIT, limit - len(items)),
                    _skip=offset)
        try:
            data = _mp_get("/materials/summary/", page, cfg)
        except Exception as exc:  # noqa: BLE001 —— _sort_fields 不认时去掉重试
            if "_sort_fields" in page:
                params.pop("_sort_fields")
                continue
            raise
        docs = data.get("data") or []
        total = int((data.get("meta") or {}).get("total_doc") or 0)
        for doc in docs:
            mid = str(doc.get("material_id") or "")
            if not mid:
                continue
            sym = doc.get("symmetry") or {}
            items.append(Candidate(
                provider="mp", id=mid,
                formula=str(doc.get("formula_pretty") or ""),
                nsites=int(doc.get("nsites") or 0),
                url=f"{cfg.db.mp_api.rstrip('/')}/materials/summary/?material_ids={mid}",
                extra={"chemsys": str(doc.get("chemsys") or ""),
                       "space_group": str(sym.get("symbol") or ""),
                       "is_stable": bool(doc.get("is_stable")),
                       "band_gap": doc.get("band_gap"),
                       "query_mode": str(mode),
                       "source_elements": ",".join(elems)},
            ))
        if len(docs) < page["_limit"] or offset + len(docs) >= total:
            break
        offset += len(docs)
    return {"source": str(Path(source)), "source_elements": elems,
            "mode": str(mode), "total": total, "returned": len(items),
            "candidates": [c.to_dict() for c in items]}


def download_similar(candidates: list[dict] | list[Candidate], *,
                     subdir: str = "similar", cfg: Config | None = None,
                     force: bool = False) -> dict:
    """把 find_similar 的候选批量落到 materials/<subdir>/mp_<id>/。

    复用 db.download（POSCAR 16 位小数 + SOURCE.json）；单条失败只记录
    不中断（网络抖动不该毁掉整批）；已存在且没 force 的直接跳过。
    """
    from .config import load as config_load
    cfg = cfg or config_load()
    from .db import download
    ok: list[dict] = []
    failed: list[dict] = []
    skipped = 0
    for cand in candidates:
        if isinstance(cand, dict):
            cand = Candidate(provider=cand.get("provider", "mp"),
                             id=str(cand.get("id") or ""),
                             formula=str(cand.get("formula") or ""),
                             nsites=int(cand.get("nsites") or 0),
                             url=str(cand.get("url") or ""),
                             extra=dict(cand.get("extra") or {}))
        if cand.provider != "mp" or not cand.id:
            failed.append({"id": getattr(cand, "id", "?"),
                           "error": "不是 MP 候选（缺 provider/id）"})
            continue
        try:
            dest = download(cand, cfg=cfg, subdir=subdir, force=force)
            if (dest / "POSCAR").exists():
                ok.append({"id": cand.id, "formula": cand.formula,
                           "dir": str(dest)})
            else:  # download 对"已存在"静默返回 → 视为跳过
                skipped += 1
                skipped_note = {"id": cand.id, "dir": str(dest)}
                if skipped_note not in ok:
                    ok.append(skipped_note)
        except Exception as exc:  # noqa: BLE001
            failed.append({"id": cand.id, "error": str(exc)[:160]})
    return {"subdir": subdir, "n_candidates": len(candidates),
            "downloaded": len(ok), "failed": failed,
            "results": ok}


def build_parser():
    import argparse
    p = argparse.ArgumentParser(
        prog="python -m vasp_core.similar",
        description="按源 POSCAR 的元素组合检索 MP 相似材料（v6.0.0）")
    p.add_argument("source", help="POSCAR 文件或含 POSCAR 的目录")
    p.add_argument("--mode", default="subset",
                   help="subset（含任一源元素）/ same（同元素组合）/ 2、3（限定元素数）")
    p.add_argument("--max-elements", type=int, default=None)
    p.add_argument("--gap-min", type=float, default=None)
    p.add_argument("--gap-max", type=float, default=None)
    p.add_argument("--no-stable", action="store_true")
    p.add_argument("--nsites-max", type=int, default=None)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--download", action="store_true", help="顺带批量下载")
    p.add_argument("--subdir", default="similar")
    p.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    from .config import load as config_load
    args = build_parser().parse_args(argv)
    cfg = config_load()
    try:
        res = find_similar(args.source, mode=args.mode,
                           max_elements=args.max_elements,
                           gap_min=args.gap_min, gap_max=args.gap_max,
                           stable=not args.no_stable,
                           nsites_max=args.nsites_max, limit=args.limit,
                           cfg=cfg)
        if args.download:
            dl = download_similar(res["candidates"], subdir=args.subdir, cfg=cfg)
            res["download"] = {k: v for k, v in dl.items() if k != "results"}
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"源元素：{','.join(res['source_elements'])}（mode={res['mode']}）"
                  f"  命中 {res['returned']}/{res['total']}")
            for c in res["candidates"][:20]:
                gap = c["extra"].get("band_gap")
                gap_s = f"{gap:.2f}" if isinstance(gap, (int, float)) else "-"
                print(f"  {c['id']:<14} {c['formula']:<12} nsites={c['nsites']:<4}"
                      f" gap={gap_s}  {c['extra'].get('chemsys','')}")
            if args.download:
                d = res["download"]
                print(f"下载：成功 {d['downloaded']}  失败 {len(d['failed'])}")
        return 0
    except PrepError as exc:
        print(f"[错误] {exc}")
        return exc.code if isinstance(exc.code, int) else 1


if __name__ == "__main__":
    raise SystemExit(main())
