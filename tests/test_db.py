"""db.py 的单元测试：不联网、不依赖 pymatgen。

【怎么做到不联网】把 `db._http_json` 换成假函数，返回手写的 MP summary 文档；
鉴权、重试、分页、解析、落盘、命名、错误提示全部照真跑。
真网络只在用户实际使用时才走，测试不该因为断网/库临时故障变红。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import unittest
import uuid
import zipfile
from pathlib import Path

from vasp_core import db
from vasp_core.config import ROOT, load
from vasp_core.errors import PrepError

POSCAR_CU = """Cu fcc primitive
   1.00000000000000
     2.5527000000    0.0000000000    0.0000000000
     1.2763500000    2.2107000000    0.0000000000
     1.2763500000    0.7369000000    2.0842000000
   Cu
     1
Direct
     0.0000000000    0.0000000000    0.0000000000
"""

# 一条最小的 MP summary 文档（pymatgen MSON 结构）：正交晶格 + 2 个原子（Mo、S）
MP_DOC = {
    "material_id": "mp-999",
    "formula_pretty": "MoS",
    "nsites": 2,
    "is_stable": True,
    "symmetry": {"symbol": "P-6m2"},
    "structure": {
        "lattice": {
            "matrix": [[3.0, 0.0, 0.0], [0.0, 3.0, 0.0], [0.0, 0.0, 10.0]],
            "a": 3.0, "b": 3.0, "c": 10.0, "alpha": 90.0, "beta": 90.0, "gamma": 90.0,
        },
        "sites": [
            {"species": [{"element": "Mo", "occu": 1.0}], "abc": [0.0, 0.0, 0.0]},
            {"species": [{"element": "S", "occu": 1.0}], "abc": [0.3333333333333333, 0.6666666666666666, 0.5]},
        ],
    },
}


class Base(unittest.TestCase):
    def setUp(self) -> None:
        root = ROOT / "tests" / "_tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.tmp = root / f"db_{uuid.uuid4().hex[:10]}"
        self.tmp.mkdir(parents=True, exist_ok=False)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        # 隔离环境变量：本机若真设了 MP_API_KEY，"无 key"用例会被它破坏
        for name in ("MP_API_KEY", "VASP_PREP_MP_API"):
            self._saved_env[name] = os.environ.pop(name, None)
        self.addCleanup(self._restore_env)
        # 把 materials 指到测试目录，别污染仓库
        self.cfg = load()
        self.cfg.paths.materials_dir = str(self.tmp / "materials")
        self.cfg.paths.cache_dir = str(self.tmp / "cache")

    _saved_env: dict = {}

    def _restore_env(self) -> None:
        for name, val in self._saved_env.items():
            if val is not None:
                os.environ[name] = val

    def with_key(self, key: str = "test-key-abc123") -> None:
        self.cfg.db.mp_api_key = key

    def fake_db(self, results=None, calls=None, headers_log=None, meta=None):
        """替换 _http_json：按序返回 results（元素是 dict 或 Exception），记录调用。"""

        def _fake(url, timeout=30, headers=None):
            if calls is not None:
                calls.append(url)
            if headers_log is not None:
                headers_log.append(headers or {})
            if not results:
                return {"data": [MP_DOC], "meta": meta or {"total_doc": 57}}
            item = results.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        orig = db._http_json
        db._http_json = _fake
        self.addCleanup(lambda: setattr(db, "_http_json", orig))

    @staticmethod
    def ok_page(docs=None, total=57) -> dict:
        return {"data": [MP_DOC] if docs is None else docs,
                "meta": {"total_doc": total}}


class TestHelpers(Base):
    def test_elements_of(self):
        self.assertEqual(db.elements_of("MoS2"), ["Mo", "S"])
        self.assertEqual(db.elements_of("Bi2O3"), ["Bi", "O"])
        self.assertEqual(db.elements_of("CO"), ["C", "O"])  # 不能误判成 Co
        with self.assertRaises(PrepError):
            db.elements_of("123")

    def test_parse_formula(self):
        self.assertEqual(db.parse_formula("MoS2"), {"Mo": 1, "S": 2})  # MoS2 = Mo1 S2
        self.assertEqual(db.parse_formula("LiFePO4"), {"Li": 1, "Fe": 1, "P": 1, "O": 4})
        self.assertEqual(db.parse_formula("CO"), {"C": 1, "O": 1})   # C+O，不是 Co
        self.assertEqual(db.parse_formula("Co"), {"Co": 1})
        self.assertEqual(db.parse_formula("Mo S2"), {"Mo": 1, "S": 2})  # 空格被忽略
        with self.assertRaises(PrepError):
            db.parse_formula("123")

    def test_hill_formula(self):
        self.assertEqual(db._hill_formula(["Mo", "S", "S"]), "MoS2")
        self.assertEqual(db._hill_formula(["S", "Mo"]), "MoS")
        self.assertEqual(db._hill_formula(["C", "H", "O", "H"]), "CH2O")
        # dict 入参：LiFePO4 按 Hill 规则必须变成 FeLiO4P（MP 的排序规则）
        self.assertEqual(db._hill_formula({"Li": 1, "Fe": 1, "P": 1, "O": 4}), "FeLiO4P")

    def test_norm_formula(self):
        self.assertEqual(db._norm_formula("Mo S2"), "mos2")
        self.assertEqual(db._norm_formula("S2Mo"), "s2mo")


class TestSearch(Base):
    def test_no_key_means_no_request(self):
        """没配 key：立即报错，且一个网络请求都不发。"""
        calls: list[str] = []
        self.fake_db(calls=calls)
        with self.assertRaises(PrepError) as ctx:
            db.search_page("MoS2", cfg=self.cfg)
        self.assertIn("API key", str(ctx.exception))
        self.assertEqual(calls, [])  # 绝不能静默回退到公开端点

    def test_search_sends_hill_formula_and_auth_header(self):
        calls: list[str] = []
        hs: list[dict] = []
        self.with_key("k-123")
        self.fake_db(calls=calls, headers_log=hs)
        page = db.search_page("LiFePO4", limit=20, offset=0, cfg=self.cfg)
        # 用户写 LiFePO4，发出去的必须是 Hill 序 FeLiO4P（bug 2 根因修复）
        self.assertIn("formula=FeLiO4P", calls[0])
        self.assertNotIn("LiFePO4", calls[0])
        self.assertIn("_limit=20", calls[0])
        self.assertIn("_skip=0", calls[0])
        self.assertIn("_sort_fields=material_id", calls[0])
        self.assertEqual(hs[0].get("X-API-KEY"), "k-123")
        self.assertEqual(page.total, 57)
        self.assertEqual(page.items[0].id, "mp-999")
        self.assertEqual(page.items[0].formula, "MoS")
        self.assertEqual(page.items[0].extra["space_group"], "P-6m2")
        self.assertTrue(page.items[0].extra["is_stable"])

    def test_pagination_params(self):
        calls: list[str] = []
        self.with_key()
        self.fake_db(calls=calls)
        db.search_page("MoS2", limit=5, offset=10, cfg=self.cfg)
        self.assertIn("_limit=5", calls[0])
        self.assertIn("_skip=10", calls[0])

    def test_401_falls_back_to_legacy_query_key(self):
        """现行 header 方式 401 → 自动换查询参数 API_KEY=（旧版 key）。"""
        calls: list[str] = []
        hs: list[dict] = []
        self.with_key("legacy-key")
        self.fake_db(results=[db.HttpError(401, "HTTP 401"), self.ok_page()],
                     calls=calls, headers_log=hs)
        page = db.search_page("MoS2", cfg=self.cfg)
        self.assertEqual(page.total, 57)
        self.assertEqual(len(calls), 2)
        self.assertEqual(hs[0].get("X-API-KEY"), "legacy-key")
        self.assertNotIn("API_KEY=", calls[0])
        self.assertNotIn("X-API-KEY", (hs[1] or {}))
        self.assertIn("API_KEY=legacy-key", calls[1])

    def test_401_twice_means_invalid_key(self):
        self.with_key("bad-key")
        self.fake_db(results=[db.HttpError(401, "HTTP 401"), db.HttpError(401, "HTTP 401")])
        with self.assertRaises(PrepError) as ctx:
            db.search_page("MoS2", cfg=self.cfg)
        self.assertIn("无效或已过期", str(ctx.exception))

    def test_429_retries_with_backoff(self):
        calls: list[str] = []
        self.with_key()
        self.fake_db(results=[db.HttpError(429, "HTTP 429"), self.ok_page()], calls=calls)
        sleeps: list[float] = []
        orig = db.time.sleep
        db.time.sleep = lambda s: sleeps.append(s)  # type: ignore[assignment]
        try:
            page = db.search_page("MoS2", cfg=self.cfg)
        finally:
            db.time.sleep = orig  # type: ignore[assignment]
        self.assertEqual(page.total, 57)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 1.0)

    def test_400_drops_sort_fields(self):
        """MP 不认 _sort_fields（400）→ 去掉它重试一次。"""
        calls: list[str] = []
        self.with_key()
        self.fake_db(results=[db.HttpError(400, "HTTP 400"), self.ok_page()], calls=calls)
        db.search_page("MoS2", cfg=self.cfg)
        self.assertEqual(len(calls), 2)
        self.assertIn("_sort_fields", calls[0])
        self.assertNotIn("_sort_fields", calls[1])

    def test_chemsys_fallback_when_formula_empty(self):
        """精确式 0 条且多元素 → 换 chemsys（字母序连字符）再查一次。"""
        calls: list[str] = []
        self.with_key()
        self.fake_db(results=[self.ok_page(docs=[], total=0), self.ok_page(docs=[MP_DOC], total=3)],
                     calls=calls)
        page = db.search_page("MoS2", cfg=self.cfg)
        self.assertEqual(len(calls), 2)
        self.assertIn("formula=MoS2", calls[0])
        self.assertNotIn("formula=", calls[1])
        self.assertIn("chemsys=Mo-S", calls[1])
        self.assertEqual(page.total, 3)

    def test_http_404_propagates(self):
        self.with_key()
        self.fake_db(results=[db.HttpError(404, "数据库返回 HTTP 404")])
        with self.assertRaises(PrepError) as ctx:
            db.search_page("MoS2", cfg=self.cfg)
        self.assertEqual(getattr(ctx.exception, "code", None), 404)
        self.assertNotIn("test-key", str(ctx.exception))  # 消息不能泄露 key

    def test_error_message_never_contains_key(self):
        """legacy 方式的 key 在 URL 查询参数里，任何错误消息都不能带出它。"""
        self.with_key("secret-key-xyz")
        self.fake_db(results=[db.HttpError(404, "带 url 的原始消息")])
        with self.assertRaises(PrepError) as ctx:
            db.search_page("MoS2", cfg=self.cfg)
        self.assertNotIn("secret-key-xyz", str(ctx.exception))


class TestDownload(Base):
    POSCAR_16 = re.compile(r"^-?\d+\.\d{16}$")

    def test_download_writes_poscar_and_source(self):
        self.with_key("dl-key")
        self.fake_db()
        cand = db.Candidate(provider="mp", id="mp-999", formula="MoS")
        dest = db.download(cand, self.cfg)
        self.assertEqual(dest.name, "mp_mp-999")
        text = (dest / "POSCAR").read_text(encoding="utf-8")
        self.assertIn("mp-999", text.splitlines()[0])  # 注释行带 id
        # 每个数值都是 16 位小数（与 MP 下载件同一写出路径）
        for i in (2, 3, 4, 8, 9):
            for tok in text.splitlines()[i].split():
                if tok in ("Direct",):
                    continue
                self.assertRegex(tok, self.POSCAR_16)
        from vasp_core.poscar import read_poscar
        st = read_poscar(dest / "POSCAR")
        self.assertEqual(st.species, ["Mo", "S"])
        self.assertEqual(st.counts, [1, 1])
        self.assertAlmostEqual(st.volume(), 90.0, places=6)
        self.assertAlmostEqual(st.frac()[1][0], 1 / 3, places=9)
        meta = json.loads((dest / "SOURCE.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["provider"], "mp")
        self.assertEqual(meta["id"], "mp-999")
        self.assertIn("CC BY 4.0", meta["license"])
        self.assertNotIn("dl-key", meta["__raw__"] if "__raw__" in meta else json.dumps(meta))
        self.assertNotIn("dl-key", (dest / "SOURCE.json").read_text(encoding="utf-8"))

    def test_download_skips_existing(self):
        self.with_key()
        self.fake_db()
        cand = db.Candidate(provider="mp", id="mp-999")
        dest = db.download(cand, self.cfg)
        before = (dest / "POSCAR").stat().st_mtime_ns
        again = db.download(cand, self.cfg)
        self.assertEqual(again, dest)
        self.assertEqual((dest / "POSCAR").stat().st_mtime_ns, before)

    def test_download_force_rewrites(self):
        self.with_key()
        self.fake_db()
        cand = db.Candidate(provider="mp", id="mp-999")
        dest = db.download(cand, self.cfg)
        poscar = dest / "POSCAR"
        poscar.write_text("junk", encoding="utf-8")
        db.download(cand, self.cfg, force=True)
        self.assertTrue(poscar.read_text(encoding="utf-8").startswith("MoS"))

    def test_download_subdir_and_rejects_other_providers(self):
        self.with_key()
        self.fake_db()
        cand = db.Candidate(provider="mp", id="mp-999")
        dest = db.download(cand, self.cfg, subdir="二维材料")
        self.assertEqual(dest.parent.name, "二维材料")
        with self.assertRaises(PrepError):
            db.download(db.Candidate(provider="aflow", id="aflow-1"), self.cfg)
        with self.assertRaises(PrepError):
            db.download(db.Candidate(provider="oqmd", id="oqmd-1"), self.cfg)

    def test_download_needs_key(self):
        self.fake_db()
        with self.assertRaises(PrepError) as ctx:
            db.download(db.Candidate(provider="mp", id="mp-999"), self.cfg)
        self.assertIn("API key", str(ctx.exception))

    def test_download_unknown_id(self):
        self.with_key()
        self.fake_db(results=[self.ok_page(docs=[], total=0)])
        with self.assertRaises(PrepError) as ctx:
            db.download(db.Candidate(provider="mp", id="mp-404"), self.cfg)
        self.assertIn("mp-404", str(ctx.exception))

    def test_download_doc_without_structure(self):
        self.with_key()
        doc = {k: v for k, v in MP_DOC.items() if k != "structure"}
        self.fake_db(results=[self.ok_page(docs=[doc], total=1)])
        with self.assertRaises(PrepError) as ctx:
            db.download(db.Candidate(provider="mp", id="mp-999"), self.cfg)
        self.assertIn("无法生成 POSCAR", str(ctx.exception))


class TestImport(Base):
    def test_import_poscar(self):
        src = self.tmp / "MoS2"
        src.mkdir()
        (src / "POSCAR").write_text(POSCAR_CU, encoding="utf-8")
        dest = db.import_file(src / "POSCAR", cfg=self.cfg)
        self.assertTrue((dest / "POSCAR").exists())
        self.assertEqual(json.loads((dest / "SOURCE.json").read_text(encoding="utf-8"))["provider"],
                         "import")

    def test_import_zip(self):
        src = self.tmp / "x.zip"
        with zipfile.ZipFile(src, "w") as zf:
            zf.writestr("inner/POSCAR", POSCAR_CU)
        dest = db.import_file(src, cfg=self.cfg)
        self.assertTrue((dest / "POSCAR").exists())

    def test_import_folder_mixed(self):
        d = self.tmp / "exported"
        d.mkdir()
        (d / "a.vasp").write_text(POSCAR_CU, encoding="utf-8")
        (d / "b.poscar").write_text(POSCAR_CU, encoding="utf-8")
        (d / "note.txt").write_text("忽略我", encoding="utf-8")
        out = db.import_folder(d, cfg=self.cfg)
        self.assertEqual(len(out), 2)

    def test_import_missing(self):
        with self.assertRaises(PrepError):
            db.import_file(self.tmp / "nope.vasp", cfg=self.cfg)


class TestCli(Base):
    def test_cli_search_json(self):
        self.with_key()
        self.fake_db()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = db.main(["search", "--formula", "MoS", "--json"], cfg=self.cfg)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["items"][0]["id"], "mp-999")
        self.assertEqual(payload["total"], 57)

    def test_cli_search_offset(self):
        self.with_key()
        calls: list[str] = []
        self.fake_db(calls=calls)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = db.main(["search", "--formula", "MoS", "--offset", "5", "--json"], cfg=self.cfg)
        self.assertEqual(rc, 0)
        self.assertIn("_skip=5", calls[0])

    def test_cli_search_without_key_exit2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = db.main(["search", "--formula", "MoS2"], cfg=self.cfg)
        self.assertEqual(rc, 2)
        self.assertIn("[错误]", err.getvalue())
        self.assertIn("API key", err.getvalue())

    def test_cli_download_json(self):
        self.with_key()
        self.fake_db()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = db.main(["download", "--id", "mp-999", "--json"], cfg=self.cfg)
        self.assertEqual(rc, 0)
        self.assertIn("mp_mp-999", json.loads(buf.getvalue())["path"])


if __name__ == "__main__":
    unittest.main()
