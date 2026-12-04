"""webui.py 的冒烟测试：起一个真服务、用 HTTP 请求打它，而不是直接调函数。

【为什么用真 HTTP，而不是只测函数】
    网页问题的典型形态是"函数没错，但少了个请求头/返回码不对/JSON 没序列化"。
    真发一次请求，才能覆盖路由、编码、错误包装这些壳子。

【为什么端口用 0】
    让操作系统分配空闲端口，测试并发跑也不会撞 8765。

运行：python -m unittest tests.test_webui
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from vasp_core import service
from vasp_core import webui
from vasp_core import workspace as workspace_mod
from vasp_core import memory as memory_mod
from vasp_core.memory import VectorStore

ROOT = Path(__file__).resolve().parent.parent

# 真实双层 MoS2 样本（层间平移端点测试用）；理由同 test_service.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fixtures import MOS2_POSCAR, FakeEmbedClient  # noqa: E402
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


class TestWeb(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # 关掉模型：测试不依赖本机 Ollama，也不该因为 Ollama 在线而变慢
        webui.CFG.llm.enabled = False
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self) -> None:
        tmp_root = ROOT / "tests" / "_tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp_root / f"web_{uuid.uuid4().hex[:10]}"
        self.tmp.mkdir(parents=True, exist_ok=False)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.addCleanup(service.cleanup_all)
        self.src = self.tmp / "src"
        self.src.mkdir()
        (self.src / "POSCAR").write_text(POSCAR_CU, encoding="utf-8")
        self.out = self.tmp / "out"

    # ---- HTTP 小工具 ----
    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def _get(self, path: str):
        with urllib.request.urlopen(self._url(path), timeout=30) as r:
            return r.status, r.read().decode("utf-8")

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

    # ---- 用例 ----
    def test_index_html(self):
        status, html = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("VASP 前处理", html)
        self.assertIn("/api/preview", html)

    def test_status(self):
        status, body = self._get("/api/status")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertIn("config", data)
        self.assertFalse(data["model"]["available"])  # 测试里关掉了模型

    def test_preview_and_write(self):
        status, data = self._post("/api/preview", {
            "source": str(self.src), "name": "webui_test",
            "text": "扩成 2x2x1，第 3 个原子换成 Co",
        })
        self.assertEqual(status, 200, data)
        job = data["job"]
        self.assertTrue(job["summary"]["ok"])
        self.assertEqual(job["summary"]["structure"]["natoms"], [1, 4])
        self.assertIn("POSCAR", job["diffs"])

        status, data = self._post("/api/write", {"job_id": job["id"], "confirm": True})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["job"]["written"])
        from vasp_core.config import ROOT
        out_dir = Path(job["output"])
        self.assertEqual(out_dir.parent, ROOT / "runs")
        self.addCleanup(lambda: shutil.rmtree(out_dir, ignore_errors=True))
        self.assertTrue((out_dir / "POSCAR").exists())
        self.assertTrue((out_dir / "change_report.md").exists())

    def test_preview_missing_dirs(self):
        status, data = self._post("/api/preview", {"source": "", "name": "", "text": "扩胞"})
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])
        self.assertIn("源目录", data["error"])

    def test_write_needs_confirm(self):
        status, data = self._post("/api/preview", {
            "source": str(self.src), "name": "webui_test", "text": "扩成 2x2x1"})
        job = data["job"]
        status, data = self._post("/api/write", {"job_id": job["id"]})
        self.assertEqual(status, 400)
        self.assertIn("confirm", data["error"])

    def test_write_records_task_in_memory(self):
        # v4.8.0：落盘 runs\ 的那一刻，任务原话 + 产出目录进记忆库（kind=task），
        # 历史算例页才有"我提交的任务"可看；记忆层失败绝不能让写入失败。
        store = self._fake_memory()
        status, data = self._post("/api/preview", {
            "source": str(self.src), "name": "task_mem", "text": "扩成 2x2x1 记忆验证"})
        self.assertEqual(status, 200, data)
        job = data["job"]
        status, data = self._post("/api/write", {"job_id": job["id"], "confirm": True})
        self.assertEqual(status, 200, data)
        hits, reason = store.search("扩成 2x2x1 记忆验证", kinds=["task"])
        self.assertIsNone(reason)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["meta"]["dir"], job["output"])
        self.assertEqual(hits[0]["meta"]["label"], "recipe_write")
        self.assertEqual(hits[0]["meta"]["source"], str(self.src))
        # 库挂掉（client=None 降级）也不影响写入成功
        webui._MEMORY_STORE = VectorStore(self.tmp / "dead.sqlite3", None)
        status, data = self._post("/api/preview", {
            "source": str(self.src), "name": "task_mem2", "text": "ENCUT 520"})
        status, data = self._post("/api/write", {"job_id": data["job"]["id"], "confirm": True})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["job"]["written"])

    def test_browse_endpoint(self):
        # 测试机可能没有可交互桌面，真弹窗会卡住；把函数换成假的，只验证路由与 JSON 形状。
        orig = webui.browse.pick_directory
        webui.browse.pick_directory = lambda initial=None, title="", timeout=600: r"C:\fake\picked"
        try:
            status, body = self._get("/api/browse?kind=source&initial=")
        finally:
            webui.browse.pick_directory = orig
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["path"], r"C:\fake\picked")
        self.assertFalse(data["cancelled"])

    def test_custom_name_and_invalid_name(self):
        # 自定义名称：结果文件夹就叫这个名字
        status, data = self._post("/api/preview", {
            "source": str(self.src), "name": "我的算例_d3", "text": "扩成 2x2x1"})
        self.assertEqual(status, 200, data)
        out = Path(data["job"]["output"])
        self.assertEqual(out.parent, ROOT / "runs")
        self.assertTrue(out.name.startswith("我的算例_d3"))

        # 名称里带路径分隔符：必须拒绝，不能让它写到 runs 外面
        status, data = self._post("/api/preview", {
            "source": str(self.src), "name": "../escape", "text": "扩成 2x2x1"})
        self.assertEqual(status, 400)
        self.assertIn("不能有这些字符", data["error"])

    def test_index_has_tabs_and_batch_page(self):
        # 页签与批量页是"人能用"的最低要求：少了任何一个，用户就找不到批量入口
        status, html = self._get("/")
        self.assertEqual(status, 200)
        for needle in ("pageTabs", "page-batch", "btnBatchPreview", "btnBatchWrite",
                       "/api/batch/preview", "/api/open"):
            self.assertIn(needle, html)

    def test_open_folder_endpoint(self):
        # 打开目录会真的弹资源管理器，测试里换成记录参数
        orig = webui._open_folder
        seen = {}
        webui._open_folder = lambda p: (seen.setdefault("path", Path(p)), True, "ok")[1:]
        try:
            status, body = self._get("/api/open?path=" + urllib.parse.quote(str(self.tmp)))
        finally:
            webui._open_folder = orig
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(Path(data["path"]), self.tmp)
        self.assertTrue(data["opened"])
        self.assertEqual(seen["path"], self.tmp)

    def test_open_folder_restricted_returns_path(self):
        # 受限进程启动不了 explorer：接口仍要成功，只要把路径与原因带回来
        orig = webui._open_folder
        webui._open_folder = lambda p: (False, "PermissionError: [WinError 5] 拒绝访问")
        try:
            status, body = self._get("/api/open?kind=runs")
        finally:
            webui._open_folder = orig
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertFalse(data["opened"])
        self.assertIn("WinError 5", data["message"])
        self.assertTrue(Path(data["path"]).name == "runs")

    def _make_batch_root(self) -> Path:
        root = self.tmp / "models"
        root.mkdir()
        for name in ("a", "b"):
            d = root / name
            d.mkdir()
            (d / "POSCAR").write_text(POSCAR_CU, encoding="utf-8")
        return root

    def test_batch_scan(self):
        root = self._make_batch_root()
        status, body = self._get("/api/batch/scan?root=" + urllib.parse.quote(str(root)))
        self.assertEqual(status, 200)
        scan = json.loads(body)["scan"]
        self.assertEqual(scan["n_found"], 2)
        self.assertEqual(scan["n_ok"], 2)
        self.assertEqual(sorted(m["name"] for m in scan["materials"]), ["a", "b"])

    def test_batch_preview_and_write(self):
        root = self._make_batch_root()
        status, data = self._post("/api/batch/preview", {
            "root": str(root), "text": "扩成 2x2x1", "name": "web_batch", "ivdw": "11,12",
        })
        self.assertEqual(status, 200, data)
        b = data["batch"]
        self.assertEqual(b["n_total"], 4)      # 2 个材料 × 2 个 IVDW
        self.assertEqual(b["n_ok"], 4)
        self.assertTrue(b["batch_dir"].endswith("web_batch"))
        self.addCleanup(lambda: shutil.rmtree(Path(b["batch_dir"]), ignore_errors=True))

        # 没 confirm 不许写
        status, data2 = self._post("/api/batch/write", {"id": b["id"]})
        self.assertEqual(status, 400)
        self.assertIn("confirm", data2["error"])

        status, data = self._post("/api/batch/write", {"id": b["id"], "confirm": True})
        self.assertEqual(status, 200, data)
        bw = data["batch"]
        self.assertEqual(bw["written"], 4)
        self.assertEqual(bw["failed"], 0)
        batch_dir = Path(bw["batch_dir"])
        # 材料优先 + 参数子目录：batches/<批次>/<材料>/ivdw_<值>/
        self.assertTrue((batch_dir / "a" / "ivdw_11" / "POSCAR").exists())
        self.assertTrue((batch_dir / "b" / "ivdw_12" / "INCAR").exists())
        self.assertTrue((batch_dir / "batch_summary.csv").exists())

    def test_batch_preview_needs_root_and_text(self):
        status, data = self._post("/api/batch/preview", {"root": "", "text": "扩成 2x2x1"})
        self.assertEqual(status, 400)
        self.assertIn("批量根目录", data["error"])
        status, data = self._post("/api/batch/preview", {"root": str(self.tmp), "text": ""})
        self.assertEqual(status, 400)

    def test_db_providers(self):
        status, body = self._get("/api/db/providers")
        self.assertEqual(status, 200)
        providers = json.loads(body)["providers"]
        ids = [p["id"] for p in providers]
        self.assertEqual(ids, ["mp"])  # v5 起 MP 是唯一数据源
        self.assertIn("API key", providers[0]["label"])

    def test_db_status(self):
        # 隔离环境变量，避免本机真的设了 MP_API_KEY 干扰断言
        saved = os.environ.pop("MP_API_KEY", None)
        self.addCleanup(lambda: os.environ.__setitem__("MP_API_KEY", saved) if saved else None)
        saved_key = webui.CFG.db.mp_api_key
        self.addCleanup(setattr, webui.CFG.db, "mp_api_key", saved_key)
        webui.CFG.db.mp_api_key = ""
        status, body = self._get("/api/db/status")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertFalse(data["configured"])
        self.assertEqual(data["source"], "")
        self.assertEqual(data["env_name"], "MP_API_KEY")
        # 不论配置与否，接口都绝不能把 key 本身带出来
        self.assertNotIn("key", data)
        self.assertNotIn(str(saved_key or "x-key-value"), body)

    def test_db_key_endpoint(self):
        from vasp_core import config as config_mod
        saved_file = config_mod.LOCAL_CONFIG_FILE
        config_mod.LOCAL_CONFIG_FILE = self.tmp / "vasp-prep.local.toml"
        saved_key = webui.CFG.db.mp_api_key
        self.addCleanup(lambda: setattr(config_mod, "LOCAL_CONFIG_FILE", saved_file))
        self.addCleanup(lambda: setattr(webui.CFG.db, "mp_api_key", saved_key))
        status, data = self._post("/api/db/key", {"key": "web-test-key-42"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["configured"])
        self.assertEqual(data["source"], "local")
        # 立即生效：内存里的 CFG 已带上 key
        self.assertEqual(webui.CFG.db.mp_api_key, "web-test-key-42")
        # 写到了 local 文件，而不是仓库里的 vasp-prep.toml
        text = config_mod.LOCAL_CONFIG_FILE.read_text(encoding="utf-8")
        self.assertIn('mp_api_key = "web-test-key-42"', text)
        # 空 key 拒绝
        status, data = self._post("/api/db/key", {"key": ""})
        self.assertEqual(status, 400)
        self.assertIn("不能为空", data["error"])
        # 带空白/换行的 key 拒绝（save 的校验）
        status, data = self._post("/api/db/key", {"key": "bad key\n"})
        self.assertEqual(status, 400)

    def test_db_search_and_download(self):
        # 不联网：把 search_page/download 换成假函数，只验证路由、JSON 形状与参数透传
        from vasp_core.db import Candidate, SearchPage
        orig_page, orig_download = webui.db_mod.search_page, webui.db_mod.download

        def fake_search_page(formula, limit=20, offset=0, cfg=None):
            self.assertEqual(formula, "Cu")
            return SearchPage(items=[Candidate(provider="mp", id="mp-1", formula=formula, nsites=2)],
                              total=57, offset=offset, limit=limit)

        webui.db_mod.search_page = fake_search_page
        webui.db_mod.download = lambda cand, cfg, **kw: self.tmp / "materials" / "mp_mp-1"
        try:
            status, body = self._get("/api/db/search?provider=mp&formula=Cu&offset=0")
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertEqual(data["items"][0]["id"], "mp-1")
            self.assertEqual(data["items"][0]["nsites"], 2)
            self.assertEqual(data["total"], 57)
            self.assertIn("key_configured", data)

            status, data = self._post("/api/db/download", {"provider": "mp", "id": "mp-1"})
            self.assertEqual(status, 200, data)
            self.assertTrue(data["path"].endswith("mp_mp-1"))

            # 只支持 mp：其它 provider 一律 400（_get 遇 4xx 直接抛 HTTPError）
            import urllib.error
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._get("/api/db/search?provider=oqmd&formula=Cu")
            self.assertEqual(ctx.exception.code, 400)
            self.assertIn("只支持", ctx.exception.read().decode("utf-8"))
        finally:
            webui.db_mod.search_page, webui.db_mod.download = orig_page, orig_download

    def test_db_import_endpoint(self):
        # 真导入一个 POSCAR（不联网、不需要 pymatgen）
        status, data = self._post("/api/db/import", {"path": str(self.src / "POSCAR")})
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["paths"]), 1)
        self.assertTrue((Path(data["paths"][0]) / "POSCAR").exists())

    def test_ls_endpoint(self):
        (self.tmp / "sub").mkdir()
        (self.tmp / "a.txt").write_text("x", encoding="utf-8")
        status, body = self._get("/api/ls?path=" + urllib.parse.quote(str(self.tmp)))
        self.assertEqual(status, 200)
        data = json.loads(body)
        names = [i["name"] for i in data["items"]]
        self.assertIn("sub", names)
        self.assertIn("a.txt", names)
        self.assertEqual(data["parent"], str(self.tmp.parent))

    def test_ls_missing_dir(self):
        # 不存在的目录：返回 400 + 中文原因（do_GET 里把 PrepError 当输入错误）
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/ls?path=" + urllib.parse.quote(str(self.tmp / "nope")))
        self.assertEqual(ctx.exception.code, 400)

    def test_unknown_route(self):
        status, data = self._post("/api/nope", {})
        self.assertEqual(status, 404)
        self.assertFalse(data["ok"])

    # ---- 层间平移端点（v4.2.0）----

    def _mos2_src(self, name: str = "mos2") -> Path:
        src = self.tmp / name
        src.mkdir()
        (src / "POSCAR").write_text(MOS2_POSCAR, encoding="utf-8")
        return src

    def test_layers_endpoint(self):
        status, body = self._get(
            "/api/layers?source=" + urllib.parse.quote(str(self._mos2_src())))
        self.assertEqual(status, 200, body)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertEqual(data["n_layers"], 2)
        self.assertEqual(data["layers"][0]["formula"], "MoS2")
        self.assertEqual(data["natoms"], 6)
        self.assertEqual(data["layers"][0]["atom_indices"], [2, 5, 6])

    def test_layers_endpoint_empty_source(self):
        # _get 对 4xx 直接抛 HTTPError（与 test_ls_missing_dir 同款处理）
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/layers?source=")
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("源目录", ctx.exception.read().decode("utf-8"))

    def test_layer_preview_and_write(self):
        status, data = self._post("/api/layer/preview", {
            "source": str(self._mos2_src("mos2b")), "name": "layer_test",
            "layers": "top", "shift": [0.5, 0.0], "mode": "direct",
            "axis": "c", "method": "auto"})
        self.assertEqual(status, 200, data)
        job = data["job"]
        self.assertTrue(job["summary"]["ok"])
        self.assertEqual(job["summary"]["ops"][0]["op"], "shift_layer")
        # 写入复用 /api/write：面板上的"写入"与单文件页是同一条链路
        status, data = self._post("/api/write", {"job_id": job["id"], "confirm": True})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["job"]["written"])
        out = Path(job["output"])
        self.addCleanup(lambda: shutil.rmtree(out, ignore_errors=True))
        self.assertTrue((out / "POSCAR").exists())

    def test_layer_preview_missing_params(self):
        status, data = self._post("/api/layer/preview",
                                  {"source": str(self._mos2_src("mos2c"))})
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])
        self.assertIn("层", data["error"])

    # ---- 层间旋转端点（v4.3.0）----

    def test_rotate_preview_and_write(self):
        status, data = self._post("/api/rotate/preview", {
            "source": str(self._mos2_src("mos2r")), "name": "rotate_test",
            "layers": "top", "angle": 60.0, "about": "stack",
            "pivot": "center", "unit": "deg", "axis": "c", "method": "auto"})
        self.assertEqual(status, 200, data)
        job = data["job"]
        self.assertTrue(job["summary"]["ok"])
        self.assertEqual(job["summary"]["ops"][0]["op"], "rotate_layer")
        # 写入复用 /api/write
        status, data = self._post("/api/write", {"job_id": job["id"], "confirm": True})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["job"]["written"])
        out = Path(job["output"])
        self.addCleanup(lambda: shutil.rmtree(out, ignore_errors=True))
        self.assertTrue((out / "POSCAR").exists())

    def test_rotate_preview_missing_params(self):
        status, data = self._post("/api/rotate/preview",
                                  {"source": str(self._mos2_src("mos2u"))})
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])
        self.assertIn("角度", data["error"])

    def test_rotate_preview_bad_angle(self):
        status, data = self._post("/api/rotate/preview", {
            "source": str(self._mos2_src("mos2v")), "layers": "top", "angle": "abc"})
        self.assertEqual(status, 400)
        self.assertFalse(data["ok"])
        self.assertIn("数字", data["error"])

    # ---- 单实例保护（v4.3.1）----
    # 背景：http.server 默认 allow_reuse_address=True，两个 webui 进程能同时
    # 监听同一个端口，连接随机落到新旧两份代码上——网页表现为"有时能预览、
    # 有时报没有这个接口"。这里锁住"不允许第二个实例绑同一端口"。

    def test_second_instance_cannot_bind_same_port(self):
        first = webui._Server(("127.0.0.1", 0), webui.Handler)
        self.addCleanup(first.server_close)
        port = first.server_address[1]
        with self.assertRaises(OSError) as ctx:
            webui._Server(("127.0.0.1", port), webui.Handler)
        self.assertIn(getattr(ctx.exception, "winerror", 0) or 98, (98, 10048))

    def test_existing_webui_is_detected(self):
        # 用本类起着的真服务探一次：应能拿到 /api/status 且带版本号
        info = webui._existing_webui("127.0.0.1", self.port)
        self.assertIsNotNone(info)
        self.assertTrue(info.get("ok"))
        self.assertTrue(info.get("version"))

    # ---- 智能体 / 模型选择（v4.4.0）----
    # 端点形状测试：路由、错误文案、以及"模型永远拿不到写盘权限"。
    # 会话的真实行为（事件增量/停止/写入约束）在 test_agent_service.py 里测。

    def _poll_agent(self, states, timeout: float = 6.0) -> dict:
        deadline = time.time() + timeout
        last: dict = {}
        while time.time() < deadline:
            status, data = self._get("/api/agent/status?after=0")
            last = json.loads(data)
            if last.get("state") in states:
                return last
            time.sleep(0.05)
        raise AssertionError(f"等待状态 {states} 超时，实际 {last.get('state')} "
                             f"error={last.get('error')}")

    def test_llm_models_endpoint(self):
        # 端点在线与否都能答：只断言 JSON 形状，不断言 available
        status, data = self._get("/api/llm/models")
        self.assertEqual(status, 200)
        body = json.loads(data)
        self.assertTrue(body["ok"])
        self.assertIn("available", body)
        self.assertIn("models", body)
        self.assertIn("base_url", body)

    def test_agent_status_no_session(self):
        # GET 的 4xx 会直接抛 HTTPError（本文件惯例）：读 body 断言文案
        with mock.patch.object(webui.agent_service, "_SESSION", None):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self._get("/api/agent/status?after=0")
        body = json.loads(cm.exception.read().decode("utf-8"))
        self.assertEqual(cm.exception.code, 400)
        self.assertFalse(body["ok"])
        self.assertIn("还没有智能体会话", body["error"])

    def test_agent_status_bad_after(self):
        with mock.patch.object(webui.agent_service, "_SESSION", None):
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self._get("/api/agent/status?after=xyz")
        body = json.loads(cm.exception.read().decode("utf-8"))
        self.assertIn("after 必须是整数", body["error"])

    def test_agent_start_missing_source_and_task(self):
        with mock.patch.object(webui.agent_service, "_SESSION", None):
            status, data = self._post("/api/agent/start", {"task": "x"})
            self.assertEqual(status, 400)
            self.assertIn("源目录", data["error"])
            status, data = self._post("/api/agent/start", {"source": str(self.src)})
            self.assertEqual(status, 400)
            self.assertIn("请写一句任务", data["error"])

    def test_agent_full_session_via_http(self):
        # 端到端：start → 后台假循环改 INCAR → 轮询到 pending_write → 写入落盘
        mos2 = self._mos2_src("mos2agent")
        ws_box: dict = {}
        # v4.8.0：写入钩子用同一个假记忆库（Fake embedding，不联网不落仓库）
        fake_store = VectorStore(self.tmp / "agent_mem.sqlite3", FakeEmbedClient())

        def fake_run_agent(**kwargs):
            ws_box["ctx"] = kwargs["ctx"]

            def gen():
                ws = kwargs["ctx"]["workspace"]
                (ws.dir / "INCAR").write_text("ENCUT = 520\n", encoding="utf-8")
                yield {"event": "tool_call", "turn": 1, "id": "c1",
                       "name": "edit_incar", "args": {"set": {"ENCUT": 520}}}
                yield {"event": "tool_result", "turn": 1, "id": "c1",
                       "name": "edit_incar", "ok": True, "result": {},
                       "error": None}
                yield {"event": "final", "text": "ENCUT 调到 520"}
            return gen()

        patches = [
            mock.patch.object(webui.agent_service, "_SESSION", None),
            mock.patch.object(webui.agent_service, "ROOT", self.tmp),
            mock.patch.object(webui.agent_service, "llm_probe",
                              lambda cfg: types.SimpleNamespace(
                                  available=True, reason="ok", models=["fake"])),
            mock.patch.object(webui.agent_service, "run_agent", fake_run_agent),
            # 暂存工作区指进测试目录，不在真仓库根下留 .tmp_agent 残留
            # （webui 本身不 import workspace；agent_service 的 workspace_create
            #   就是 vasp_core.workspace.create，读的是该模块的全局 AGENTS_TMP）
            mock.patch.object(workspace_mod, "AGENTS_TMP",
                              self.tmp / "agents_tmp"),
            # agent_service._session_memory / start 里的 open_store 都指到假库
            mock.patch.object(webui.agent_service, "open_store",
                              lambda cfg: fake_store),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        status, data = self._post("/api/agent/start", {
            "source": str(mos2), "task": "ENCUT 调到 520"})
        self.assertEqual(status, 200)
        session = data["session"]
        # start 返回时假循环可能已经跑完：running/pending_write 都合法
        self.assertIn(session["state"], ("running", "pending_write"))
        sid = session["session_id"]

        snap = self._poll_agent({"pending_write"})
        self.assertEqual(snap["session_id"], sid)
        self.assertEqual(snap["final_text"], "ENCUT 调到 520")
        self.assertIn("INCAR", snap["changed_files"])
        # 写盘闸在循环层：网页会话的模型永远 yes_write=False
        # （这里用假循环验证不了 call_model，闸的行为在 test_agent_session 测）

        status, data = self._post("/api/agent/write", {
            "session_id": sid, "name": "agent_http_out", "confirm": True})
        self.assertEqual(status, 200)
        out_dir = Path(data["out_dir"])
        self.addCleanup(lambda: shutil.rmtree(out_dir, ignore_errors=True))
        names = {p.name for p in out_dir.iterdir()}
        self.assertEqual(names, {"POSCAR", "INCAR", "agent_report.md"})
        self.assertIn("ENCUT = 520",
                      (out_dir / "INCAR").read_text(encoding="utf-8"))

        snap = json.loads(self._get("/api/agent/status?after=0")[1])
        # v4.5.0：写入不再终结会话——状态回 done，written_dirs 记录每个结果
        self.assertEqual(snap["state"], "done")
        self.assertEqual(snap["written_dirs"][0]["out_dir"], str(out_dir))
        self.assertEqual(sorted(Path(f).name for f in snap["written_dirs"][0]["files"]),
                         ["INCAR", "POSCAR", "agent_report.md"])
        # v4.8.0：智能体写入同样记任务原话（kind=task，dir=产出目录）
        hits, reason = fake_store.search("ENCUT 调到 520", kinds=["task"])
        self.assertIsNone(reason)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["meta"]["dir"], str(out_dir))
        self.assertEqual(hits[0]["meta"]["label"], "agent_write")
        # 写入后仍可续接：resume 是多结果工作流的关键入口
        status, data = self._post("/api/agent/resume", {
            "session_id": sid, "instruction": "把顶层旋转 60° 再产出一个结果"})
        self.assertEqual(status, 200)
        snap = json.loads(self._get("/api/agent/status?after=0")[1])
        # 假循环瞬时跑完：resume 返回时可能已经结束
        self.assertIn(snap["state"], ("running", "pending_write"))

    def test_agent_resume_requires_instruction(self):
        with mock.patch.object(webui.agent_service, "_SESSION", None):
            status, data = self._post("/api/agent/resume",
                                      {"session_id": "none", "instruction": ""})
        self.assertEqual(status, 400)
        self.assertIn("续接指令", data["error"])

    def test_agent_write_requires_confirm(self):
        with mock.patch.object(webui.agent_service, "_SESSION", None):
            status, data = self._post("/api/agent/write",
                                      {"session_id": "none", "name": "x"})
        self.assertEqual(status, 400)
        self.assertIn("confirm", data["error"])

    def test_llm_model_switch(self):
        # 换模型：写 local.toml + 改内存 CFG；两个动作都要隔离
        # （绝不能把测试的模型名写进用户真实的 vasp-prep.local.toml）
        saved: list[str] = []
        patches = [
            mock.patch.object(webui.config_mod, "save_local_llm_model",
                              lambda m: saved.append(m)),
            mock.patch.object(webui.CFG.llm, "model",
                              webui.CFG.llm.model),  # 退出时还原内存值
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        status, data = self._post("/api/llm/model", {"model": "test-model:1b"})
        self.assertEqual(status, 200)
        body = data
        self.assertTrue(body["ok"])
        self.assertEqual(body["model"], "test-model:1b")
        self.assertEqual(body["source"], "local")
        self.assertEqual(saved, ["test-model:1b"])
        # 形状：探活结果三件套都在（在线与否取决于环境，不断言值）
        for key in ("model_available", "probe_reason", "models"):
            self.assertIn(key, body)

    def test_llm_model_empty_rejected(self):
        patches = [
            mock.patch.object(webui.config_mod, "save_local_llm_model",
                              lambda m: (_ for _ in ()).throw(
                                  ValueError("模型名不能为空"))),
            mock.patch.object(webui.CFG.llm, "model", webui.CFG.llm.model),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        status, data = self._post("/api/llm/model", {"model": "   "})
        self.assertEqual(status, 400)
        self.assertIn("模型名", data["error"])

    # ---- 历史算例 /api/memory/* ----
    def _fake_memory(self) -> VectorStore:
        """把 webui 的记忆库单例指向临时库（Fake embedding，不联网）。"""
        store = VectorStore(self.tmp / "mem.sqlite3", FakeEmbedClient())
        old = webui._MEMORY_STORE
        webui._MEMORY_STORE = store
        self.addCleanup(setattr, webui, "_MEMORY_STORE", old)
        return store

    def test_memory_stats(self):
        store = self._fake_memory()
        store.remember("MoS2 算例", kind="case")
        status, body = self._get("/api/memory/stats")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertTrue(d["ok"])
        self.assertEqual(d["stats"]["total"], 1)
        self.assertEqual(d["stats"]["by_kind"], {"case": 1})
        self.assertIn("backend", d)

    def test_memory_list_browse_search_and_kind(self):
        store = self._fake_memory()
        store.remember("MoS2 旋转算例", kind="case", meta={"dir": r"X:\runs\a"})
        store.remember("ENCUT 520 工具结果", kind="tool_result")
        # 浏览（无 query）：按时间倒序，score 为空
        status, body = self._get("/api/memory/list")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertTrue(d["ok"])
        self.assertEqual(len(d["items"]), 2)
        self.assertIsNone(d["items"][0]["score"])
        self.assertEqual(d["items"][0]["kind"], "tool_result")   # 最新在前
        # 语义搜索：query 原样返回，hits 带分数
        status, body = self._get("/api/memory/list?query="
                                 + urllib.parse.quote("MoS2"))
        d = json.loads(body)
        self.assertEqual(d["query"], "MoS2")
        self.assertTrue(d["items"])
        self.assertIsNotNone(d["items"][0]["score"])
        # kind 过滤
        status, body = self._get("/api/memory/list?kind=case")
        d = json.loads(body)
        self.assertEqual([i["kind"] for i in d["items"]], ["case"])

    def test_memory_index_validation_and_stub(self):
        self._fake_memory()
        # roots 形状不对 → 400（在调 index_runs 之前就拦下）
        status, d = self._post("/api/memory/index", {"roots": "runs"})
        self.assertEqual(status, 400)
        self.assertIn("roots", d["error"])
        # 成功路径：打桩 index_runs，绝不碰用户真实记忆库
        stub = {"scanned": 3, "stored": 2, "skipped_total": 0,
                "stats": {"total": 2, "by_kind": {"case": 2}},
                "enabled": True, "items": []}
        with mock.patch.object(memory_mod, "index_runs", return_value=stub):
            status, d = self._post("/api/memory/index", {})
        self.assertEqual(status, 200)
        self.assertTrue(d["ok"])
        self.assertEqual(d["scanned"], 3)
        self.assertEqual(d["stored"], 2)

    def test_memory_list_limit_must_be_int(self):
        self._fake_memory()
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/memory/list?limit=abc")
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("整数", ctx.exception.read().decode("utf-8"))


class TestSettings(TestWeb):
    """v4.7.0 设置页路由：端点列表/测试/应用/profile 保存/记忆层配置与测试。

    隔离模式与 test_db_key_endpoint 相同：把 LOCAL_CONFIG_FILE 指进测试
    tmp 目录，CFG.llm / CFG.memory / llm_profiles 的每个改动都 addCleanup
    还原——测试绝不写仓库的 vasp-prep.local.toml，也绝不污染真实记忆库
    （_MEMORY_STORE 保存/还原）。
    """

    def setUp(self) -> None:
        super().setUp()
        from vasp_core import config as config_mod
        self._saved_local = config_mod.LOCAL_CONFIG_FILE
        config_mod.LOCAL_CONFIG_FILE = self.tmp / "vasp-prep.local.toml"
        self.addCleanup(lambda: setattr(config_mod, "LOCAL_CONFIG_FILE", self._saved_local))
        # CFG.llm 还原
        saved_llm = (webui.CFG.llm.base_url, webui.CFG.llm.model, webui.CFG.llm.api_key)
        self.addCleanup(lambda: setattr(webui.CFG.llm, "base_url", saved_llm[0]))
        self.addCleanup(lambda: setattr(webui.CFG.llm, "model", saved_llm[1]))
        self.addCleanup(lambda: setattr(webui.CFG.llm, "api_key", saved_llm[2]))
        # CFG.memory 还原
        mem = webui.CFG.memory
        saved_mem = (mem.backend, mem.model, mem.base_url, mem.api_key, mem.confirm_remote)

        def _restore_mem():
            mem.backend, mem.model, mem.base_url = saved_mem[0], saved_mem[1], saved_mem[2]
            mem.api_key, mem.confirm_remote = saved_mem[3], saved_mem[4]
        self.addCleanup(_restore_mem)
        # llm_profiles 与记忆库单例还原
        self.addCleanup(lambda: setattr(webui.CFG, "llm_profiles", dict(webui.CFG.llm_profiles)))
        self.addCleanup(lambda: setattr(webui, "_MEMORY_STORE", None))

    def test_llm_endpoints_lists_builtin_and_current(self):
        status, body = self._get("/api/llm/endpoints")
        d = json.loads(body)
        self.assertEqual(status, 200)
        names = [e["name"] for e in d["endpoints"]]
        for builtin in ("ollama-local", "deepseek", "siliconflow", "openai"):
            self.assertIn(builtin, names)
        self.assertTrue(all(e["builtin"] for e in d["endpoints"]))
        self.assertEqual(d["current"]["model"], webui.CFG.llm.model)
        # 列表里没有 api_key 字段，只有布尔
        self.assertTrue(all("api_key" not in e for e in d["endpoints"]))

    def test_llm_test_endpoint_offline(self):
        # 127.0.0.1:1 端口 1：连接拒绝立刻返回，不 patch、不发外网
        status, d = self._post("/api/llm/test", {
            "base_url": "http://127.0.0.1:1/v1", "model": "x"})
        self.assertEqual(status, 200)
        self.assertTrue(d["ok"])
        self.assertFalse(d["available"])

    def test_llm_test_requires_url_and_model(self):
        status, d = self._post("/api/llm/test", {"base_url": "ftp://x", "model": "m"})
        self.assertEqual(status, 400)
        self.assertIn("http", d["error"])
        status, d = self._post("/api/llm/test", {"base_url": "http://127.0.0.1:1/v1"})
        self.assertEqual(status, 400)
        self.assertIn("模型名", d["error"])

    def test_llm_test_remote_requires_key(self):
        # v4.8.1：云端端点不填 key 直接 400 说清楚——不再拿 "ollama" 当 key
        # 打出去吃一个莫名其妙的 401（用户实际踩过：DeepSeek 401）
        status, d = self._post("/api/llm/test", {
            "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat"})
        self.assertEqual(status, 400)
        self.assertIn("API key", d["error"])

    def test_llm_test_remote_key_reaches_probe(self):
        # 填了 key：probe 收到的配置里必须带这个 key（而不是占位的 ollama）
        fake_probe = mock.MagicMock()
        fake_probe.to_dict.return_value = {"available": True, "base_url": "x",
                                           "elapsed_ms": 1, "reason": None,
                                           "models": []}
        with mock.patch.object(webui.llm_mod, "probe",
                               return_value=fake_probe) as mocked:
            status, d = self._post("/api/llm/test", {
                "base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-chat", "api_key": "sk-test-1"})
        self.assertEqual(status, 200)
        self.assertTrue(d["available"])
        pcfg = mocked.call_args[0][0]
        self.assertEqual(pcfg.llm.api_key, "sk-test-1")

    def test_llm_endpoint_applies_and_persists(self):
        # probe 会打真实云端 URL——打桩，断言"应用"动作本身
        fake_probe = mock.MagicMock()
        fake_probe.to_dict.return_value = {"available": True, "base_url": "x",
                                           "elapsed_ms": 1, "reason": None,
                                           "models": []}
        # v4.8.1：云端预设必须带 key（预设本身不带，key 框填了随应用落盘）
        with mock.patch.object(webui.llm_mod, "probe", return_value=fake_probe):
            status, d = self._post("/api/llm/endpoint", {
                "name": "deepseek", "api_key": "sk-test-9"})
        self.assertEqual(status, 200)
        self.assertEqual(d["applied"], "deepseek")
        self.assertEqual(d["base_url"], "https://api.deepseek.com/v1")
        self.assertEqual(d["model"], "deepseek-chat")
        # 内存 CFG 立即生效
        self.assertEqual(webui.CFG.llm.base_url, "https://api.deepseek.com/v1")
        self.assertEqual(webui.CFG.llm.model, "deepseek-chat")
        self.assertEqual(webui.CFG.llm.api_key, "sk-test-9")
        # 持久化到 local（tmp 目录），不碰仓库配置
        text = webui.config_mod.LOCAL_CONFIG_FILE.read_text(encoding="utf-8")
        self.assertIn("[llm]", text)
        self.assertIn("deepseek-chat", text)
        self.assertIn("sk-test-9", text)   # key 也要落盘，否则下次启动又 401

    def test_llm_endpoint_remote_requires_key(self):
        # 不填 key 应用云端预设 → 400 直说（v4.7.0 会"成功"但 key 还是占位
        # 的 ollama，之后每次智能体调用都 401——用户踩过的坑）
        status, d = self._post("/api/llm/endpoint", {"name": "deepseek"})
        self.assertEqual(status, 400)
        self.assertIn("API key", d["error"])
        # 本地预设不受影响：不填 key 照常应用（Ollama 不需要 key）
        fake_probe = mock.MagicMock()
        fake_probe.to_dict.return_value = {"available": True, "base_url": "x",
                                           "elapsed_ms": 1, "reason": None,
                                           "models": []}
        with mock.patch.object(webui.llm_mod, "probe", return_value=fake_probe):
            status, d = self._post("/api/llm/endpoint", {"name": "ollama-local"})
        self.assertEqual(status, 200)
        self.assertEqual(d["applied"], "ollama-local")

    def test_llm_endpoint_unknown_name(self):
        status, d = self._post("/api/llm/endpoint", {"name": "no-such"})
        self.assertEqual(status, 400)
        self.assertIn("没有这个端点配置", d["error"])

    def test_llm_profile_save_merged_and_key_never_echoed(self):
        status, d = self._post("/api/llm/profile/save", {
            "name": "my-lab", "base_url": "http://10.0.0.5:8000/v1",
            "model": "qwen3:32b", "api_key": "sk-secret-1"})
        self.assertEqual(status, 200)
        eps = {e["name"]: e for e in d["endpoints"]}
        self.assertTrue(eps["my-lab"]["api_key_set"])
        self.assertFalse(eps["my-lab"]["builtin"])
        # key 绝不出现在响应里
        self.assertNotIn("sk-secret-1", json.dumps(d))
        # 落盘 + GET 列表也能看到
        text = webui.config_mod.LOCAL_CONFIG_FILE.read_text(encoding="utf-8")
        self.assertIn("[llm.profiles.my-lab]", text)
        self.assertIn("sk-secret-1", text)   # local 文件里必须有（这才是存 key 的地方）
        status, body = self._get("/api/llm/endpoints")
        d2 = json.loads(body)
        self.assertIn("my-lab", [e["name"] for e in d2["endpoints"]])
        self.assertNotIn("sk-secret-1", body)
        # 同名覆盖
        status, d3 = self._post("/api/llm/profile/save", {
            "name": "my-lab", "base_url": "http://10.0.0.5:8000/v1",
            "model": "qwen3:14b", "api_key": ""})
        self.assertEqual(status, 200)
        text = webui.config_mod.LOCAL_CONFIG_FILE.read_text(encoding="utf-8")
        self.assertNotIn("sk-secret-1", text)   # 整块替换，旧 key 清掉
        self.assertIn("qwen3:14b", text)
        self.assertEqual(text.count("[llm.profiles.my-lab]"), 1)  # 块不重复

    def test_memory_config_get_and_apply_off(self):
        status, body = self._get("/api/memory/config")
        d = json.loads(body)
        self.assertEqual(status, 200)
        self.assertIn("backend", d["memory"])
        self.assertNotIn("api_key\"", d["memory"])   # 只有 api_key_set 布尔
        status, d = self._post("/api/memory/config", {"backend": "off"})
        self.assertEqual(status, 200)
        self.assertEqual(d["memory"]["backend"], "off")
        self.assertFalse(d["stats"]["enabled"])
        text = webui.config_mod.LOCAL_CONFIG_FILE.read_text(encoding="utf-8")
        self.assertIn("backend = \"off\"", text)
        self.assertEqual(webui.CFG.memory.backend, "off")

    def test_memory_config_applies_auto_model(self):
        """v6.0.1：网页不传 model → 落盘空串（按后端自动），回显 model_auto。"""
        status, d = self._post("/api/memory/config", {"backend": "ollama"})
        self.assertEqual(status, 200)
        self.assertTrue(d["memory"]["model_auto"])
        self.assertEqual(d["memory"]["model"], "bge-m3")
        text = webui.config_mod.LOCAL_CONFIG_FILE.read_text(encoding="utf-8")
        self.assertIn('model = ""', text)

    def test_memory_config_invalid_backend(self):
        status, d = self._post("/api/memory/config", {"backend": "pinecone"})
        self.assertEqual(status, 400)
        self.assertIn("backend", d["error"])

    def test_memory_test_endpoint_offline(self):
        status, d = self._post("/api/memory/test", {
            "backend": "ollama", "base_url": "http://127.0.0.1:1/v1",
            "model": "bge-m3"})
        self.assertEqual(status, 400)
        self.assertIn("无法连接", d["error"])

    def test_memory_test_remote_needs_confirm(self):
        status, d = self._post("/api/memory/test", {
            "backend": "siliconflow", "model": "bge-m3", "confirm_remote": False})
        self.assertEqual(status, 400)
        self.assertIn("confirm_remote", d["error"])

    def test_memory_test_reports_local_fallback(self):
        """云端 402 但本地可用时，测试连接要报"实际可用"而不是只报云端错。"""
        calls = []

        class FakeClient:
            def __init__(self, base_url, model, api_key=None, timeout=30):
                self.base_url = base_url
                self.model = model

            def probe(self):
                calls.append(self.base_url)
                if "siliconflow" in self.base_url:
                    raise memory_mod.MemoryUnavailable(
                        "embedding 服务返回 HTTP 402：余额不足")
                return {"base_url": self.base_url, "model": self.model,
                        "dims": 1024, "latency_ms": 5}

        with mock.patch.object(webui.memory_mod, "EmbeddingClient", FakeClient):
            status, d = self._post("/api/memory/test", {
                "backend": "siliconflow", "confirm_remote": True,
                "api_key": "sk-x"})
        self.assertEqual(status, 200)
        self.assertTrue(d["fallback"])
        self.assertIn("余额不足", d["cloud_error"])
        self.assertEqual(d["model"], "bge-m3")
        self.assertTrue(any("11434" in c for c in calls))
        # v6.1.2：余额不足要给出"充 ¥1 + 本地兜底"的可执行提示
        self.assertIn("¥1", d["hint"])
        self.assertIn("余额", d["hint"])


_PP_HEAD = "  TITEL  = PAW_PBE {title} 06Sep2000\n   ENMAX  =  {enmax:.3f} eV\n"


class TestPP(unittest.TestCase):
    """赝势匹配页（v4.9.0）：/api/pp/status、/api/pp/match、/api/pp/write。

    独立起服务器（不复用 TestWeb 的），因为要往 tmp 里放迷你赝势库。
    """

    @classmethod
    def setUpClass(cls) -> None:
        webui.CFG.llm.enabled = False
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self) -> None:
        tmp_root = ROOT / "tests" / "_tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp_root / f"ppweb_{uuid.uuid4().hex[:10]}"
        self.tmp.mkdir(parents=True, exist_ok=False)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.lib = self.tmp / "pp"
        for elem, title, enmax in (("Mo", "Mo", 244.0), ("Mo_sv", "Mo_sv", 300.0),
                                   ("S", "S", 213.0)):
            (self.lib / elem).mkdir(parents=True)
            (self.lib / elem / "POTCAR").write_text(
                _PP_HEAD.format(title=title, enmax=enmax), encoding="utf-8")
        self.src = self.tmp / "case"
        self.src.mkdir()
        (self.src / "POSCAR").write_text(MOS2_POSCAR, encoding="utf-8")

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

    def test_status_reports_configured_lib(self):
        status, d = self._get("/api/pp/status")
        self.assertEqual(status, 200)
        self.assertTrue(d["ok"])
        self.assertIn("lib_root", d)        # 没配真库也不炸，exists 字段如实
        self.assertIn("exists", d)

    def test_match_full_lib_ok(self):
        q = "?source=" + urllib.parse.quote(str(self.src)) \
            + "&lib=" + urllib.parse.quote(str(self.lib))
        status, d = self._get("/api/pp/match" + q)
        self.assertEqual(status, 200)
        self.assertTrue(d["ok"])
        self.assertEqual(d["chosen"], ["Mo", "S"])      # 默认优先级选纯 Mo
        self.assertEqual(len(d["rows"]), 2)
        self.assertEqual(d["rows"][0]["n_candidates"], 2)   # Mo 有 _sv 变体
        self.assertIsNotNone(d["total_enmax"])

    def test_match_missing_element_soft_error(self):
        broken = self.tmp / "pp_no_s" / "Mo"
        (self.tmp / "pp_no_s").mkdir()
        shutil.copytree(self.lib / "Mo", broken)
        q = "?source=" + urllib.parse.quote(str(self.src)) \
            + "&lib=" + urllib.parse.quote(str(self.tmp / "pp_no_s"))
        status, d = self._get("/api/pp/match" + q)
        self.assertEqual(status, 200)                       # 匹配不抛，软失败
        self.assertFalse(d["ok"])                           # 网页据此锁写入按钮
        self.assertTrue(any(i["level"] == "ERROR" for i in d["issues"]))

    def test_write_requires_confirm_then_writes(self):
        out = self.tmp / "out"
        status, d = self._post("/api/pp/write", {
            "source": str(self.src), "out_dir": str(out),
            "lib": str(self.lib)})
        self.assertEqual(status, 400)
        self.assertIn("confirm", d["error"])
        status, d = self._post("/api/pp/write", {
            "source": str(self.src), "out_dir": str(out),
            "lib": str(self.lib), "confirm": True})
        self.assertEqual(status, 200, d)
        self.assertTrue((out / "POTCAR").exists())
        self.assertTrue((out / "POTCAR.spec").exists())

    def test_write_refuses_overwrite(self):
        out = self.tmp / "out2"
        out.mkdir()
        (out / "POTCAR").write_text("旧的", encoding="utf-8")
        status, d = self._post("/api/pp/write", {
            "source": str(self.src), "out_dir": str(out),
            "lib": str(self.lib), "confirm": True})
        self.assertEqual(status, 400)
        self.assertIn("已存在", d["error"])
        self.assertEqual((out / "POTCAR").read_text(encoding="utf-8"), "旧的")


if __name__ == "__main__":
    unittest.main()
