"""v6.0.0 相似材料检索测试（不碰真网：_mp_get 打桩 + 离线断言）。

桩的方式沿用 test_db 的 fake_db：替换 vasp_core.db._http_json。
两个真网冒烟已做过（Mo-S chemsys / elements / band_gap 组合），
单元测试全部离线。
"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _fixtures import Base, MOS2_POSCAR  # noqa: E402
from vasp_core import db as db_mod  # noqa: E402
from vasp_core import similar as sim_mod  # noqa: E402
from vasp_core.config import load as config_load  # noqa: E402
from vasp_core.config import DbConfig  # noqa: E402
from vasp_core.errors import PrepError  # noqa: E402
from vasp_core.tools import TOOLS, dispatch  # noqa: E402


def _mp_doc(mid, formula, chemsys, nsites, gap, stable=True, sg="P3m1"):
    return {
        "material_id": mid, "formula_pretty": formula, "chemsys": chemsys,
        "nsites": nsites, "is_stable": stable, "band_gap": gap,
        "symmetry": {"symbol": sg},
    }


class FakeMP:
    """把 /materials/summary/ 假响应按请求参数过滤（模拟 MP 语义）。"""

    def __init__(self, docs):
        self.docs = docs
        self.calls: list[dict] = []

    def __call__(self, url, timeout=30, headers=None):
        from urllib.parse import parse_qs, urlparse
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        self.calls.append(q)
        out = list(self.docs)
        if "chemsys" in q:
            out = [d for d in out if d["chemsys"] == q["chemsys"]]
        if "elements" in q:
            elems = set(q["elements"].split(","))
            out = [d for d in out
                   if elems & set(d["chemsys"].split("-"))]
        if "nelements" in q:
            ne = int(q["nelements"])
            out = [d for d in out if len(d["chemsys"].split("-")) == ne]
        if "band_gap_min" in q:
            lo = float(q["band_gap_min"])
            out = [d for d in out
                   if isinstance(d.get("band_gap"), (int, float))
                   and d["band_gap"] >= lo]
        if "band_gap_max" in q:
            hi = float(q["band_gap_max"])
            out = [d for d in out
                   if isinstance(d.get("band_gap"), (int, float))
                   and d["band_gap"] <= hi]
        if "is_stable" in q:
            want = q["is_stable"].lower() == "true"
            out = [d for d in out if bool(d.get("is_stable")) == want]
        if "nsites_max" in q:
            nm = int(q["nsites_max"])
            out = [d for d in out if d["nsites"] <= nm]
        limit = int(q.get("_limit", 10))
        skip = int(q.get("_skip", 0))
        page = out[skip:skip + limit]
        return {"data": page,
                "meta": {"total_doc": len(out)}}


def _summary_doc_for_download(mid, formula, lattice, sites):
    return {"material_id": mid, "formula_pretty": formula,
            "nsites": len(sites),
            "structure": {"lattice": {"matrix": lattice},
                          "sites": sites},
            "is_stable": True}


class SimilarBase(Base):
    """源 POSCAR + 打桩的 _http_json + 本地 materials 目录。"""

    def setUp(self) -> None:
        super().setUp()
        self.cfg = config_load()
        self.cfg.db = DbConfig(mp_api_key="fake-key",
                               mp_api="https://api.materialsproject.org")
        self.src = self.tmp / "case"
        self.src.mkdir()
        (self.src / "POSCAR").write_text(MOS2_POSCAR, encoding="utf-8")
        self._orig_http = db_mod._http_json
        self.addCleanup(setattr, db_mod, "_http_json", self._orig_http)

    def install_fake(self, docs):
        fake = FakeMP(docs)
        db_mod._http_json = fake
        return fake


DOCS = [
    _mp_doc("mp-mos2", "MoS2", "Mo-S", 3, 1.38),
    _mp_doc("mp-mos", "MoS", "Mo-S", 2, 0.0, stable=False),
    _mp_doc("mp-k2mos4", "K2MoS4", "K-Mo-S", 28, 1.41),
    _mp_doc("mp-clmos", "MoS2Cl3", "Cl-Mo-S", 24, 1.44),
]


class TestBuildParams(unittest.TestCase):

    def test_subset_mode_uses_elements(self):
        p = sim_mod.build_params(["Mo", "S"], mode="subset")
        self.assertEqual(p["elements"], "Mo,S")
        self.assertNotIn("nelements", p)

    def test_same_mode_uses_chemsys(self):
        p = sim_mod.build_params(["Mo", "S"], mode="same")
        self.assertEqual(p["chemsys"], "Mo-S")
        self.assertNotIn("elements", p)

    def test_digit_mode_pins_nelements(self):
        p = sim_mod.build_params(["Mo", "S"], mode="3")
        self.assertEqual(p["elements"], "Mo,S")
        self.assertEqual(p["nelements"], 3)

    def test_filters_translate(self):
        p = sim_mod.build_params(["Mo"], mode="subset", gap_min=0.5,
                                 gap_max=2.0, stable=True, nsites_max=40)
        self.assertEqual(p["band_gap_min"], 0.5)
        self.assertEqual(p["band_gap_max"], 2.0)
        self.assertTrue(p["is_stable"])
        self.assertEqual(p["nsites_max"], 40)

    def test_no_stable_omits_flag(self):
        p = sim_mod.build_params(["Mo"], mode="subset", stable=False)
        self.assertNotIn("is_stable", p)


class TestFindSimilar(SimilarBase):

    def test_subset_returns_cross_chemsys(self):
        fake = self.install_fake(DOCS)
        res = sim_mod.find_similar(self.src / "POSCAR", mode="subset",
                                   cfg=self.cfg)
        self.assertEqual(res["source_elements"], ["Mo", "S"])
        ids = [c["id"] for c in res["candidates"]]
        self.assertIn("mp-k2mos4", ids)  # K-Mo-S 跨体系
        self.assertIn("mp-clmos", ids)
        self.assertTrue(all(c["provider"] == "mp" for c in res["candidates"]))
        # 打桩参数带上 elements=Mo,S 且带 is_stable（Python bool → "True"）
        self.assertEqual(fake.calls[0]["elements"], "Mo,S")
        self.assertEqual(fake.calls[0]["is_stable"].lower(), "true")

    def test_same_mode_only_exact_chemsys(self):
        self.install_fake(DOCS)
        res = sim_mod.find_similar(self.src / "POSCAR", mode="same",
                                   stable=False, cfg=self.cfg)
        ids = [c["id"] for c in res["candidates"]]
        self.assertEqual(set(ids), {"mp-mos2", "mp-mos"})

    def test_gap_filter_applied(self):
        self.install_fake(DOCS)
        res = sim_mod.find_similar(self.src / "POSCAR", mode="subset",
                                   gap_min=0.5, gap_max=2.0, stable=False,
                                   cfg=self.cfg)
        gaps = [c["extra"]["band_gap"] for c in res["candidates"]]
        self.assertTrue(gaps and all(0.5 <= g <= 2.0 for g in gaps), gaps)

    def test_limit_respected(self):
        self.install_fake(DOCS)
        res = sim_mod.find_similar(self.src / "POSCAR", mode="subset",
                                   stable=False, limit=2, cfg=self.cfg)
        self.assertLessEqual(res["returned"], 2)

    def test_no_key_means_no_request(self):
        self.cfg.db = DbConfig(mp_api_key="")
        db_mod._http_json = FakeMP(DOCS)  # 有响应也不该被碰到
        with self.assertRaises(PrepError):
            sim_mod.find_similar(self.src / "POSCAR", cfg=self.cfg)

    def test_bad_mode_raises(self):
        self.install_fake(DOCS)
        with self.assertRaises((PrepError, ValueError)):
            # mode="5" + max_elements 冲突没关系；真正非法的是空元素——
            # 用一个没有元素的假 POSCAR 触发
            bad = self.tmp / "bad"
            bad.mkdir()
            (bad / "POSCAR").write_text(
                MOS2_POSCAR.replace("Mo", "Xx").replace("S", "Yy"),
                encoding="utf-8")
            sim_mod.find_similar(bad / "POSCAR", mode="weird", cfg=self.cfg)


class TestDownloadSimilar(SimilarBase):

    def _install_download_stub(self):
        """download 里第二次 _mp_get（material_ids 单查）返回结构。"""
        real = db_mod._http_json

        lattice = [[3.19, 0.0, 0.0], [1.595, 2.763, 0.0], [0.0, 0.0, 24.8]]
        sites = [
            {"abc": [1 / 3, 1 / 3, 0.45], "species": [{"element": "Mo"}]},
            {"abc": [2 / 3, 2 / 3, 0.51], "species": [{"element": "S"}]},
            {"abc": [1 / 3, 1 / 3, 0.14], "species": [{"element": "S"}]},
        ]

        def fake(url, timeout=30, headers=None):
            from urllib.parse import parse_qs, urlparse
            q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
            if "material_ids" in q:
                mid = q["material_ids"]
                formula = {"mp-mos2": "MoS2", "mp-k2mos4": "K2MoS4"}.get(
                    mid, "X")
                return {"data": [_summary_doc_for_download(mid, formula,
                                                           lattice, sites)]}
            return real(url, timeout, headers)

        db_mod._http_json = fake

    def test_batch_download_and_skip(self):
        self._install_download_stub()
        cands = [{"provider": "mp", "id": "mp-mos2", "formula": "MoS2",
                  "nsites": 3, "url": "", "extra": {}},
                 {"provider": "mp", "id": "mp-k2mos4", "formula": "K2MoS4",
                  "nsites": 28, "url": "", "extra": {}}]
        res = sim_mod.download_similar(cands, subdir="sim_test", cfg=self.cfg)
        self.assertEqual(res["downloaded"], 2)
        self.assertEqual(res["failed"], [])
        for r in res["results"]:
            self.assertTrue((Path(r["dir"]) / "POSCAR").exists())
            self.assertTrue((Path(r["dir"]) / "SOURCE.json").exists())
        # 同批重跑（force=False）→ 目录已存在直接跳过不炸
        res2 = sim_mod.download_similar(cands, subdir="sim_test", cfg=self.cfg)
        self.assertEqual(res2["failed"], [])

    def test_single_failure_does_not_kill_batch(self):
        self._install_download_stub()
        cands = [{"provider": "mp", "id": "mp-mos2", "formula": "MoS2",
                  "nsites": 3, "url": "", "extra": {}},
                 {"provider": "mp", "id": "", "formula": "broken",
                  "nsites": 0, "url": "", "extra": {}}]
        res = sim_mod.download_similar(cands, subdir="sim_fail", cfg=self.cfg)
        self.assertEqual(res["downloaded"], 1)
        self.assertEqual(len(res["failed"]), 1)
        self.assertIn("缺 provider/id", res["failed"][0]["error"])

    def test_end_to_end_find_then_download(self):
        fake = self.install_fake(DOCS)
        found = sim_mod.find_similar(self.src / "POSCAR", mode="subset",
                                     gap_min=0.5, stable=True, cfg=self.cfg)
        self._install_download_stub()
        dl = sim_mod.download_similar(found["candidates"],
                                      subdir="sim_e2e", cfg=self.cfg)
        self.assertEqual(dl["downloaded"], len(found["candidates"]))
        # 下载目录都在 materials/sim_e2e/ 下
        root = self.cfg.paths.materials_dir if hasattr(
            self.cfg.paths, "materials_dir") else None
        for r in dl["results"]:
            self.assertIn("sim_e2e", str(Path(r["dir"])))


# ---------------------------------------------------------------------------
# tools.py 接线（23 工具）

class TestTools(SimilarBase):

    def test_23_tools_registered(self):
        self.assertEqual(len(TOOLS), 23)
        self.assertIn("find_similar_materials", TOOLS)
        self.assertIn("download_similar_materials", TOOLS)
        self.assertFalse(TOOLS["find_similar_materials"]["mutating"])
        self.assertTrue(TOOLS["download_similar_materials"]["mutating"])

    def test_dispatch_find_similar(self):
        self.install_fake(DOCS)
        # source 直接给 POSCAR 文件路径（给目录会被 read_poscar 拒绝打开）
        r = dispatch("find_similar_materials", {
            "source": str(self.src / "POSCAR"), "mode": "subset", "limit": 5})
        self.assertTrue(r["ok"], r)
        self.assertGreater(r["result"]["returned"], 0)

    def test_dispatch_download_requires_confirm(self):
        # confirm 在 schema 里必填 → 缺参先被 schema 拦下
        r = dispatch("download_similar_materials", {
            "candidates": [{"provider": "mp", "id": "mp-x", "formula": "X",
                            "nsites": 2, "url": "", "extra": {}}]})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "missing-argument")
        # 显式 confirm=False → 闸在 handler
        r2 = dispatch("download_similar_materials", {
            "candidates": [{"provider": "mp", "id": "mp-x", "formula": "X",
                            "nsites": 2, "url": "", "extra": {}}],
            "confirm": False})
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "write-not-confirmed")


if __name__ == "__main__":
    unittest.main()
