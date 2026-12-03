"""v5.0.0 算法套件：算法注册表、INCAR 改写、批量产出与 tools/webui 接线。

五层都验：algorithms.py 核心 → incar.py comment_keys/新键 → tools.py
list_algorithms/run_algorithms → webui /api/alg/*。POTCAR 拼写、结构 ops
复用 v4.9.0 与核心测试，不重复。
"""
import json
import shutil
import sys
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _fixtures import Base, MOS2_POSCAR  # noqa: E402
from vasp_core import algorithms as alg_mod  # noqa: E402
from vasp_core import service as service_mod  # noqa: E402
from vasp_core.config import load as config_load  # noqa: E402
from vasp_core.config import AlgorithmsConfig, PotcarConfig  # noqa: E402
from vasp_core.errors import InputError, PrepError  # noqa: E402
from vasp_core.tools import TOOLS, dispatch  # noqa: E402

HEAD = "  TITEL  = PAW_PBE {title} 06Sep2000\n   ENMAX  =  {enmax:.3f} eV\n"


class AlgoFixture(Base):
    """迷你赝势库 + 源算例目录（POSCAR + sub.sh 模板）。"""

    def setUp(self) -> None:
        super().setUp()
        self.lib = self.tmp / "pp"
        for title, enmax in (("Mo", 244.0), ("S", 213.0)):
            (self.lib / title).mkdir(parents=True)
            (self.lib / title / "POTCAR").write_text(
                HEAD.format(title=title, enmax=enmax), encoding="utf-8")
        self.src = self.tmp / "src"
        self.src.mkdir()
        (self.src / "POSCAR").write_text(MOS2_POSCAR, encoding="utf-8")
        (self.src / "sub.sh").write_text(
            "#!/bin/bash\nyhrun -n 32 vasp_std\n", encoding="utf-8")
        self.pkg = self.tmp / "pkg"
        self.pkg.mkdir()
        (self.pkg / "vdw_kernel.bindat").write_bytes(b"K" * 64)
        self.cfg = config_load()
        self.cfg.potcar = PotcarConfig(pp_dir=str(self.lib))
        self.cfg.algorithms = AlgorithmsConfig(package_dir=str(self.pkg))

    def run_set(self, algos, **kw):
        base = dict(out_root=self.tmp / "runs", prefix="BN", cfg=self.cfg)
        base.update(kw)
        return alg_mod.run_algorithm_set(self.src, algos=algos, **base)


# ---------------------------------------------------------------------------
# 1. 注册表

class TestRegistry(unittest.TestCase):

    def test_registry_has_ivdw_family(self):
        keys = set(alg_mod.ALGORITHMS)
        for v in ("1", "2", "3", "11", "12", "20", "263"):
            self.assertIn(f"ivdw-{v}", keys)

    def test_registry_has_named_vdw(self):
        keys = set(alg_mod.ALGORITHMS)
        for k in ("optpbe", "optb86b", "optb88", "vdw-df", "vdw-df2",
                  "rev-vdw-df2", "scan-rvv10", "pbe"):
            self.assertIn(k, keys)

    def test_named_algos_comment_ivdw_and_carry_kernel(self):
        for key, a in alg_mod.ALGORITHMS.items():
            if key == "ivdw-11":
                self.assertEqual(a.comment, ())
                self.assertIsNone(a.kernel)
            if key == "optpbe":
                self.assertIn("IVDW", a.comment)
                self.assertEqual(a.kernel, "vdw_kernel.bindat")

    def test_resolve_alias_case_insensitive(self):
        self.assertEqual(alg_mod.resolve_algo("optPBE").key, "optpbe")
        self.assertEqual(alg_mod.resolve_algo("IVDW-11").key, "ivdw-11")

    def test_resolve_unknown_lists_options(self):
        with self.assertRaises(InputError) as cm:
            alg_mod.resolve_algo("hse06")
        self.assertIn("ivdw-", str(cm.exception))

    def test_available_algorithms_shape(self):
        rows = alg_mod.available_algorithms()
        self.assertTrue(len(rows) >= 20)
        row = next(r for r in rows if r["key"] == "ivdw-11")
        self.assertIn("D3", row["label"])


# ---------------------------------------------------------------------------
# 2. apply_algorithm（INCAR 改写）

class TestApplyAlgorithm(unittest.TestCase):

    def test_ivdw_algo_sets_key(self):
        text, changes = alg_mod.apply_algorithm("ENCUT = 400\n",
                                                alg_mod.resolve_algo("ivdw-11"))
        self.assertIn("IVDW = 11", text)
        self.assertTrue(any(c["key"] == "IVDW" for c in changes))

    def test_commented_ivdw_kept_when_present(self):
        text, changes = alg_mod.apply_algorithm(
            "IVDW = 11\nENCUT = 400\n", alg_mod.resolve_algo("optpbe"))
        self.assertTrue(any(ln.startswith("#") and "IVDW" in ln
                            for ln in text.splitlines()), text)
        self.assertIn("GGA = OR", text)
        self.assertIn("LUSE_VDW = .TRUE.", text)
        self.assertTrue(any(c["key"] == "IVDW" for c in changes))

    def test_missing_ivdw_gets_explanatory_comment(self):
        text, _ = alg_mod.apply_algorithm("ENCUT = 400\n",
                                          alg_mod.resolve_algo("optpbe"))
        self.assertTrue(any(ln.startswith("#") and "IVDW" in ln
                            for ln in text.splitlines()), text)

    def test_scan_rvv10_uses_metagga(self):
        text, _ = alg_mod.apply_algorithm("", alg_mod.resolve_algo("scan-rvv10"))
        self.assertIn("METAGGA = SCAN", text)
        self.assertIn("BPARAM = 15.7", text)

    def test_iterations_note_appended(self):
        text, _ = alg_mod.apply_algorithm("", alg_mod.resolve_algo("ivdw-2"),
                                          iterations=3)
        self.assertIn("迭代", text)
        self.assertIn("CONTCAR", text)
        plain, _ = alg_mod.apply_algorithm("", alg_mod.resolve_algo("ivdw-2"))
        self.assertNotIn("迭代", plain)


# ---------------------------------------------------------------------------
# 3. incar.py 新键与 comment_keys

class TestIncarExtensions(unittest.TestCase):

    def test_comment_keys_turns_params_into_comments(self):
        lines = alg_mod.parse_incar("IVDW = 11\nENCUT = 400\n")
        out, changes = alg_mod.comment_keys(lines, ["IVDW"])
        text = alg_mod.render_incar(out)
        self.assertTrue(any(ln.startswith("#") and "IVDW" in ln
                            for ln in text.splitlines()), text)
        self.assertIn("ENCUT = 400", text)
        self.assertEqual(changes[0].key, "IVDW")

    def test_comment_keys_idempotent_and_missing_ok(self):
        lines = alg_mod.parse_incar("ENCUT = 400\n")
        out, changes = alg_mod.comment_keys(lines, ["IVDW"])
        self.assertEqual(changes, [])
        out2, changes2 = alg_mod.comment_keys(out, ["IVDW"])
        self.assertEqual(changes2, [])  # 已注释的不重复记

    def test_new_vdw_keys_pass_validation(self):
        from vasp_core.incar import validate_overrides
        issues = validate_overrides({"LUSE_VDW": True, "AGGAC": 0.0,
                                     "GGA": "MK", "METAGGA": "SCAN",
                                     "ZAB_VDW": -1.8867}, natoms=6)
        self.assertFalse([i for i in issues if i.level == "ERROR"],
                         [i.message for i in issues])


# ---------------------------------------------------------------------------
# 4. run_algorithm_set 批量产出

class TestRunSet(AlgoFixture):

    def test_three_algos_produce_bn_style_dirs(self):
        results = self.run_set(["ivdw-11", "optpbe", "scan-rvv10"],
                               iterations_map={"scan-rvv10": 2})
        self.assertEqual([r["ok"] for r in results], [True, True, True])
        names = sorted(p.name for p in (self.tmp / "runs").iterdir())
        self.assertEqual(names, ["BN-001-ivdw-11", "BN-002-optpbe",
                                 "BN-003-scan-rvv10", "ITERATIONS.md"])
        # v6.0.0：整批迭代总表落在输出根
        itable = (self.tmp / "runs" / "ITERATIONS.md").read_text(encoding="utf-8")
        self.assertIn("BN-003-scan-rvv10", itable)
        self.assertIn("要（共 2 轮", itable)
        self.assertIn("不用（1 轮", itable)
        r1 = results[1]
        d1 = Path(r1["dir"])
        self.assertTrue((d1 / "vdw_kernel.bindat").exists())
        self.assertTrue((d1 / "sub.sh").exists())
        incar = (d1 / "INCAR").read_text(encoding="utf-8")
        self.assertTrue(any(ln.startswith("#") and "IVDW" in ln
                            for ln in incar.splitlines()))
        r2 = results[2]
        self.assertTrue((Path(r2["dir"]) / "ITERATION.md").exists())
        self.assertEqual(r2["iterations"], 2)

    def test_potcar_written_per_case(self):
        results = self.run_set(["ivdw-11"])
        d = Path(results[0]["dir"])
        potcar = (d / "POTCAR").read_text(encoding="utf-8")
        self.assertEqual(potcar.count("TITEL"), 2)  # Mo + S
        self.assertTrue((d / "POTCAR.spec").exists())

    def test_ops_and_kpoints_applied(self):
        results = self.run_set(["ivdw-11"],
                               ops=[{"op": "supercell", "scaling": [2, 2, 1]}],
                               kpoints="4 4 1")
        poscar = (Path(results[0]["dir"]) / "POSCAR").read_text(encoding="utf-8")
        self.assertIn("  8  16\n", poscar)  # 2x2x1 超胞：Mo 2→8，S 4→16
        kpts = (Path(results[0]["dir"]) / "KPOINTS").read_text(encoding="utf-8")
        self.assertIn("  4  4  1\n", kpts)

    def test_rerun_same_prefix_refused(self):
        self.run_set(["ivdw-11"])
        with self.assertRaises(PrepError):
            self.run_set(["ivdw-11"])

    def test_dry_run_writes_nothing(self):
        results = self.run_set(["ivdw-11"], out_root=self.tmp / "dry",
                               dry_run=True)
        self.assertTrue(results[0]["dry_run"])
        self.assertFalse((self.tmp / "dry").exists())

    def test_missing_potcar_marks_case_not_fatal(self):
        # 换一个缺 S 的库：所有算例的 POTCAR 都拼不出来 → 全部标 ERROR，
        # 但 POSCAR/INCAR/KPOINTS 目录结构照常产出（用户能看到差在哪）。
        other = self.tmp / "pp_no_s"
        for src in self.lib.iterdir():
            if src.name != "S":
                (other / src.name).mkdir(parents=True)
                (other / src.name / "POTCAR").write_text(
                    (src / "POTCAR").read_text(encoding="utf-8"),
                    encoding="utf-8")
        cfg2 = config_load()
        cfg2.potcar = PotcarConfig(pp_dir=str(other))
        cfg2.algorithms = AlgorithmsConfig(package_dir=str(self.pkg))
        results = alg_mod.run_algorithm_set(
            self.src, out_root=self.tmp / "runs2", algos=["ivdw-11", "pbe"],
            prefix="X", cfg=cfg2)
        for r in results:
            self.assertFalse(r["ok"], r)
            self.assertTrue(any("S" in i["message"] or "POTCAR" in i["message"]
                                for i in r["issues"]), r["issues"])
            d = Path(r["dir"])
            self.assertTrue((d / "POSCAR").exists())
            self.assertTrue((d / "INCAR").exists())
            self.assertFalse((d / "POTCAR").exists())

    def test_sub_sh_missing_warns(self):
        (self.src / "sub.sh").unlink()
        results = self.run_set(["ivdw-11"])
        self.assertTrue(results[0]["ok"])  # 只是 WARN，不算失败
        self.assertTrue(any("sub.sh" in i["message"]
                            for i in results[0]["issues"]))

    def test_source_ops_change_poscar(self):
        results = self.run_set(["ivdw-11"],
                               ops=[{"op": "vacuum", "thickness": 18.0}])
        poscar = (Path(results[0]["dir"]) / "POSCAR").read_text(encoding="utf-8")
        self.assertNotEqual(poscar.strip(), MOS2_POSCAR.strip())


# ---------------------------------------------------------------------------
# 5. tools.py 与 service.py 接线

class TestToolsAndService(AlgoFixture):

    def test_21_tools_registered(self):
        # v6.0.0 加了 find/download_similar_materials 两个 → 23
        self.assertEqual(len(TOOLS), 23)
        self.assertIn("list_algorithms", TOOLS)
        self.assertIn("run_algorithms", TOOLS)
        self.assertFalse(TOOLS["list_algorithms"]["mutating"])
        self.assertTrue(TOOLS["run_algorithms"]["mutating"])

    def test_dispatch_list_algorithms(self):
        r = dispatch("list_algorithms", {})
        self.assertTrue(r["ok"])
        self.assertTrue(len(r["result"]["algorithms"]) >= 20)

    def test_dispatch_run_algorithms_requires_confirm(self):
        # confirm 在 schema 里必填 → 缺参先被 schema 拦下
        r = dispatch("run_algorithms", {"source": str(self.src),
                                        "out_root": str(self.tmp / "runs"),
                                        "algos": ["ivdw-11"]})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "missing-argument")
        # 显式 confirm=False → 闸在 handler
        r2 = dispatch("run_algorithms", {"source": str(self.src),
                                         "out_root": str(self.tmp / "runs"),
                                         "algos": ["ivdw-11"],
                                         "confirm": False})
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "write-not-confirmed")

    def test_dispatch_run_algorithms_end_to_end(self):
        r = dispatch("run_algorithms", {"source": str(self.src),
                                        "out_root": str(self.tmp / "runs"),
                                        "algos": ["optpbe"],
                                        "prefix": "M",
                                        "lib": str(self.lib),
                                        "package_dir": str(self.pkg),
                                        "confirm": True})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["n_cases"], 1)
        self.assertEqual(r["result"]["n_ok"], 1)

    def test_service_wrappers(self):
        lst = service_mod.algorithms_list()
        self.assertTrue(len(lst["algorithms"]) >= 20)
        r = service_mod.run_algorithms_service(
            str(self.src), str(self.tmp / "runs"), ["ivdw-2", "vdw-df"],
            prefix="T", cfg=self.cfg)
        self.assertEqual(r["n_ok"], 2)
        self.assertIn("2/2", r["summary"])


# ---------------------------------------------------------------------------
# 6. webui /api/alg/*

class TestWebAlg(unittest.TestCase):
    """算法套件页（v5.0.0）：/api/alg/list、/api/alg/run。

    独立起服务器（同 TestPP 模式），往 tmp 里放迷你库/计算包/源，
    并临时改 webui.CFG 的 potcar/algorithms 两个配置字段。
    """

    @classmethod
    def setUpClass(cls) -> None:
        from tests import test_webui as tw
        tw.webui.CFG.llm.enabled = False
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), tw.webui.Handler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self) -> None:
        from tests import test_webui as tw
        tmp_root = ROOT / "tests" / "_tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp_root / f"algweb_{uuid.uuid4().hex[:10]}"
        self.tmp.mkdir(parents=True, exist_ok=False)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        cfg = tw.webui.CFG
        self._orig_potcar = cfg.potcar
        self._orig_alg = cfg.algorithms
        self.addCleanup(setattr, cfg, "potcar", self._orig_potcar)
        self.addCleanup(setattr, cfg, "algorithms", self._orig_alg)
        self.lib = self.tmp / "pp"
        for title, enmax in (("Mo", 244.0), ("S", 213.0)):
            (self.lib / title).mkdir(parents=True)
            (self.lib / title / "POTCAR").write_text(
                HEAD.format(title=title, enmax=enmax), encoding="utf-8")
        cfg.potcar = PotcarConfig(pp_dir=str(self.lib))
        self.src = self.tmp / "case"
        self.src.mkdir()
        (self.src / "POSCAR").write_text(MOS2_POSCAR, encoding="utf-8")
        (self.src / "sub.sh").write_text("#!/bin/bash\n", encoding="utf-8")
        self.pkg = self.tmp / "pkg"
        self.pkg.mkdir()
        (self.pkg / "vdw_kernel.bindat").write_bytes(b"K")
        cfg.algorithms = AlgorithmsConfig(package_dir=str(self.pkg))

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def _get(self, path: str):
        with urllib.request.urlopen(self._url(path), timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def _post(self, path: str, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self._url(path), data=body,
                                     headers={"Content-Type": "application/json"},
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_alg_list(self):
        status, d = self._get("/api/alg/list")
        self.assertEqual(status, 200)
        self.assertTrue(d["ok"])
        self.assertTrue(len(d["algorithms"]) >= 20)

    def test_alg_run_requires_confirm(self):
        code, d = self._post("/api/alg/run", {
            "source": str(self.src), "out_root": str(self.tmp / "runs"),
            "algos": ["ivdw-11"]})
        self.assertEqual(code, 400)
        self.assertIn("confirm", d["error"])

    def test_alg_run_requires_algos(self):
        code, d = self._post("/api/alg/run", {
            "source": str(self.src), "out_root": str(self.tmp / "runs"),
            "algos": [], "confirm": True})
        self.assertEqual(code, 400)
        self.assertIn("算法", d["error"])

    def test_alg_run_end_to_end(self):
        out = self.tmp / "runs"
        code, d = self._post("/api/alg/run", {
            "source": str(self.src), "out_root": str(out),
            "algos": ["ivdw-11", "optpbe"], "prefix": "BN",
            "confirm": True})
        self.assertEqual(code, 200)
        self.assertTrue(d["ok"])
        self.assertEqual(d["n_cases"], 2)
        self.assertEqual(d["n_ok"], 2)
        names = sorted(p.name for p in out.iterdir())
        self.assertEqual(names, ["BN-001-ivdw-11", "BN-002-optpbe",
                                 "ITERATIONS.md"])
        self.assertTrue((out / "BN-002-optpbe" / "vdw_kernel.bindat").exists())

    def test_alg_run_rerun_refused(self):
        self._post("/api/alg/run", {
            "source": str(self.src), "out_root": str(self.tmp / "runs"),
            "algos": ["pbe"], "prefix": "X", "confirm": True})
        code, d = self._post("/api/alg/run", {
            "source": str(self.src), "out_root": str(self.tmp / "runs"),
            "algos": ["pbe"], "prefix": "X", "confirm": True})
        self.assertEqual(code, 400)
        self.assertIn("已存在", d["error"])


if __name__ == "__main__":
    unittest.main()
