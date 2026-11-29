"""数据库检索与下载（v5）：只支持 Materials Project 官方 API（需要 API key）。

【它做什么】
    1) 按化学式去 MP 官方 API（api.materialsproject.org）检索候选结构，带分页与总数；
    2) 选中一个候选，下载成 `materials\\mp_<id>\\POSCAR`（数值固定 16 位小数，
       与 MP 官网下载件同一格式——都走 vasp_core.poscar 的写出路径）；
    3) 记一份 `SOURCE.json`（id、URL、下载时间、许可）。下载下来的目录可以
       直接当"批量处理"的根目录用。

【它不做什么】
    - 不支持 OQMD/AFLOW/2Dmatpedia/C2DB（v5 起移除；CIF/POSCAR 本地导入仍可用）；
    - 没有 API key 时不做任何网络请求，也不会"静默回退"到旧的公开端点；
    - 不做计算，不判断结构好坏。

【为什么必须走官方 API】
    旧的公开 OPTIMADE 端点 `chemical_formula_reduced` 按 Hill 规则排序
    （LiFePO4 → FeLiO4P），用户原样写式必然 0 条，随后落入元素宽查再本地
    精筛，导致"库里 12 条只显示 4 条、其余全是垃圾"。官方 API 的
    `formula=` 参数按 reduced formula 精确匹配且接受常规写法，`meta.total_doc`
    给真实总数，`_skip/_limit` 给稳定分页。

【鉴权】请求头 `X-API-KEY: <key>`（现行）；返回 401 时自动改用查询参数
    `API_KEY=<key>` 再试一次（兼容旧版 key）。

运行示例：
    python -m vasp_core db search --formula MoS2 --limit 20
    python -m vasp_core db download --id mp-1434
    python -m vasp_core db import --path D:\\exported_cifs
"""

from __future__ import annotations

import argparse
import gzip
import json
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import paths as paths_mod
from .config import Config, load
from .errors import PrepError
from .poscar import Structure, write_poscar_text

# 元素符号表：用来把 "MoS2" 拆成 ["Mo","S"]，不做化学式合法性校验（那是 pymatgen 的事）
_ELEMENTS = {
    "H", "He", "Li", "Be", "B", "C", "N", "O", "F", "Ne", "Na", "Mg", "Al", "Si",
    "P", "S", "Cl", "Ar", "K", "Ca", "Sc", "Ti", "V", "Cr", "Mn", "Fe", "Co", "Ni",
    "Cu", "Zn", "Ga", "Ge", "As", "Se", "Br", "Kr", "Rb", "Sr", "Y", "Zr", "Nb",
    "Mo", "Tc", "Ru", "Rh", "Pd", "Ag", "Cd", "In", "Sn", "Sb", "Te", "I", "Xe",
    "Cs", "Ba", "La", "Ce", "Pr", "Nd", "Pm", "Sm", "Eu", "Gd", "Tb", "Dy", "Ho",
    "Er", "Tm", "Yb", "Lu", "Hf", "Ta", "W", "Re", "Os", "Ir", "Pt", "Au", "Hg",
    "Tl", "Pb", "Bi", "Po", "At", "Rn", "Fr", "Ra", "Ac", "Th", "Pa", "U", "Np",
    "Pu", "Am", "Cm", "Bk", "Cf", "Es", "Fm", "Md", "No", "Lr",
}

PROVIDERS = ("mp",)

# MP 请求重试：429/5xx/网络抖动时退避重试（1s/2s/4s + 0~0.3s 抖动）。
_MP_MAX_ATTEMPTS = 3
_MP_BACKOFF = (1.0, 2.0, 4.0)
_KEY_MISSING_MSG = (
    "MP 官方 API 需要 API key：到 https://materialsproject.org/api 免费申请，"
    "然后在网页「数据库」页粘贴保存，或设置环境变量 MP_API_KEY"
)
_KEY_INVALID_MSG = (
    "MP API key 无效或已过期：请到 https://materialsproject.org/api 重新生成，"
    "在网页「数据库」页更新，或改环境变量 MP_API_KEY"
)


@dataclass
class Candidate:
    """一条检索结果。字段保持"人看的 + 程序要的"混合，序列化时只输出这些。"""

    provider: str
    id: str
    formula: str = ""
    nsites: int = 0
    url: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "provider": self.provider,
            "id": self.id,
            "formula": self.formula,
            "nsites": self.nsites,
            "url": self.url,
            "extra": self.extra,
        }


@dataclass(frozen=True)
class SearchPage:
    """一页检索结果 + 全库命中总数（total 来自 MP 的 meta.total_doc，非本地裁剪）。"""

    items: list[Candidate]
    total: int
    offset: int
    limit: int

    def to_dict(self) -> dict:
        return {
            "items": [c.to_dict() for c in self.items],
            "total": self.total,
            "offset": self.offset,
            "limit": self.limit,
        }


# ---------------------------------------------------------------- 基础工具

def elements_of(formula: str) -> list[str]:
    """把 "MoS2" / "Mo S2" 拆成元素列表（按出现顺序、去重）。

    【为什么不用正则一次到位】"C" 和 "Ca" 的歧义只有化学式解析器能判；
    这里只服务于"检索时按元素过滤"，所以按最长匹配 + 元素表校验即可。
    """
    s = re.sub(r"[^A-Za-z]", "", formula or "")
    out: list[str] = []
    i = 0
    while i < len(s):
        two = s[i:i + 2]
        one = s[i:i + 1]
        nxt = s[i + 2:i + 3]
        # 双字母元素优先，但不能把 "CO"（C+O）误判成 "Co"
        if len(two) == 2 and two in _ELEMENTS and not nxt.islower():
            sym = two
            i += 2
        elif one in _ELEMENTS:
            sym = one
            i += 1
        else:
            i += 1
            continue
        if sym not in out:
            out.append(sym)
    if not out:
        raise PrepError(f"看不出化学式里的元素：{formula!r}（示例：MoS2、Bi2O3）")
    return out


def parse_formula(formula: str) -> dict[str, int]:
    """把 "LiFePO4" 解析成 {"Li":1,"Fe":1,"P":1,"O":4}（按出现顺序）。

    切分规则与 elements_of 相同（双字母优先、CO≠Co）；每个元素后的数字可有
    可无，缺省为 1。解析不出任何元素就报错。
    """
    s = re.sub(r"[^A-Za-z0-9]", "", formula or "")
    out: dict[str, int] = {}
    i = 0
    while i < len(s):
        two = s[i:i + 2]
        one = s[i:i + 1]
        nxt = s[i + 2:i + 3]
        if len(two) == 2 and two in _ELEMENTS and not nxt.islower():
            sym, i = two, i + 2
        elif one in _ELEMENTS:
            sym, i = one, i + 1
        else:
            i += 1
            continue
        j = i
        while j < len(s) and s[j].isdigit():
            j += 1
        n = int(s[i:j]) if j > i else 1
        out[sym] = out.get(sym, 0) + n
        i = j
    if not out:
        raise PrepError(f"看不出化学式里的元素：{formula!r}（示例：MoS2、Bi2O3）")
    return out


class HttpError(PrepError):
    """带 HTTP 状态码的 PrepError：让调用方能区分 401（key 问题）与 429/5xx（限流）。"""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _http_get(url: str, timeout: int = 30, *, headers: dict | None = None,
              gzip_ok: bool = True) -> bytes:
    """GET 一个 URL；把 HTTP 错误翻译成中文，避免网页上只看到 403/404。

    【坑】异常顺序：HTTPError 是 OSError 的子类，必须先接它；
    连接被远端重置（ConnectionResetError）发生在读响应阶段，不走 URLError。
    """
    req = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "User-Agent": "vasp-prep/2.2 (+https://github.com/)",
        **(headers or {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            if gzip_ok and resp.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            return data
    except urllib.error.HTTPError as exc:
        raise HttpError(exc.code, f"数据库返回 HTTP {exc.code}：{url}") from exc
    except urllib.error.URLError as exc:
        raise PrepError(f"连不上数据库（网络/代理/超时）：{exc.reason}") from exc
    except OSError as exc:  # 含 ConnectionResetError / 读响应阶段断连
        raise PrepError(f"连接中断（网络/代理问题）：{type(exc).__name__}") from exc


def _http_json(url: str, timeout: int = 30, *, headers: dict | None = None) -> dict:
    raw = _http_get(url, timeout, headers=headers)
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise PrepError(f"数据库返回的不是 JSON：{url}（{exc}）") from exc


def _norm_formula(s: str) -> str:
    """把化学式压成"只留字母+数字、小写"的串，用来宽松比较 MoS2 / S2Mo / mo s2。"""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _hill_formula(species: list[str] | dict[str, int]) -> str:
    """按 Hill 规则拼化学式：有 C 时 C、H 在前，其余按字母序；数量 1 不写。

    species 可以是逐原子元素列表（["Mo","S","S"]）或 {元素: 数量}。
    【为什么要自己算】MP 的 reduced formula 按 Hill 规则排序（LiFePO4 →
    FeLiO4P），把用户原样写的式子直接发过去会查不到；先按原子归一化再发。
    """
    if isinstance(species, dict):
        counts = dict(species)
    else:
        counts: dict[str, int] = {}
        for s in species:
            counts[s] = counts.get(s, 0) + 1
    keys = list(counts)
    if "C" in counts:
        keys.sort(key=lambda s: (s != "C", s != "H", s))
    else:
        keys.sort()
    return "".join(k + (str(counts[k]) if counts[k] > 1 else "") for k in keys)


# ---------------------------------------------------------------- MP 官方 API

def _mp_get(path: str, params: dict, cfg: Config,
            timeout: float | None = None) -> dict:
    """调 MP 官方 API：鉴权 + 限流重试，返回解析后的 JSON dict。

    【鉴权】现行 key 走请求头 `X-API-KEY`；返回 401 时换查询参数 `API_KEY=`
    再试（旧版 key 只认这种）。两种都 401 → key 无效/过期。
    【重试】429 与 5xx、连接被重置/超时 → 指数退避重试，共 _MP_MAX_ATTEMPTS 次。
    【安全】错误消息里绝不能带完整 URL——legacy 方式的 key 在查询参数里。
    """
    key = (cfg.db.mp_api_key or "").strip()
    if not key:
        raise PrepError(_KEY_MISSING_MSG)  # 没有 key 就一步都不发请求
    base = cfg.db.mp_api.rstrip("/")
    timeout = timeout or cfg.db.timeout
    last_desc = "未知错误"
    legacy = False  # True = key 放查询参数（旧版兼容）
    attempts = 0
    while attempts < _MP_MAX_ATTEMPTS:
        attempts += 1
        q = dict(params)
        headers = {}
        if legacy:
            q["API_KEY"] = key
        else:
            headers["X-API-KEY"] = key
        url = f"{base}{path}?{urllib.parse.urlencode(q)}"
        try:
            return _http_json(url, timeout, headers=headers)
        except HttpError as exc:
            if exc.code == 401 and not legacy:
                legacy = True   # 换鉴权方式重发，不消耗退避次数
                attempts -= 1
                continue
            if exc.code == 401:
                raise PrepError(_KEY_INVALID_MSG) from exc
            if exc.code != 429 and exc.code < 500:
                # 400/404 等：参数或 id 不对，重试也没用；消息只带 path 不带 URL
                raise HttpError(exc.code, f"MP 接口返回 HTTP {exc.code}（请检查化学式或 id）") from exc
            last_desc = f"HTTP {exc.code}"
        except PrepError as exc:  # 连接中断 / 非 JSON（HttpError 之外）
            last_desc = str(exc).split("：")[0]
        if attempts < _MP_MAX_ATTEMPTS:
            time.sleep(_MP_BACKOFF[min(attempts - 1, len(_MP_BACKOFF) - 1)]
                       + random.uniform(0, 0.3))
    raise PrepError(f"MP 接口暂时不可用（{last_desc}），请稍后再试；"
                    "若持续失败请检查网络或代理")


def search_page(formula: str, limit: int = 20, offset: int = 0,
                cfg: Config | None = None) -> SearchPage:
    """按化学式检索 MP，返回一页结果 + 全库总数。

    【坑（旧实现的 bug 2 根因）】不要在拿到结果后再按本地化学式比较裁剪：
    `formula=` 已由 MP 保证成分一致，本地二次精筛只会把结果砍到只剩几条。
    `_sort_fields=material_id` 保证分页顺序稳定；若 MP 不认这个参数（400）
    就去掉重试一次，此时极端情况可能出现跨页重复。
    """
    cfg = cfg or load()
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    counts = parse_formula(formula)
    hill = _hill_formula(counts)
    params = {
        "formula": hill,
        "_limit": limit,
        "_skip": offset,
        "_fields": "material_id,formula_pretty,nsites,symmetry,is_stable",
        "_sort_fields": "material_id",
    }
    try:
        data = _mp_get("/materials/summary/", params, cfg)
    except HttpError as exc:
        if exc.code == 400:  # 端点不认 _sort_fields：去掉排序参数重试
            params.pop("_sort_fields", None)
            data = _mp_get("/materials/summary/", params, cfg)
        else:
            raise
    docs = data.get("data") or []
    total = int((data.get("meta") or {}).get("total_doc") or 0)
    if not docs and total == 0 and len(counts) >= 2:
        # 化学式兜底：极少数记录的 reduced formula 与 Hill 序不一致，
        # 改按"元素组合"（chemsys，字母序连字符）再查一次。
        alt = dict(params)
        alt.pop("formula")
        alt["chemsys"] = "-".join(sorted(counts))
        data = _mp_get("/materials/summary/", alt, cfg)
        docs = data.get("data") or []
        total = int((data.get("meta") or {}).get("total_doc") or 0)
    items: list[Candidate] = []
    for doc in docs:
        mid = str(doc.get("material_id") or "")
        sym = doc.get("symmetry") or {}
        items.append(Candidate(
            provider="mp",
            id=mid,
            formula=str(doc.get("formula_pretty") or hill),
            nsites=int(doc.get("nsites") or 0),
            url=f"{cfg.db.mp_api.rstrip('/')}/materials/summary/?material_ids={mid}",
            extra={"space_group": str(sym.get("symbol") or ""),
                   "is_stable": bool(doc.get("is_stable"))},
        ))
    return SearchPage(items=items, total=total, offset=offset, limit=limit)


def search(formula: str, limit: int = 20, cfg: Config | None = None,
           offset: int = 0) -> list[Candidate]:
    """只取结果的兼容入口（网页/命令行要总数与翻页时用 search_page）。"""
    return search_page(formula, limit=limit, offset=offset, cfg=cfg).items


def _structure_from_mp_doc(doc: dict) -> Structure:
    """把 MP summary 文档的 structure 字段转成我们的 Structure（分数坐标）。

    MP 返回的是 pymatgen MSON：structure.lattice.matrix 是 3×3 晶格（行向量），
    structure.sites[i].abc 是分数坐标、sites[i].species[0].element 是元素。
    """
    st_data = doc.get("structure") or {}
    lat = st_data.get("lattice") or {}
    matrix = lat.get("matrix")
    sites = st_data.get("sites") or []
    if not matrix or not sites:
        raise PrepError("这条 MP 记录缺晶格/位点数据，无法生成 POSCAR")
    species: list[str] = []
    fracs: list[list[float]] = []
    for site in sites:
        sp = site.get("species") or []
        if not sp:
            raise PrepError("这条 MP 记录的位点缺元素信息，无法生成 POSCAR")
        sym = str(sp[0].get("element") or sp[0].get("label") or "")
        if not sym:
            raise PrepError("这条 MP 记录的位点元素为空，无法生成 POSCAR")
        abc = site.get("abc")
        if not abc:
            raise PrepError("这条 MP 记录的位点缺分数坐标，无法生成 POSCAR")
        species.append(sym)
        fracs.append([float(v) for v in abc])
    # 按元素首次出现分组（VASP 要求同元素连续），保持"先出现的元素在前"
    order: list[str] = []
    for sym in species:
        if sym not in order:
            order.append(sym)
    counts = [sum(1 for s in species if s == sym) for sym in order]
    ordered = [f for target in order for f, s in zip(fracs, species) if s == target]
    st = Structure(
        comment="", scale_raw=1.0,
        lattice_raw=[[float(x) for x in row] for row in matrix],
        species=order, counts=counts, coords=[], coord_mode="direct",
    )
    st.set_frac(ordered)
    return st


def download(cand: Candidate, cfg: Config | None = None, subdir: str = "",
             force: bool = False, timeout: int | None = None) -> Path:
    """下载一个 MP 结构到 materials\\[子文件夹]\\mp_<id>\\{POSCAR,SOURCE.json}。

    【格式】POSCAR 由 vasp_core.poscar.write_poscar_text 统一写出——数值固定
    16 位小数，与 MP 官网下载件（pymatgen 生成）一致。
    """
    cfg = cfg or load()
    timeout = timeout or cfg.db.timeout
    if cand.provider != "mp":
        raise PrepError(f"目前只支持 MP 下载（收到 {cand.provider!r}）")
    root = paths_mod.materials_dir(cfg)
    if subdir:
        root = root / paths_mod.safe_name(subdir, fallback="db")
    sid = re.sub(r"[^A-Za-z0-9._-]", "_", cand.id) or "unknown"
    dest = root / f"{cand.provider}_{sid}"
    if dest.exists() and not force:
        if (dest / "POSCAR").exists():
            return dest
        raise PrepError(f"目录已存在但没有 POSCAR：{dest}（加 force 覆盖）")

    data = _mp_get(
        "/materials/summary/",
        {"material_ids": cand.id,
         "_fields": "material_id,formula_pretty,nsites,structure,symmetry,is_stable"},
        cfg, timeout,
    )
    docs = data.get("data") or []
    if isinstance(docs, dict):  # 有的端点对单 id 直接给对象
        docs = [docs]
    if not docs:
        raise PrepError(f"MP 里查不到这个 id：{cand.id}")
    doc = docs[0]
    pretty = str(doc.get("formula_pretty") or cand.formula or cand.id)
    st = _structure_from_mp_doc(doc)
    text = write_poscar_text(st, comment=f"{pretty} ({cand.id}) from Materials Project")

    dest.mkdir(parents=True, exist_ok=True)
    (dest / "POSCAR").write_text(text, encoding="utf-8")
    (dest / "SOURCE.json").write_text(json.dumps({
        "provider": "mp", "id": cand.id, "formula": pretty,
        "url": f"{cfg.db.mp_api.rstrip('/')}/materials/summary/?material_ids={cand.id}",
        "query": cand.extra.get("query", ""),
        "downloaded_at": datetime.now().isoformat(timespec="seconds"),
        "license": "Materials Project data — CC BY 4.0",
        "note": "由 vasp_core.db 经 MP 官方 API 下载，分数坐标，数值 16 位小数",
        "structure_source": "MP /materials/summary",
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return dest


# ---------------------------------------------------------------- 导入

def _cif_to_poscar_text(cif_path: Path) -> str:
    """CIF → POSCAR。借 pymatgen（只在导入 CIF 时才需要它，没装就给明确提示）。"""
    try:
        from pymatgen.core import Structure
    except ImportError as exc:
        raise PrepError("导入 CIF 需要 pymatgen：在 chgnet_env 里安装后重试"
                        "（pip install pymatgen）") from exc
    st = Structure.from_file(str(cif_path))
    return st.to(fmt="poscar")


def import_file(path: Path, provider: str = "import", subdir: str = "",
                cfg: Config | None = None, force: bool = False) -> Path:
    """把一个文件（POSCAR/CIF）转成 materials\\<provider>_<文件名>\\POSCAR。"""
    cfg = cfg or load()
    if not path.exists():
        raise PrepError(f"找不到文件：{path}")
    sid = re.sub(r"[^A-Za-z0-9._-]", "_", path.stem) or "import"
    root = paths_mod.materials_dir(cfg)
    if subdir:
        root = root / paths_mod.safe_name(subdir, fallback="db")
    dest = root / f"{provider}_{sid}"
    if dest.exists() and not force:
        return dest
    suffix = path.suffix.lower()
    if suffix in (".cif", ".mcif"):
        text = _cif_to_poscar_text(path)
    elif suffix in (".vasp", ".poscar", "") or path.name.upper() in ("POSCAR", "CONTCAR"):
        text = path.read_text(encoding="utf-8", errors="replace")
    elif suffix == ".zip":
        dest.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path) as zf:
            def _looks_like_structure(name: str) -> bool:
                base = Path(name).name.upper()
                return (base in ("POSCAR", "CONTCAR")
                        or name.lower().endswith((".cif", ".mcif", ".vasp", ".poscar")))

            names = [n for n in zf.namelist() if _looks_like_structure(n)]
            if not names:
                raise PrepError(f"zip 里没有 CIF/POSCAR：{path}")
            inner = names[0]
            data = zf.read(inner)
        tmp = dest / Path(inner).name
        tmp.write_bytes(data)
        return import_file(tmp, provider=provider, subdir=subdir, cfg=cfg, force=True)
    else:
        raise PrepError(f"不认识这个格式：{path.suffix}（支持 POSCAR/CIF/zip）")

    dest.mkdir(parents=True, exist_ok=True)
    (dest / "POSCAR").write_text(text, encoding="utf-8")
    (dest / "SOURCE.json").write_text(json.dumps({
        "provider": provider, "id": sid, "source_file": str(path),
        "imported_at": datetime.now().isoformat(timespec="seconds"),
        "note": "由本地文件导入（ICSD/Materials Cloud/中科院二维铁电库导出）",
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return dest


def import_folder(root: str | Path, provider: str = "import", subdir: str = "",
                  cfg: Config | None = None, force: bool = False) -> list[Path]:
    """把一个目录里的所有 CIF/POSCAR/zip 逐个导入；单个失败不影响其它。"""
    root = Path(root).expanduser()
    if not root.is_dir():
        raise PrepError(f"不是文件夹：{root}")
    files = [p for p in sorted(root.rglob("*"))
             if p.is_file() and (p.suffix.lower() in (".cif", ".mcif", ".vasp", ".poscar", ".zip")
                                 or p.name.upper() in ("POSCAR", "CONTCAR"))]
    out: list[Path] = []
    errors: list[str] = []
    for p in files:
        try:
            out.append(import_file(p, provider=provider, subdir=subdir, cfg=cfg, force=force))
        except PrepError as exc:
            errors.append(f"{p.name}: {exc}")
    if not out and errors:
        raise PrepError("一个都没导入成功：\n  " + "\n  ".join(errors[:8]))
    return out


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m vasp_core db",
                                description="从 Materials Project（官方 API）检索/下载结构，或导入本地 CIF/POSCAR")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", help="按化学式检索候选（需要 MP API key）")
    s.add_argument("--formula", required=True)
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--offset", type=int, default=0, help="从第几条开始（翻页用）")
    s.add_argument("--json", action="store_true")

    d = sub.add_parser("download", help="下载一个候选到 materials\\")
    d.add_argument("--id", required=True, help="MP 的材料 id，如 mp-1434")
    d.add_argument("--formula", default="")
    d.add_argument("--subdir", default="", help="放到 materials\\<子文件夹>\\ 下")
    d.add_argument("--force", action="store_true")
    d.add_argument("--json", action="store_true")

    i = sub.add_parser("import", help="导入本地 CIF/POSCAR/zip")
    i.add_argument("--path", required=True)
    i.add_argument("--provider", default="import")
    i.add_argument("--subdir", default="")
    i.add_argument("--force", action="store_true")
    i.add_argument("--json", action="store_true")
    return p


def main(argv: list[str] | None = None, cfg: Config | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = cfg or load()  # 测试传入现成 cfg，避免误用真实 materials/ 目录
    try:
        if args.cmd == "search":
            page = search_page(args.formula, limit=args.limit, offset=args.offset, cfg=cfg)
            items = [c.to_dict() for c in page.items]
            if args.json:
                print(json.dumps({"ok": True, "items": items, "total": page.total,
                                  "offset": page.offset, "limit": page.limit},
                                 ensure_ascii=False, indent=2))
            else:
                if not items:
                    print("没有找到；换个化学式试试。")
                for it in items:
                    print(f"{it['provider']:10s} {it['id']:24s} {it['formula']:12s} "
                          f"nsites={it['nsites']:4d} {it['url']}")
                print(f"共 {page.total} 条（第 {page.offset + 1}–{page.offset + len(items)} 条）")
            return 0
        if args.cmd == "download":
            cand = Candidate(provider="mp", id=args.id, formula=args.formula)
            dest = download(cand, cfg, subdir=args.subdir, force=args.force)
            if args.json:
                print(json.dumps({"ok": True, "path": str(dest)}, ensure_ascii=False))
            else:
                print(f"已下载：{dest}\\POSCAR")
            return 0
        if args.cmd == "import":
            p = Path(args.path).expanduser()
            dirs = import_folder(p, provider=args.provider, subdir=args.subdir,
                                 cfg=cfg, force=args.force) if p.is_dir() else [
                import_file(p, provider=args.provider, subdir=args.subdir, cfg=cfg, force=args.force)]
            if args.json:
                print(json.dumps({"ok": True, "paths": [str(d) for d in dirs]},
                                 ensure_ascii=False, indent=2))
            else:
                for d in dirs:
                    print(f"已导入：{d}\\POSCAR")
            return 0
    except PrepError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
