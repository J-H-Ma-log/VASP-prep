"""网页服务：`python -m vasp_core.webui`，然后浏览器打开 http://127.0.0.1:8765。

【为什么只用标准库 http.server】
    装 Flask/FastAPI 都要 pip；这台机器上系统 Python 是干净的、超算上更不能装。
    本工具就一个人在本机用，页面只有一屏，标准库完全够，还省掉"环境装不上"的问题。

【为什么只监听 127.0.0.1】
    127.0.0.1 是"只有本机能访问"的地址。就算你开着防火墙，别人也连不进来；
    反过来，如果绑 0.0.0.0，同办公室的人都能改你的 VASP 输入——没有登录功能，很危险。

【接口】（完整路由见 do_GET / do_POST；这里列主要的）
    GET  /                 返回网页（web/index.html）
    GET  /api/status       返回配置摘要 + 模型是否在线
    GET  /api/browse       弹系统原生"选择文件夹"对话框（kind=source|output）
    GET  /api/layers       层识别（只读）：?source=&axis=&method=&tol= → 层表
    GET  /api/pp/status    赝势库状态（匹配页头部，只读）
    GET  /api/pp/match     POSCAR ↔ 赝势库匹配（只读）：?source=&lib=&map=Mo=Mo_sv
    GET  /api/alg/list     内置算法清单（算法套件页下拉，只读）
    GET  /api/llm/models   列出模型端点上的可用模型（模型下拉框用，只读）
    GET  /api/llm/endpoints 设置页端点列表：预设 + 自定义 profile（不含 key）
    GET  /api/memory/config 设置页记忆层配置 + 库统计（只读）
    GET  /api/agent/status 智能体会话轮询：?after=序列号 → 事件增量 + diff
    GET  /api/memory/stats 记忆库统计 + 端点状态（历史算例页头部，只读）
    GET  /api/memory/list  ?query= 语义检索 / 不带 query 按时间浏览历史记录
    POST /api/preview      {source, output, text} → 读文件/理解/试算/diff
    POST /api/layer/preview {source, layers, shift, mode, axis, method, tol}
                           → 层间平移（结构化面板，不经自然语言理解）
    POST /api/rotate/preview {source, layers, angle, about, pivot, axis, unit, method, tol}
                             → 层间旋转（结构化面板，不经自然语言理解）
    POST /api/agent/start  {source, task} → 开智能体会话（后台线程跑循环）
    POST /api/agent/stop   {session_id} → 请求停止（下一个检查点生效）
    POST /api/agent/write  {session_id, name, confirm} → 用户点「写入」后落盘 runs/<名称>/
    POST /api/agent/resume {session_id, instruction} → 续接同一会话（v4.5.0 多结果）
    POST /api/memory/index {roots?, limit?} → 重扫 runs/ 与 batches/ 建记忆索引
    POST /api/llm/model    {model} → 切换模型（存 local.toml + 立即生效）
    POST /api/llm/test     {base_url, model, api_key?} → 设置页"测试连接"（不动配置）
    POST /api/llm/endpoint {name} → 应用预设/自定义端点为当前对话模型
    POST /api/llm/profile/save {name, base_url, model, api_key} → 存自定义端点
    POST /api/memory/config {backend?, model?, base_url?, api_key?, confirm_remote?}
                           → 应用记忆层配置（重建记忆库单例）
    POST /api/memory/test  {backend?, model?, ...} → 记忆层"测试连接"（dims/延迟）
    POST /api/pp/write     {source, out_dir, lib?, mapping?, confirm} → 拼写 POTCAR
    POST /api/alg/run      {source, out_root, algos[], prefix?, kpoints?, iterations?,
                            package_dir?, confirm} → 批量产出算例目录（算法套件）
    POST /api/write        {job_id, confirm:true} → 真正写入输出目录
    错误统一返回 {"ok": false, "error": "..."}，网页上直接显示。

【不这么干会怎样】
    把"预览"和"写入"合成一个接口，用户点一下就直接改文件，
    没有机会看 diff —— 那正是之前反复强调要避免的。
"""

from __future__ import annotations

import getpass
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import agent_service
from . import batch as batch_mod
from . import browse
from . import config as config_mod
from . import db as db_mod
from . import llm as llm_mod
from . import memory as memory_mod
from . import paths as paths_mod
from . import service
from . import __version__
from .config import ROOT
from .errors import PrepError

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
INDEX = WEB_DIR / "index.html"
MAX_BODY = 1 << 20  # 1 MB，够放一段需求文本；防止有人塞大文件把内存打满
CFG = config_mod.load()
# 预览/写入串行执行：同一时刻只跑一个，避免两个请求同时写舞台目录
_PREP_LOCK = threading.Lock()
# 批量预览的结果（含每个材料的 recipe）要留到用户点"写入"时用；
# 只留最近 3 个，避免网页开一整天后内存里堆几百份配方。
_BATCH_JOBS: dict[str, dict] = {}
_BATCH_KEEP = 3


def _open_folder(p: Path) -> tuple[bool, str]:
    """在系统文件管理器里打开一个目录，返回 (是否成功, 说明)。

    【为什么失败不算错】进程被沙箱降成 Low 完整性时（本机从 AI 工具里启动就是），
    系统不允许它去启动 explorer.exe —— 这时"打不开"是环境限制，不是用户做错了。
    与其弹一串 WinError 5，不如告诉用户"路径已复制，手动粘贴到资源管理器"。
    """
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(p))  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])  # noqa: S603
        else:
            subprocess.Popen(["xdg-open", str(p)])  # noqa: S603
        return True, "已用系统资源管理器打开"
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _batch_public(pv: dict) -> dict:
    """把批量预览结果裁成网页需要的样子：去掉每个材料的完整 recipe（大且无用）。"""
    items = []
    for it in pv["items"]:
        items.append({
            "material": it["material"],
            "value": it["value"],
            "param_dir": it["param_dir"],
            "target": it["target"],
            "status": it["status"],
            "issue": it["issue"],
            "natoms": it.get("natoms"),
            "natoms_after": it.get("natoms_after"),
            "ops": [o.get("detail", "") for o in it.get("ops", [])],
            "incar_changes": [f"{c['key']} {c.get('old')}→{c.get('new')}"
                              for c in it.get("incar_changes", [])],
        })
    return {
        "batch": pv["batch"],
        "batch_dir": pv["batch_dir"],
        "n_total": pv["n_total"],
        "n_ok": pv["n_ok"],
        "values": pv["values"],
        "materials": [m["name"] for m in pv["materials"]],
        "items": items,
        "logs": pv.get("logs", []),
        "written": pv.get("written"),
        "skipped": pv.get("skipped"),
        "failed": pv.get("failed"),
    }


def _can_write(d: Path) -> bool:
    """试建一个临时目录再删掉，判断这个进程能不能写 d。"""
    try:
        d.mkdir(parents=True, exist_ok=True)
        probe = d / f".probe_{uuid.uuid4().hex[:8]}"
        probe.mkdir()
        probe.rmdir()
        return True
    except OSError:
        return False


_BAD_NAME_CHARS = set('\\/:*?"<>|')


def _clean_run_name(name: str) -> str:
    """校验用户起的输出文件夹名：不允许路径分隔符/Windows 保留字符。

    【为什么必须校验】这个名字会被拼成 `runs\\<名字>`；如果允许 `..\\..`，
        程序就会把文件写到 runs 外面——沙箱里写不进去（报 WinError 5），
        普通环境下则会写到用户没想到的地方。
    """
    name = (name or "").strip().strip(".")
    if not name:
        return ""
    bad = [c for c in name if c in _BAD_NAME_CHARS or ord(c) < 32]
    if bad:
        raise PrepError(f"输出名称里不能有这些字符：{''.join(bad)}（只允许中英文、数字、空格、- _ .）")
    if len(name) > 60:
        raise PrepError("输出名称太长（最多 60 个字符）")
    if name in (".", ".."):
        raise PrepError("输出名称不能是 . 或 ..")
    return name


def _run_output_path(source: str, name: str) -> str:
    """把"输出名称"转成 runs 下的绝对路径；重名自动加 _2/_3，绝不覆盖已有结果。"""
    base = _clean_run_name(name) or f"{Path(source).name or 'run'}_out"
    runs = ROOT / CFG.paths.default_output
    candidate = runs / base
    i = 2
    while candidate.exists():
        candidate = runs / f"{base}_{i}"
        i += 1
        if i > 999:
            raise PrepError("runs 下同名文件夹太多，请换个名称")
    return str(candidate.resolve())


# ---------------------------------------------------------------------------
# 记忆库（历史算例页 + 智能体 search_history 共用）
# ---------------------------------------------------------------------------

_MEMORY_STORE = None


def _memory_store():
    """懒加载并缓存记忆库单例。

    网页路由与智能体会话共用同一个 sqlite 连接（线程安全由 VectorStore
    内部锁保证）；backend=off 或端点不可用时拿到的是降级库（检索返回
    空列表 + reason），页面据此显示"记忆库未启用"。测试可直接替换
    webui._MEMORY_STORE 指向临时库。
    """
    global _MEMORY_STORE
    if _MEMORY_STORE is None:
        _MEMORY_STORE = memory_mod.open_store(CFG.memory)
    return _MEMORY_STORE


def _memory_public() -> dict:
    """记忆层配置的对外视图：永不返回 api_key 本身，只有"是否已配"。"""
    backend = (CFG.memory.backend or "").strip().lower()
    model = (CFG.memory.model or "").strip() or memory_mod.default_model(backend)
    return {"backend": CFG.memory.backend, "model": model,
            "model_auto": not (CFG.memory.model or "").strip(),
            "base_url": CFG.memory.base_url, "api_key_set": bool(CFG.memory.api_key),
            "confirm_remote": CFG.memory.confirm_remote}


def _merged_llm_profiles(cfg: config_mod.Config) -> list[dict]:
    """内置预设 + 用户自定义端点合并成设置页的端点列表（不含 key 本身）。

    自定义 profile 与预设同名时只覆盖连接参数（base_url/model），label 与
    builtin 标记保持预设的——所以预设列表永远有兜底，用户改坏了也能删掉
    local.toml 里对应块恢复原状。排序：预设在前，其余按名字。
    """
    merged: dict[str, dict] = {}
    for name, preset in config_mod.LLM_PRESETS.items():
        merged[name] = {"name": name, "label": preset["label"],
                        "base_url": preset.get("base_url", ""),
                        "model": preset.get("model", ""),
                        "builtin": True, "api_key_set": False}
    for name, prof in (cfg.llm_profiles or {}).items():
        if name in merged:
            item = merged[name]
            for k in ("base_url", "model"):
                if prof.get(k):
                    item[k] = prof[k]
            if prof.get("api_key"):
                item["api_key_set"] = True
        else:
            merged[name] = {"name": name, "label": prof.get("label", name),
                            "base_url": prof.get("base_url", ""),
                            "model": prof.get("model", ""),
                            "builtin": False,
                            "api_key_set": bool(prof.get("api_key"))}
    return sorted(merged.values(), key=lambda p: (not p["builtin"], p["name"]))


def runtime_mode() -> dict:
    """判断当前进程是"普通启动"还是"受限环境（只能写程序目录）"。

    【为什么要判断】在 AI 沙箱里启动时，进程只能写工作区，写桌面会报
        `PermissionError [WinError 5]`，用户会以为是自己选错目录。
        启动时探一次、状态接口再报一次，界面就能直说"换普通方式启动"。
    """
    home = Path.home()
    workspace_ok = _can_write(ROOT / "runs")
    home_ok = _can_write(home)
    mode = "normal" if home_ok else "restricted"
    label = "普通权限（可选任意输出目录）" if home_ok else "受限环境（只能写程序目录 runs/）"
    return {
        "mode": mode,
        "label": label,
        "workspace_writable": workspace_ok,
        "home_writable": home_ok,
        "home": str(home),
        "integrity": integrity_level(),
    }


def integrity_level() -> str:
    """读当前进程的 Windows 完整性级别（Low/Medium/High）。

    【为什么要看】沙箱不是靠"目录权限"限制，而是把子进程降到 Low 完整性级别；
        Low 进程写不了 Medium 的桌面/文档/用户目录，报错却是 WinError 5，很容易误判。
        显示这一行，就能立刻区分"启动方式不对"和"目录权限真的有问题"。

    【为什么用 whoami 而不是 ctypes】ctypes 调 OpenProcessToken/GetTokenInformation
        要手工声明一堆指针类型，一旦漏了就静默失败；whoami 的输出里直接有
        `Mandatory Label\\Low Mandatory Level Label S-1-16-4096`，稳定且好核对。
    """
    try:
        p = subprocess.run(["whoami", "/groups"], capture_output=True,
                           text=True, errors="replace", timeout=10)
        text = (p.stdout or "") + (p.stderr or "")
        if "S-1-16-4096" in text:
            return "Low"
        if "S-1-16-8192" in text:
            return "Medium"
        if "S-1-16-12288" in text:
            return "High"
        return "unknown"
    except Exception:  # noqa: BLE001 - 拿不到就显示 unknown，不影响主流程
        return "unknown"


class Handler(BaseHTTPRequestHandler):
    server_version = "vasp-prep/6.1.2"

    # ---- 小工具 ----
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: dict) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise PrepError("请求体太大")
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise PrepError(f"请求不是合法 JSON：{exc}") from exc

    def log_message(self, fmt: str, *args) -> None:  # 静音默认访问日志（太吵）
        pass

    # ---- 路由 ----
    def do_GET(self) -> None:  # noqa: N802 (http.server 的命名约定)
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                if not INDEX.exists():
                    return self._send(500, "缺少 web/index.html".encode("utf-8"),
                                      "text/plain; charset=utf-8")
                return self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            if path == "/api/status":
                if CFG.llm.enabled:
                    model = llm_mod.probe(CFG).to_dict()
                else:
                    model = {"available": False, "base_url": CFG.llm.base_url,
                             "models": [], "elapsed_ms": 0,
                             "reason": "已在 vasp-prep.toml 里禁用模型（llm.enabled=false）"}
                return self._json(200, {
                    "ok": True,
                    "version": __version__,
                    "config": config_mod.as_dict(CFG),
                    "model": model,
                    # 运行信息：排查"写不进去/连错服务"时，先看这里是谁在跑
                    "runtime": {
                        "pid": os.getpid(),
                        "cwd": str(Path.cwd()),
                        "user": getpass.getuser(),
                        "python": sys.executable,
                        "run_mode": runtime_mode(),
                    },
                })
            if path == "/api/browse":
                # 弹"原生"文件夹对话框；kind=source 选源目录，kind=output 选输出父目录
                qs = parse_qs(urlparse(self.path).query)
                kind = (qs.get("kind") or ["source"])[0]
                initial = (qs.get("initial") or [""])[0]
                title = "选择源目录（含 POSCAR 的文件夹）" if kind == "source" \
                    else "选择输出位置（选一个父文件夹，程序会在里面新建子目录）"
                picked = browse.pick_directory(initial or None, title)
                return self._json(200, {"ok": True, "path": picked, "cancelled": picked is None})
            if path == "/api/open":
                # 打开"人该看的目录"：runs / batches / materials / imports。
                # 也允许带 path= 直接打开任意已存在的目录（批量根、下载子文件夹）。
                qs = parse_qs(urlparse(self.path).query)
                kind = (qs.get("kind") or ["runs"])[0]
                raw = (qs.get("path") or [""])[0]
                target = Path(raw).expanduser() if raw else paths_mod.resolve_kind(kind, CFG)
                target.mkdir(parents=True, exist_ok=True)
                opened, message = _open_folder(target)
                return self._json(200, {"ok": True, "path": str(target),
                                        "opened": opened, "message": message})
            if path == "/api/batch/scan":
                qs = parse_qs(urlparse(self.path).query)
                root = (qs.get("root") or [""])[0].strip()
                if not root:
                    raise PrepError("请先填批量根目录")
                depth = int((qs.get("depth") or [str(CFG.batch.recursive_depth)])[0])
                with _PREP_LOCK:
                    scan = batch_mod.scan_materials(root, depth=depth, cfg=CFG)
                return self._json(200, {"ok": True, "scan": scan})
            if path == "/api/ls":
                # 受限进程打不开资源管理器时的替代：把目录内容列在网页里。
                # 只读、只列一层、最多 300 条，避免误点到大盘把页面卡死。
                qs = parse_qs(urlparse(self.path).query)
                kind = (qs.get("kind") or ["runs"])[0]
                raw = (qs.get("path") or [""])[0]
                target = Path(raw).expanduser() if raw else paths_mod.resolve_kind(kind, CFG)
                if not target.exists():
                    raise PrepError(f"目录还不存在：{target}")
                if not target.is_dir():
                    raise PrepError(f"不是目录：{target}")
                items = []
                for p in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:300]:
                    try:
                        stt = p.stat()
                        items.append({
                            "name": p.name,
                            "dir": p.is_dir(),
                            "size": 0 if p.is_dir() else stt.st_size,
                            "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(stt.st_mtime)),
                        })
                    except OSError:
                        continue
                return self._json(200, {"ok": True, "path": str(target), "items": items,
                                        "parent": str(target.parent)})
            if path == "/api/db/providers":
                # 数据源能力表：v5 起只支持 MP（官方 API，需要 key）
                return self._json(200, {"ok": True, "providers": [
                    {"id": "mp", "label": "Materials Project（官方 API，需要 API key）",
                     "mode": "search+download"},
                ]})
            if path == "/api/db/status":
                # key 配置状态给网页显示；绝不返回 key 本身
                env_key = (os.environ.get(CFG.db.mp_api_key_env) or "").strip()
                configured = bool(env_key or CFG.db.mp_api_key)
                source = "env" if env_key else ("local" if CFG.db.mp_api_key else "")
                return self._json(200, {"ok": True, "configured": configured,
                                        "source": source, "env_name": CFG.db.mp_api_key_env})
            if path == "/api/db/search":
                qs = parse_qs(urlparse(self.path).query)
                provider = (qs.get("provider") or ["mp"])[0]
                formula = (qs.get("formula") or [""])[0].strip()
                try:
                    limit = int((qs.get("limit") or ["20"])[0])
                    offset = int((qs.get("offset") or ["0"])[0])
                except ValueError:
                    raise PrepError("limit/offset 必须是整数")
                if provider != "mp":
                    raise PrepError(f"目前只支持 Materials Project（收到 {provider!r}）")
                if not formula:
                    raise PrepError("请先填化学式，例如 MoS2")
                with _PREP_LOCK:
                    page = db_mod.search_page(formula, limit=limit, offset=offset, cfg=CFG)
                out = page.to_dict()
                out["ok"] = True
                out["key_configured"] = bool(CFG.db.mp_api_key)
                return self._json(200, out)
            if path == "/api/layers":
                # 层识别（只读）：网页"层间平移"页签先调这里让用户看见层，
                # 再决定选哪几层；不建 Job、不写任何文件。
                qs = parse_qs(urlparse(self.path).query)
                source = (qs.get("source") or [""])[0].strip()
                if not source:
                    raise PrepError("请先填源目录（含 POSCAR 的文件夹）")
                axis_raw = (qs.get("axis") or ["c"])[0]
                method = (qs.get("method") or ["auto"])[0]
                tol_raw = (qs.get("tol") or [""])[0].strip()
                with _PREP_LOCK:
                    table = service.detect_source_layers(
                        source, axis=axis_raw, method=method,
                        tol=(float(tol_raw) if tol_raw else None))
                table["ok"] = True
                return self._json(200, table)
            if path == "/api/pp/status":
                # 赝势匹配页头部：配置的库路径 + 是否扫得到（v4.9.0，只读）。
                with _PREP_LOCK:
                    st = service.potcar_status(CFG)
                return self._json(200, {"ok": True, **st})
            if path == "/api/pp/match":
                # 赝势匹配（只读）：?source=&lib=&map=Mo=Mo_sv&map=S=S —— 匹配表。
                qs = parse_qs(urlparse(self.path).query)
                source = (qs.get("source") or [""])[0].strip()
                if not source:
                    raise PrepError("请先填源目录或 POSCAR 路径")
                lib = (qs.get("lib") or [""])[0].strip() or None
                mapping = {}
                for kv in qs.get("map", []):
                    if "=" in kv:
                        k, v = kv.split("=", 1)
                        mapping[k.strip()] = v.strip()
                with _PREP_LOCK:
                    m = service.match_potcar_service(source, lib, mapping=mapping or None,
                                                     cfg=CFG)
                # 不覆盖 m["ok"]：缺元素时匹配表自带 ok=False，网页据此锁掉写入按钮
                return self._json(200, m)
            if path == "/api/alg/list":
                # 算法套件页下拉：内置算法清单（v5.0.0，只读）。
                return self._json(200, {"ok": True, **service.algorithms_list()})
            if path == "/api/memory/stats":
                # 历史算例页头部：库统计 + 端点状态；绝不返回 key。
                # stats 嵌套返回，网页 renderHistStats 直接读 stats.enabled。
                store = _memory_store()
                return self._json(200, {"ok": True,
                                        "backend": CFG.memory.backend,
                                        "stats": store.stats()})
            if path == "/api/memory/list":
                # 有 query 走语义检索（相关度排序）；没有就走"最近浏览"。
                qs = parse_qs(urlparse(self.path).query)
                query = (qs.get("query") or [""])[0].strip()
                kind = (qs.get("kind") or [""])[0].strip()
                kinds = [kind] if kind else None
                try:
                    k = int((qs.get("k") or ["8"])[0])
                    limit = int((qs.get("limit") or ["50"])[0])
                except ValueError:
                    raise PrepError("k/limit 必须是整数")
                store = _memory_store()
                if query:
                    items, reason = store.search(query, k=max(1, min(k, 50)),
                                                 kinds=kinds)
                else:
                    items, reason = store.list_recent(kinds=kinds,
                                                      limit=max(1, min(limit, 200)))
                return self._json(200, {"ok": True, "query": query,
                                        "items": items, "reason": reason,
                                        "stats": store.stats()})
            if path == "/api/llm/models":
                # 模型下拉框的数据源：只列名字，不鉴权、不返回 key。
                return self._json(200, {"ok": True, **llm_mod.list_models(CFG)})
            if path == "/api/llm/endpoints":
                # 设置页对话模型卡：预设 + 自定义端点列表（不含 key 本身）。
                return self._json(200, {"ok": True,
                                        "endpoints": _merged_llm_profiles(CFG),
                                        "current": {"base_url": CFG.llm.base_url,
                                                    "model": CFG.llm.model,
                                                    "privacy": CFG.llm.privacy,
                                                    "api_key_set": bool(CFG.llm.api_key)}})
            if path == "/api/memory/config":
                # 设置页记忆模型卡：配置 + 库统计（只读 GET）。
                return self._json(200, {"ok": True, "memory": _memory_public(),
                                        "stats": _memory_store().stats()})
            if path == "/api/agent/status":
                qs = parse_qs(urlparse(self.path).query)
                try:
                    after = int((qs.get("after") or ["0"])[0])
                except ValueError:
                    raise PrepError("after 必须是整数（事件序列号）")
                session = agent_service.status(after_seq=after)
                session["ok"] = True
                return self._json(200, session)
            return self._json(404, {"ok": False,
                                    "error": f"没有这个路径：GET {path}"})
        except PrepError as exc:
            # 用户输入/路径问题：400，并保持 JSON 形状；别让它变成 500 吓人一跳
            return self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:  # 任何未预期错误都变成 JSON，别让网页看到空白
            return self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            data = self._read_json()
            if path == "/api/preview":
                source = str(data.get("source") or "").strip()
                name = str(data.get("name") or "").strip()
                text = str(data.get("text") or "").strip()
                if not source or not text:
                    raise PrepError("请先选源目录并写一句需求")
                output = _run_output_path(source, name)
                with _PREP_LOCK:
                    job = service.preview(source, output, text, CFG)
                return self._json(200, {"ok": True, "job": job.to_dict()})
            if path == "/api/layer/preview":
                # 结构化"层间平移"入口：参数由网页面板构造，不经自然语言理解。
                # layers 直接放行 int/list/str（"top"/"bottom"），校验在算子里做——
                # 这样 400 的错误消息能带上"第几层"这种用户能看懂的细节。
                source = str(data.get("source") or "").strip()
                name = str(data.get("name") or "").strip()
                layers = data.get("layers")
                shift = data.get("shift")
                if not source:
                    raise PrepError("请先选源目录")
                if layers is None or shift is None:
                    raise PrepError("请选择要平移的层并填写位移")
                with _PREP_LOCK:
                    job = service.preview_layer(
                        source, _run_output_path(source, name),
                        layers=layers, shift=shift,
                        mode=str(data.get("mode") or "direct"),
                        axis=data.get("axis", 2),
                        method=str(data.get("method") or "auto"),
                        tol=data.get("tol"),
                        cfg=CFG, name=name or "layer_shift",
                    )
                return self._json(200, {"ok": True, "job": job.to_dict()})
            if path == "/api/rotate/preview":
                # 结构化"层间旋转"入口：与 /api/layer/preview 同一模式——参数由
                # 网页面板构造，校验（公度角、180° 翻层限制、层号）都在算子里做，
                # 400 的错误消息才能带上"60° 的倍数"这种用户能看懂的细节。
                # pivot 三种形状原样放行：字符串关键字或 [fx,fy,fz] 数组。
                source = str(data.get("source") or "").strip()
                name = str(data.get("name") or "").strip()
                layers = data.get("layers")
                angle = data.get("angle")
                if not source:
                    raise PrepError("请先选源目录")
                if layers is None or angle is None:
                    raise PrepError("请选择要旋转的层并填写旋转角度")
                if isinstance(angle, bool) or not isinstance(angle, (int, float)):
                    raise PrepError("旋转角度必须是数字（单位由 unit 决定，默认度）")
                with _PREP_LOCK:
                    job = service.preview_rotate(
                        source, _run_output_path(source, name),
                        layers=layers, angle=angle,
                        axis=data.get("axis", 2),
                        about=str(data.get("about") or "stack"),
                        pivot=data.get("pivot", "center"),
                        unit=str(data.get("unit") or "deg"),
                        method=str(data.get("method") or "auto"),
                        tol=data.get("tol"),
                        cfg=CFG, name=name or "layer_rotate",
                    )
                return self._json(200, {"ok": True, "job": job.to_dict()})
            if path == "/api/memory/index":
                # 重新扫描 runs/ 与 batches/ 建索引（哈希去重，重复点不膨胀）。
                roots = data.get("roots")
                limit = data.get("limit")
                if roots is not None:
                    if (not isinstance(roots, list)
                            or not all(isinstance(r, str) and r.strip() for r in roots)):
                        raise PrepError("roots 必须是非空字符串列表（目录路径）")
                if limit is not None and (isinstance(limit, bool)
                                          or not isinstance(limit, int) or limit < 1):
                    raise PrepError("limit 必须是正整数")
                rep = memory_mod.index_runs(
                    CFG.memory,
                    roots=[Path(r.strip()) for r in roots] if roots else None,
                    limit=limit)
                rep["ok"] = True
                return self._json(200, rep)
            if path == "/api/batch/preview":
                root = str(data.get("root") or "").strip()
                text = str(data.get("text") or "").strip()
                if not root or not text:
                    raise PrepError("请先填批量根目录并写一句需求")
                name = str(data.get("name") or "").strip()
                ivdw = str(data.get("ivdw") or "").strip()
                depth = data.get("depth")
                with _PREP_LOCK:
                    pv = batch_mod.preview_batch(
                        root, text, name=name, ivdw=ivdw,
                        cfg=CFG, depth=int(depth) if depth not in (None, "") else None)
                bid = uuid.uuid4().hex[:10]
                _BATCH_JOBS[bid] = pv
                while len(_BATCH_JOBS) > _BATCH_KEEP:
                    _BATCH_JOBS.pop(next(iter(_BATCH_JOBS)))
                out = _batch_public(pv)
                out["id"] = bid
                return self._json(200, {"ok": True, "batch": out})
            if path == "/api/batch/write":
                bid = str(data.get("id") or "")
                if not data.get("confirm"):
                    raise PrepError("写入需要 confirm=true（网页上就是那次确认点击）")
                pv = _BATCH_JOBS.get(bid)
                if pv is None:
                    raise PrepError("找不到这个批量预览（可能已过期，请重新预览）")
                with _PREP_LOCK:
                    pv = batch_mod.write_batch(pv, force=bool(data.get("force")))
                out = _batch_public(pv)
                out["id"] = bid
                # v4.8.0：批量落盘同样记任务原话 + 批次目录
                memory_mod.remember_task(_memory_store(), str(pv.get("text") or ""),
                                         dir=str(pv.get("batch_dir") or ""),
                                         source=str(pv.get("root") or ""),
                                         name=str(pv.get("name") or ""),
                                         label="batch_write")
                return self._json(200, {"ok": True, "batch": out})
            if path == "/api/db/download":
                provider = str(data.get("provider") or "").strip()
                cid = str(data.get("id") or "").strip()
                if not provider or not cid:
                    raise PrepError("缺少 provider 或 id")
                cand = db_mod.Candidate(provider=provider, id=cid,
                                        formula=str(data.get("formula") or ""),
                                        url=str(data.get("url") or ""))
                with _PREP_LOCK:
                    dest = db_mod.download(cand, CFG, subdir=str(data.get("subdir") or ""),
                                           force=bool(data.get("force")))
                return self._json(200, {"ok": True, "path": str(dest)})
            if path == "/api/db/key":
                # 保存 MP API key 到 vasp-prep.local.toml（本机私有文件，已 gitignore）
                key = str(data.get("key") or "").strip()
                if not key:
                    raise PrepError("key 不能为空；要清除已保存的 key，"
                                    "请直接编辑项目根目录的 vasp-prep.local.toml")
                try:
                    with _PREP_LOCK:
                        config_mod.save_local_db_key(key)
                        CFG.db.mp_api_key = key  # 立即生效，不用重启服务
                except ValueError as exc:
                    raise PrepError(str(exc)) from exc
                return self._json(200, {"ok": True, "configured": True, "source": "local"})
            if path == "/api/db/import":
                raw = str(data.get("path") or "").strip()
                if not raw:
                    raise PrepError("缺少要导入的路径")
                p = Path(raw).expanduser()
                provider = str(data.get("provider") or "import")
                subdir = str(data.get("subdir") or "")
                with _PREP_LOCK:
                    if p.is_dir():
                        dirs = db_mod.import_folder(p, provider=provider, subdir=subdir,
                                                    cfg=CFG, force=bool(data.get("force")))
                    else:
                        dirs = [db_mod.import_file(p, provider=provider, subdir=subdir,
                                                   cfg=CFG, force=bool(data.get("force")))]
                return self._json(200, {"ok": True, "paths": [str(d) for d in dirs]})
            if path == "/api/agent/start":
                # 智能体模式入口：后台线程跑 run_agent，网页轮询 /api/agent/status。
                # 同一时刻只允许一个会话；模型在循环里永远拿不到写盘权限（yes_write=False）。
                source = str(data.get("source") or "").strip()
                task = str(data.get("task") or "").strip()
                if not source:
                    raise PrepError("请先选源目录（含 POSCAR 的文件夹）")
                if not task:
                    raise PrepError("请写一句任务，例如「ENCUT 调到 520，K 点改成 5 5 1」")
                with _PREP_LOCK:
                    session = agent_service.start(source, task, CFG)
                return self._json(200, {"ok": True, "session": session})
            if path == "/api/agent/stop":
                out = agent_service.stop(str(data.get("session_id") or "") or None)
                return self._json(200, {"ok": True, **out})
            if path == "/api/agent/write":
                # 会话落盘：只走这一条路（用户点按钮）；模型调 commit_job 会被循环拦截。
                # v4.5.0：写入不再终结会话——可继续输入新要求后写入下一个结果。
                sid = str(data.get("session_id") or "").strip()
                name = str(data.get("name") or "").strip()
                if not data.get("confirm"):
                    raise PrepError("写入需要 confirm=true（网页上就是那次确认点击）")
                with _PREP_LOCK:
                    out = agent_service.write(sid, name, CFG)
                return self._json(200, {"ok": True, **out})
            if path == "/api/agent/resume":
                # 续接同一会话（v4.5.0）：同一暂存区跑下一阶段，实现多结果工作流。
                sid = str(data.get("session_id") or "").strip()
                instruction = str(data.get("instruction") or "").strip()
                if not instruction:
                    raise PrepError("请写一句续接指令，例如「把顶层旋转 60° 再产出一个结果」")
                with _PREP_LOCK:
                    session = agent_service.resume(sid, instruction, CFG)
                return self._json(200, {"ok": True, "session": session})
            if path == "/api/llm/model":
                # 切换模型：写 local.toml（重启仍生效）+ 改内存 CFG（立即生效）。
                # 存完顺手探活，把"端点没有这个模型"当场告诉用户，而不是等任务失败。
                model = str(data.get("model") or "").strip()
                try:
                    config_mod.save_local_llm_model(model)
                except ValueError as exc:
                    raise PrepError(str(exc)) from exc
                CFG.llm.model = model
                pr = llm_mod.probe(CFG)
                return self._json(200, {"ok": True, "model": model,
                                        "source": "local",
                                        "model_available": pr.available,
                                        "probe_reason": pr.reason,
                                        "models": pr.models})
            if path == "/api/llm/test":
                # 设置页"测试连接"：用表单里填的参数临时探活，不动任何配置。
                base_url = str(data.get("base_url") or "").strip().rstrip("/")
                model = str(data.get("model") or "").strip()
                api_key = str(data.get("api_key") or "").strip()
                if not base_url.lower().startswith(("http://", "https://")):
                    raise PrepError("端点地址必须以 http:// 或 https:// 开头")
                if not model:
                    raise PrepError("请先填模型名")
                # v4.8.1：云端端点没填 key 时直接说明——别拿 "ollama" 当
                # key 打出去，那只会换来一个让人看不懂的 401。
                if memory_mod.is_remote(base_url) and not api_key:
                    raise PrepError(
                        "这是云端端点：必须填 API key（本地 Ollama 不需要）。"
                        "在「API key」框里填入服务方给的 key（一般 sk- 开头）再测。")
                # probe 读的是 cfg.llm.*（完整 Config），所以要包一层 Config，
                # 只换 llm 段——直接传 LlmConfig 会 AttributeError → 500。
                probe_cfg = config_mod.Config(llm=config_mod.LlmConfig(
                    enabled=True, base_url=base_url, model=model,
                    api_key=api_key or "ollama"))
                pr = llm_mod.probe(probe_cfg, timeout=10.0)
                out = pr.to_dict()
                out["ok"] = True
                return self._json(200, out)
            if path == "/api/llm/endpoint":
                # 设置页"应用"：把选中的端点配置（预设或自定义 profile）设为
                # 当前对话端点。运行中的智能体会话在 start 时已捕获自己的 cfg，
                # 不受影响——切换只对之后新开的会话生效。
                # v4.8.1：表单里的 key 框也一并接收——内置预设本身不带 key，
                # 云端端点只靠预设是配不上的（key 框留空应用 = 换个地方 401）。
                name = str(data.get("name") or "").strip()
                form_key = str(data.get("api_key") or "").strip()
                prof = next((p for p in _merged_llm_profiles(CFG) if p["name"] == name), None)
                if prof is None:
                    raise PrepError(f"没有这个端点配置：{name}（先在设置页保存）")
                base_url = prof["base_url"]
                model = prof["model"]
                if not base_url or not model:
                    raise PrepError(f"端点配置 {name} 缺少地址或模型名，请先补全再应用")
                # key 优先级：profile 里存过的 > 表单里现填的 > 没有
                api_key = (prof["api_key"] if prof.get("api_key_set") else "") or form_key or None
                if memory_mod.is_remote(base_url) and not api_key:
                    raise PrepError(
                        f"端点「{name}」是云端地址但还没有 API key：在上方 key 框"
                        f"填入后重新点「应用」（会一并保存），或点「存为自定义端点」。")
                try:
                    config_mod.save_local_llm_endpoint(base_url, model, api_key)
                except ValueError as exc:
                    raise PrepError(str(exc)) from exc
                CFG.llm.base_url = base_url
                CFG.llm.model = model
                if api_key is not None:
                    CFG.llm.api_key = api_key
                pr = llm_mod.probe(CFG, timeout=10.0)
                return self._json(200, {"ok": True, "applied": name,
                                        "base_url": base_url, "model": model,
                                        "probe": pr.to_dict()})
            if path == "/api/llm/profile/save":
                # 设置页"保存为自定义端点"：写 [llm.profiles.<名字>] 整块，
                # 同名覆盖；只入 local.toml（本机私有），绝不返回 key 本身。
                name = str(data.get("name") or "").strip()
                base_url = str(data.get("base_url") or "").strip()
                model = str(data.get("model") or "").strip()
                api_key = str(data.get("api_key") or "").strip()
                try:
                    config_mod.save_local_llm_profile(name, base_url, model, api_key)
                except ValueError as exc:
                    raise PrepError(str(exc)) from exc
                CFG.llm_profiles[name] = {"label": name, "base_url": base_url.rstrip("/"),
                                          "model": model, "api_key": api_key}
                return self._json(200, {"ok": True, "name": name,
                                        "endpoints": _merged_llm_profiles(CFG)})
            if path == "/api/memory/test":
                # 设置页记忆层"测试连接"：临时 MemoryConfig 探活（不落盘、
                # 不重建单例），返回 embedding 维度与延迟。
                mm = dict(data or {})
                probe_backend = str(mm.get("backend") or CFG.memory.backend)
                probe_model = (str(mm.get("model") or "").strip()
                               or memory_mod.default_model(probe_backend))
                probe_cfg = config_mod.MemoryConfig(
                    backend=probe_backend,
                    model=probe_model,
                    base_url=str(mm.get("base_url") or "").strip(),
                    api_key=str(mm.get("api_key") or "").strip(),
                    api_key_env=CFG.memory.api_key_env,
                    confirm_remote=bool(mm.get("confirm_remote", CFG.memory.confirm_remote)),
                    timeout=10,
                )
                # 配置错误（没勾确认/没 key/后端关着）如实报错，不拿本地兜底
                # 掩盖——这是"你配错了"，不是"服务暂时不可用"。
                try:
                    base, key = memory_mod.resolve_endpoint(probe_cfg)
                except memory_mod.MemoryUnavailable as exc:
                    raise PrepError(str(exc)) from exc
                try:
                    info = memory_mod.EmbeddingClient(base, probe_cfg.model,
                                                      api_key=key,
                                                      timeout=probe_cfg.timeout).probe()
                except memory_mod.MemoryUnavailable as exc:
                    # 运行时失败（402 余额不足/401/断网）时立刻测本地：记忆层
                    # 请求时本来就会自动回落，测试必须反映真实可用性。
                    if probe_backend != "ollama":
                        try:
                            linfo = memory_mod.EmbeddingClient(
                                memory_mod.DEFAULT_BASES["ollama"],
                                memory_mod.DEFAULT_MODELS["ollama"],
                                timeout=probe_cfg.timeout).probe()
                        except memory_mod.MemoryUnavailable as lexc:
                            raise PrepError(f"{exc}；本地 Ollama 也不可用（{lexc}）") from exc
                        return self._json(200, {"ok": True, "fallback": True,
                                                "cloud_error": str(exc),
                                                "hint": memory_mod.balance_hint(str(exc)),
                                                **linfo})
                    raise PrepError(str(exc)) from exc
                return self._json(200, {"ok": True, **info})
            if path == "/api/memory/config":
                # 设置页记忆层"应用"：写 [memory] + 同步内存 CFG + 重建记忆库
                # 单例（backend/端点变了必须重建，旧的 sqlite 连接不能带新配置）。
                backend = data.get("backend")
                # 模型不再由用户选：网页不传 model 时写空串（= 按后端自动），
                # 同时清掉 local.toml 里可能残留的旧模型名。
                model = data.get("model")
                if model is None:
                    model = ""
                base_url = data.get("base_url")
                api_key = data.get("api_key")
                confirm_remote = data.get("confirm_remote")
                try:
                    config_mod.save_local_memory_config(
                        backend=str(backend) if backend is not None else None,
                        model=str(model) if model is not None else None,
                        base_url=str(base_url) if base_url is not None else None,
                        api_key=str(api_key) if api_key is not None else None,
                        confirm_remote=(bool(confirm_remote)
                                        if confirm_remote is not None else None))
                except ValueError as exc:
                    raise PrepError(str(exc)) from exc
                if backend is not None:
                    CFG.memory.backend = str(backend).strip().lower()
                if model is not None:
                    CFG.memory.model = str(model).strip()
                if base_url is not None:
                    CFG.memory.base_url = str(base_url).strip().rstrip("/")
                if api_key is not None:
                    CFG.memory.api_key = str(api_key).strip()
                if confirm_remote is not None:
                    CFG.memory.confirm_remote = bool(confirm_remote)
                global _MEMORY_STORE
                # use_cache=False：open_store 的 _STORE_CACHE 按路径缓存、不看
                # 配置——不关缓存会拿回旧端点的库，"切到 off 仍然 enabled"。
                _MEMORY_STORE = memory_mod.open_store(CFG.memory, use_cache=False)
                store = _MEMORY_STORE
                effective = {
                    "enabled": bool(store.enabled),
                    "model": (store.client.model if store.client else None),
                }
                return self._json(200, {"ok": True,
                                        "memory": _memory_public(),
                                        "effective": effective,
                                        "stats": store.stats()})
            if path == "/api/pp/write":
                # 赝势匹配 → 拼写 POTCAR（写盘动作）：与 /api/write 同一安全模式，
                # 必须 confirm=true；绝不覆盖已有 POTCAR（overwrite 显式给才覆盖）。
                source = str(data.get("source") or "").strip()
                out_dir = str(data.get("out_dir") or "").strip()
                if not source or not out_dir:
                    raise PrepError("请填源目录（或 POSCAR 路径）和输出目录")
                if not data.get("confirm"):
                    raise PrepError("写入 POTCAR 需要 confirm=true（网页上就是那次点击）")
                lib = str(data.get("lib") or "").strip() or None
                mapping = {str(k): str(v) for k, v in
                           (data.get("mapping") or {}).items()} or None
                with _PREP_LOCK:
                    w = service.write_potcar_service(
                        source, lib, out_dir, mapping=mapping,
                        overwrite=bool(data.get("overwrite")), cfg=CFG)
                return self._json(200, {"ok": True, **w})
            if path == "/api/alg/run":
                # 算法套件 → 批量产出算例目录（写盘动作）：confirm 闸 + 绝不覆盖
                # 已有算例目录；ops 结构化变换暂只留接口（v6 智能体用）。
                source = str(data.get("source") or "").strip()
                out_root = str(data.get("out_root") or "").strip()
                algos = data.get("algos") or []
                if not source or not out_root:
                    raise PrepError("请填源目录（或 POSCAR 路径）和输出根目录")
                if not isinstance(algos, list) or not algos:
                    raise PrepError("请至少选择一个算法（algos）")
                if not data.get("confirm"):
                    raise PrepError("运行算法套件需要 confirm=true（网页上就是那次点击）")
                if ".." in out_root:
                    raise PrepError("输出根目录不允许包含 ..")
                iterations = {str(k): int(v) for k, v in
                              (data.get("iterations") or {}).items()} or None
                with _PREP_LOCK:
                    r = service.run_algorithms_service(
                        source, out_root, [str(a) for a in algos],
                        prefix=str(data.get("prefix") or "case"),
                        kpoints=(str(data["kpoints"])
                                 if data.get("kpoints") else None),
                        iterations=iterations,
                        package_dir=(str(data["package_dir"]).strip()
                                     if data.get("package_dir") else None),
                        cfg=CFG)
                # 一次批量产出 = 一条"提交的工作"记录（历史算例页）
                memory_mod.remember_task(_memory_store(),
                                         "算法套件：" + ", ".join(str(a) for a in algos),
                                         dir=r["out_root"], source=source,
                                         name=Path(r["out_root"]).name,
                                         label="algorithm_run")
                return self._json(200, {"ok": True, **r})
            if path == "/api/write":
                jid = str(data.get("job_id") or "")
                if not data.get("confirm"):
                    raise PrepError("写入需要 confirm=true（网页上就是那次确认点击）")
                with _PREP_LOCK:
                    job = service.write(jid, force=bool(data.get("force")))
                out = job.to_dict()
                out["written"] = True
                # v4.8.0：写盘成功 = 一次"提交的工作"——任务原话 + 产出目录
                # 进记忆库，历史算例页才能显示"我做过什么"。记忆层失败不影响写盘。
                memory_mod.remember_task(_memory_store(), job.request,
                                         dir=job.output, source=job.source,
                                         name=Path(job.output).name,
                                         label="recipe_write")
                return self._json(200, {"ok": True, "job": out})
            # 带方法和路径：旧进程 + 新网页（网页每次从磁盘读、Python 路由只在
            # 启动时加载）时，用户能一眼看出"这个接口服务端不认识"，而不是
            # 只看到一句没头没脑的"没有这个接口"。
            hint = "（网页是新版本时报这个错，说明 webui 进程还在跑旧代码，关闭后重新启动即可）" \
                if path.startswith("/api/") else ""
            return self._json(404, {"ok": False,
                                    "error": f"没有这个接口：POST {path}{hint}"})
        except PrepError as exc:
            return self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            return self._json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})


class _Server(ThreadingHTTPServer):
    """不允许两个进程同时绑同一个端口。

    http.server 默认 allow_reuse_address=True：Windows 上两个 webui 进程能
    同时监听 127.0.0.1:8765，连接随机落到其中一个——表现就是"网页有时能
    预览、有时报没有这个接口 / 页头版本是空的"。关掉复用后第二次绑定会
    直接失败，启动流程才可能给出"端口被占用"这种明确提示。
    """

    allow_reuse_address = False
    daemon_threads = True


def _existing_webui(host: str, port: int) -> dict | None:
    """探测端口上是否已经有一个 vasp-prep webui，返回它的 /api/status。

    启动前先问一句，避免"再双击一次"悄悄变成两个监听者；拿不到我们的
    JSON 就当作是别的程序占着端口，交给绑定失败去处理。
    """
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/status", timeout=0.8) as r:
            data = json.loads(r.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("ok") else None


def main(argv: list[str] | None = None) -> int:
    host, port = CFG.ui.host, CFG.ui.port
    running = _existing_webui(host, port)
    if running is not None:
        rt = running.get("runtime") or {}
        print("=" * 60)
        print(f"[提示] {host}:{port} 上已经有一个 webui 在运行：")
        print(f"       PID {rt.get('pid')}   版本 {running.get('version') or '未知（旧版本）'}")
        print("       直接刷新原来那个网页即可；要重启请先关掉它的命令行窗口。")
        print("       两个同时开着会出现“新旧混跑”：网页有时正常、有时报没有这个接口。")
        print("=" * 60)
        return 3
    # 端口被占就往后找 5 个，别让"上次没关干净"卡住今天的工作
    srv = None
    for p in range(port, port + 6):
        try:
            srv = _Server((host, p), Handler)
            port = p
            break
        except OSError as exc:
            if p == CFG.ui.port:
                print(f"[提示] {host}:{p} 绑定失败（{exc}），改用后面的端口……")
            continue
    if srv is None:
        print(f"[错误] {host}:{CFG.ui.port}~{CFG.ui.port + 5} 都被占用，请关掉占用程序或改 vasp-prep.toml 的 port")
        return 2
    if port != CFG.ui.port:
        print(f"[提示] 端口 {CFG.ui.port} 被占用，本次改用 {port}；请用下面打印的地址，别再用旧书签。")

    url = f"http://{host}:{port}/"
    mode = runtime_mode()
    print("=" * 60)
    print("VASP 前处理 · 网页版")
    print(f"地址：{url}    （只监听本机，别人访问不到）")
    print(f"模型：{CFG.llm.base_url}  →  {CFG.llm.model}")
    print(f"运行模式：{mode['label']}")
    print(f"进程完整性级别：{mode['integrity']}（Low = 被沙箱降权，Medium = 正常）")
    if mode["mode"] == "restricted":
        print("")
        print("!! 检测到受限环境：这个进程只能写程序自己的目录（runs/）。")
        print("!! 想自由选择输出目录（桌面/文档/D 盘），请关掉本窗口，")
        print("!! 从「资源管理器」里双击 启动网页.bat（不要从 AI 工具/受限终端里启动）。")
    print("按 Ctrl+C 或关闭这个窗口即停止。")
    print("=" * 60)

    if CFG.ui.auto_open:
        # 延迟 0.6 秒再开浏览器：先让服务进入监听状态，避免"连接被拒绝"
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止……")
    finally:
        service.cleanup_all()
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
