#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""memory.py —— embedding 记忆层：超长历史的"无损外存"（v4.5.0）。

它做什么
--------
智能体的上下文窗口永远有界（本地小模型窗口更小，Ollama 默认 ~4096 token 还
从头截断），但历史不应该有界。本模块把"窗口装不下的全文"和"历史算例摘要"
存进本地向量库（SQLite），需要时按语义检索回来——**窗口有界，历史无限**。

三条使用路径（同一套底座）：
1. 智能体压缩：agent.run_agent 把压缩丢弃的工具结果 remember() 进库，
   窗口里只留一行摘要；模型可用 search_history 工具主动检索。
2. 历史算例索引：index_runs() 扫描 runs/ 与 batches/，把每个含 POSCAR 的
   算例提一条摘要入库——这就是后续"历史算例模块"（v4.6+）的地基。
3. CLI 查询：python -m vasp_core.memory search "扩胞 IVDW" 直接问历史。

embedding 后端（同一套 OpenAI 兼容 /v1/embeddings 协议，配置切换）：
* ollama      ：本地 http://127.0.0.1:11434/v1，先 `ollama pull bge-m3`；
                数据不出本机（默认）。
* siliconflow ：https://api.siliconflow.cn/v1，BAAI/bge-m3 同型号同 1024 维，
                换端点向量库不用重建；但**结构数据会出本机**，必须显式
                [memory].confirm_remote=true 才启用（隐私按端点判定，
                与 llm.privacy 同一哲学）。
* off         ：关闭。压缩照常工作（它是纯本地确定性逻辑），只是丢掉的
                全文不入库、检索不可用——**记忆层挂掉永远不拖垮智能体**。

设计边界
--------
* 纯标准库：sqlite3 + urllib + array，无第三方依赖（离线可部署）。
* 向量库存原始 float32 + 纯 Python 余弦相似度：记忆量级是"几百到几万条"，
  不是亿级——引入 faiss 属于过度设计。
* 同文本哈希去重：同一结果重复入库只存一份（模型复读同一文件很常见）。
"""

from __future__ import annotations

import argparse
import array
import hashlib
import json
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import MemoryConfig, ROOT

__all__ = [
    "MemoryUnavailable", "EmbeddingClient", "VectorStore", "open_store",
    "resolve_endpoint", "is_remote", "index_runs", "main", "DEFAULT_BASES",
    "DEFAULT_MODELS", "default_model", "balance_hint",
]

# 两个内置端点：base_url 留空时按 backend 推断
DEFAULT_BASES = {
    "ollama": "http://127.0.0.1:11434/v1",
    "siliconflow": "https://api.siliconflow.cn/v1",
}

# 每个后端的默认 embedding 模型：网页不再让用户选（跟 vaspilot 一样自动）。
# 两边都是 bge-m3 家族、1024 维，切换后端时历史向量维度兼容。
DEFAULT_MODELS = {
    "ollama": "bge-m3",
    "siliconflow": "BAAI/bge-m3",
}


def default_model(backend: str) -> str:
    """后端对应的默认 embedding 模型；未知后端回落到 bge-m3。"""
    return DEFAULT_MODELS.get((backend or "").strip().lower(), DEFAULT_MODELS["ollama"])


def balance_hint(text: str) -> str:
    """402/余额不足时给一句用户能照着做的提示；其它错误返回空串。

    硅基流动的免费 embedding（bge-m3）也要求账户余额 ≥ 0：
    余额为 0 时返回 402 {"code":30001,"message":"Sorry, your account
    balance is insufficient"}。只说"测试失败"用户会以为是 key 或地址错，
    所以这里点破是"余额"，并给出可执行动作（充 ¥1）与本地兜底说明。
    """
    low = (text or "").lower()
    if ("402" in low or "balance" in low or "insufficient" in low
            or "余额" in low or "欠费" in low):
        return ("云端账户余额 ≤ 0：硅基流动连免费 bge-m3 也要求余额为正，"
                "充值任意金额（¥1 即可）后重试；这期间自动使用本地 Ollama。")
    return ""

_MAX_STORED_TEXT = 20000   # 单条入库文本上限（工具结果已被上游截到 6000，这是保险丝）
_MAX_SCAN_ROWS = 20000     # 检索时最多扫描的行数（量级远超正常用法）


class MemoryUnavailable(Exception):
    """embedding 后端不可用/被隐私门拦下/网络失败。

    调用方（智能体循环、工具）捕获后降级：跳过入库或返回空检索结果，
    绝不让记忆层故障拖垮主流程。
    """


def is_remote(base_url: str) -> bool:
    """端点是否出本机：host 不是回环（127.0.0.1/localhost/[::1]）就算远程。

    为什么按端点而不是按 backend 名：用户可能把 ollama 挂在局域网另一台机，
    也可能自建 siliconflow 兼容网关——数据往哪去只由 URL 决定。
    """
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return True  # 解析不了就当远程，宁可多拦不要少拦
    return host not in ("127.0.0.1", "localhost", "::1")


def resolve_endpoint(cfg: MemoryConfig) -> tuple[str, str | None]:
    """把 [memory] 配置解析成 (base_url, api_key)；隐私门在这里执行。

    违反任一条件抛 MemoryUnavailable，消息里写清"怎么解锁"——
    用户看到的是行动指引，不是堆栈。
    """
    backend = (cfg.backend or "").strip().lower()
    if backend in ("off", "none", ""):
        raise MemoryUnavailable("记忆层已关闭（[memory].backend='off'）；"
                                "要启用请设 backend='ollama'（本地，先 ollama pull bge-m3）"
                                "或 'siliconflow'（远程，需 API key 与 confirm_remote=true）")
    base = (cfg.base_url or "").strip() or DEFAULT_BASES.get(backend, "")
    if not base:
        raise MemoryUnavailable(f"未知记忆后端 {backend!r}：请设 backend='ollama' 或 "
                                "'siliconflow'，或直接给 [memory].base_url")
    if is_remote(base):
        if not cfg.confirm_remote:
            raise MemoryUnavailable(
                f"记忆端点 {base} 是远程服务：结构数据/工具结果会出本机。"
                "确认知情后设 [memory].confirm_remote=true（vasp-prep.local.toml）再启用")
        key = (cfg.api_key or "").strip()
        if not key:
            raise MemoryUnavailable(
                f"远程端点 {base} 需要 API key：设环境变量 {cfg.api_key_env}，"
                "或写进 vasp-prep.local.toml 的 [memory].api_key")
        return base.rstrip("/"), key
    return base.rstrip("/"), (cfg.api_key or "").strip() or None


@dataclass
class EmbeddingClient:
    """OpenAI 兼容 /v1/embeddings 客户端（标准库 urllib）。

    ollama 与 siliconflow 的请求/响应同构：POST {"model","input":[...]}，
    响应 {"data":[{"embedding":[...]}]}。失败一律抛 MemoryUnavailable
    （带原始原因），调用方降级即可。
    """

    base_url: str
    model: str
    api_key: str | None = None
    timeout: int = 30
    batch_size: int = 32   # 一次请求最多塞多少条；超了自动分批

    def _url(self) -> str:
        base = self.base_url.rstrip("/")
        return base + ("/embeddings" if base.endswith("/v1") else "/v1/embeddings")

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch_size):
            out.extend(self._one(texts[i:i + self.batch_size]))
        return out

    def _one(self, chunk: list[str]) -> list[list[float]]:
        payload = {"model": self.model, "input": list(chunk)}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(self._url(), data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:  # noqa: BLE001 - 读错误体失败不掩盖原始错误
                detail = ""
            raise MemoryUnavailable(
                f"embedding 服务返回 HTTP {exc.code}：{detail or exc.reason}"
                f"（端点 {self._url()}，模型 {self.model}）") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MemoryUnavailable(
                f"无法连接 embedding 服务 {self._url()}：{exc}"
                "（ollama 后端请先 ollama serve 并 ollama pull bge-m3）") from exc
        try:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise MemoryUnavailable("embedding 服务返回的不是合法 JSON") from exc
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list) or len(rows) != len(chunk):
            raise MemoryUnavailable(
                f"embedding 响应形状不对：期望 {len(chunk)} 条，实际 "
                f"{len(rows) if isinstance(rows, list) else '?'} 条")
        vecs: list[list[float]] = []
        for row in rows:
            vec = row.get("embedding") if isinstance(row, dict) else None
            if not isinstance(vec, list) or not vec:
                raise MemoryUnavailable("embedding 响应里有空向量")
            vecs.append([float(x) for x in vec])
        return vecs

    def probe(self) -> dict:
        """连通性测试：返回模型/维度/耗时；失败抛 MemoryUnavailable。"""
        t0 = time.monotonic()
        vecs = self.embed(["连通性测试"])
        ms = int((time.monotonic() - t0) * 1000)
        return {"base_url": self.base_url, "model": self.model,
                "dims": len(vecs[0]), "latency_ms": ms}


def _pack(vec: list[float]) -> bytes:
    return array.array("f", vec).tobytes()


def _unpack(blob: bytes) -> list[float]:
    a = array.array("f")
    a.frombytes(blob)
    return a.tolist()


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return -1.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return -1.0
    return dot / (na ** 0.5 * nb ** 0.5)


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


class VectorStore:
    """SQLite 向量库：docs(id, kind, session, ts, text, text_hash, meta_json, vec)。

    线程安全：智能体循环线程与网页线程都可能碰它，所有语句过同一把锁；
    connection 用 check_same_thread=False。
    降级约定：client 为 None（或后端不可用）时 remember 返回未存储原因、
    search 返回空列表——调用方不需要 try/except 也能安全使用。
    """

    def __init__(self, path: Path, client: EmbeddingClient | None = None, *,
                 fallback_client: EmbeddingClient | None = None,
                 top_k: int = 3, snippet_chars: int = 500) -> None:
        self.path = Path(path)
        self.client = client
        # v6.0.1：远程后端余额不足/key 失效时自动落到本地 ollama——
        # "embedding 不用用户选"，能查历史的模型永远准备着。
        self._fallback = fallback_client
        self.top_k = max(1, int(top_k))
        self.snippet_chars = max(80, int(snippet_chars))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS docs ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " kind TEXT NOT NULL, session TEXT NOT NULL DEFAULT '',"
                " ts TEXT NOT NULL, text TEXT NOT NULL,"
                " text_hash TEXT NOT NULL, meta_json TEXT NOT NULL DEFAULT '{}',"
                " vec BLOB)")
            self._db.execute("CREATE INDEX IF NOT EXISTS idx_docs_hash ON docs(text_hash)")
            self._db.execute("CREATE INDEX IF NOT EXISTS idx_docs_kind ON docs(kind)")
            self._db.commit()

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def _embed(self, texts: list[str]) -> list[list[float]]:
        """embedding 调用：首选端点失败时自动换本地 ollama 重试一次。

        失败切换是"永久"的（本会话内不再打远程），避免每条记录都付一次
        HTTP 失败延迟；换过去后维度可能不同，检索端按维度过滤。
        """
        if self.client is None:
            raise MemoryUnavailable("记忆层未启用（backend=off 或端点不可用）")
        try:
            return self.client.embed(texts)
        except MemoryUnavailable:
            fb = self._fallback
            if fb is None or fb is self.client:
                raise
            self.client, self._fallback = fb, None
            return fb.embed(texts)

    def close(self) -> None:
        with self._lock:
            try:
                self._db.close()
            except sqlite3.Error:
                pass

    # -- 写入 ---------------------------------------------------------------

    def remember(self, text: str, *, kind: str = "note", session: str = "",
                 meta: dict | None = None) -> dict:
        """存一条文本（自动 embedding + 哈希去重）；返回存储结果说明。"""
        return self.remember_many([text], kind=kind, session=session,
                                  meta=meta if meta is not None else {})["items"][0]

    def remember_many(self, texts: list[str], *, kind: str = "note",
                      session: str = "", meta: dict | None = None) -> dict:
        """批量存（一次 embedding 请求）；逐条返回 {"stored": bool, ...}。

        装配规则：每个输入位置必然得到一条结果——查重命中 → duplicate 占位；
        新文本 → embedding 后入库。

        v6.1.0 起：**文本永不丢**。embedding 不可用（client=None 或端点失败）
        时仍然把文字存进库（vec 为空），关键词召回照样能命中；语义检索会
        跳过这些无向量行。这样"embedding 无效就不用"也能保住记忆效果。
        """
        # 1) 哈希查重（同文本只存一份：模型复读同一文件很常见）
        with self._lock:
            dup: dict[int, dict] = {}
            for i, t in enumerate(texts):
                row = self._db.execute(
                    "SELECT id FROM docs WHERE text_hash=? LIMIT 1",
                    (_text_hash(t),)).fetchone()
                if row is not None:
                    dup[i] = {"text": t[:80], "stored": False,
                              "reason": "duplicate", "id": row[0]}
        fresh = [(i, t) for i, t in enumerate(texts) if i not in dup]
        slots: dict[int, dict] = dict(dup)

        # 2) 新文本批量 embedding（失败也照样存文本，只是没有向量）
        if fresh:
            vecs: list[list[float]] | None = None
            embed_note = ""
            if self.client is not None:
                try:
                    vecs = self._embed([t for _, t in fresh])
                except MemoryUnavailable as exc:
                    embed_note = f"embed-failed: {exc}"
            else:
                embed_note = "text-only: 记忆层未启用（backend=off 或端点不可用）"
            ts = datetime.now().isoformat(timespec="seconds")
            meta_json = json.dumps(meta or {}, ensure_ascii=False)
            with self._lock:
                for n, (i, t) in enumerate(fresh):
                    stored = t[:_MAX_STORED_TEXT]
                    vec = vecs[n] if vecs is not None else []
                    cur = self._db.execute(
                        "INSERT INTO docs(kind, session, ts, text, text_hash,"
                        " meta_json, vec) VALUES (?,?,?,?,?,?,?)",
                        (kind, session, ts, stored, _text_hash(stored),
                         meta_json, _pack(vec) if vec else b""))
                    item = {"text": t[:80], "stored": True,
                            "id": cur.lastrowid, "dims": len(vec)}
                    if embed_note:
                        item["embedded"] = False
                        item["reason"] = embed_note
                    slots[i] = item
            with self._lock:
                self._db.commit()

        items = [slots[i] for i in range(len(texts))]
        return {"kind": kind,
                "stored_count": sum(1 for it in items if it.get("stored")),
                "items": items}

    # -- 检索 ---------------------------------------------------------------

    def search(self, query: str, *, k: int | None = None,
               kinds: list[str] | None = None) -> tuple[list[dict], str | None]:
        """语义检索，返回 (hits, reason)；reason 非 None 表示为何为空。"""
        if self.client is None:
            return [], "记忆层未启用（backend=off 或端点不可用）"
        try:
            qvec = self._embed([query])[0]
        except MemoryUnavailable as exc:
            return [], str(exc)
        k = max(1, int(k or self.top_k))
        with self._lock:
            if kinds:
                marks = ",".join("?" for _ in kinds)
                rows = self._db.execute(
                    f"SELECT id, kind, session, ts, text, meta_json, vec FROM docs "
                    f"WHERE kind IN ({marks}) ORDER BY id DESC LIMIT {_MAX_SCAN_ROWS}",
                    list(kinds)).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT id, kind, session, ts, text, meta_json, vec FROM docs "
                    f"ORDER BY id DESC LIMIT {_MAX_SCAN_ROWS}").fetchall()
        scored: list[tuple[float, dict]] = []
        for rid, kind, session, ts, text, meta_json, blob in rows:
            try:
                vec = _unpack(blob)
            except (ValueError, MemoryError):
                continue
            if len(vec) != len(qvec):
                # 换过 embedding 模型/维度（如 1024→1536）时旧向量不可比——
                # 跳过而不是硬算，否则点积会静默算出垃圾分数。
                continue
            score = _cosine(qvec, vec)
            meta = {}
            try:
                meta = json.loads(meta_json or "{}")
            except ValueError:
                pass
            head = text[:self.snippet_chars]
            if len(text) > self.snippet_chars:
                head += f"…（全文 {len(text)} 字符，id={rid}）"
            scored.append((score, {"id": rid, "score": round(score, 4),
                                   "kind": kind, "session": session, "ts": ts,
                                   "meta": meta, "text": head}))
        scored.sort(key=lambda p: p[0], reverse=True)
        return [h for _, h in scored[:k]], None

    def list_recent(self, *, kinds: list[str] | None = None,
                    limit: int = 50) -> tuple[list[dict], str | None]:
        """按时间倒序列出记录（不带分数）；reason 非 None 表示为何为空。

        历史算例页"不搜索只浏览"用：最近写入的排最前。
        """
        if self.client is None:
            return [], "记忆层未启用（backend=off 或端点不可用）"
        limit = max(1, min(int(limit), 200))
        with self._lock:
            if kinds:
                marks = ",".join("?" for _ in kinds)
                rows = self._db.execute(
                    f"SELECT id, kind, session, ts, text, meta_json FROM docs "
                    f"WHERE kind IN ({marks}) ORDER BY ts DESC, id DESC LIMIT {limit}",
                    list(kinds)).fetchall()
            else:
                rows = self._db.execute(
                    f"SELECT id, kind, session, ts, text, meta_json FROM docs "
                    f"ORDER BY ts DESC, id DESC LIMIT {limit}").fetchall()
        out: list[dict] = []
        for rid, kind, session, ts, text, meta_json in rows:
            meta = {}
            try:
                meta = json.loads(meta_json or "{}")
            except ValueError:
                pass
            head = text[:self.snippet_chars]
            if len(text) > self.snippet_chars:
                head += f"…（全文 {len(text)} 字符，id={rid}）"
            out.append({"id": rid, "score": None, "kind": kind,
                        "session": session, "ts": ts, "meta": meta,
                        "text": head})
        return out, None

    def recent_texts(self, *, kinds: list[str] | None = None,
                     limit: int = 200) -> list[dict]:
        """最近记录（全文，不依赖 embedding）。

        自动记忆（v6.1.0）用：即使 embedding 端点不可用，只要记忆库里
        有文字记录，就能做关键词召回。与 list_recent 的差别：后者要求
        client 在线、返回的是截断摘要。
        """
        limit = max(1, min(int(limit), 500))
        with self._lock:
            if kinds:
                marks = ",".join("?" for _ in kinds)
                rows = self._db.execute(
                    f"SELECT id, kind, session, ts, text, meta_json FROM docs "
                    f"WHERE kind IN ({marks}) ORDER BY ts DESC, id DESC "
                    f"LIMIT {limit}", list(kinds)).fetchall()
            else:
                rows = self._db.execute(
                    f"SELECT id, kind, session, ts, text, meta_json FROM docs "
                    f"ORDER BY ts DESC, id DESC LIMIT {limit}").fetchall()
        out: list[dict] = []
        for rid, kind, session, ts, text, meta_json in rows:
            meta = {}
            try:
                meta = json.loads(meta_json or "{}")
            except ValueError:
                pass
            out.append({"id": rid, "kind": kind, "session": session,
                        "ts": ts, "meta": meta, "text": text})
        return out

    def stats(self) -> dict:
        with self._lock:
            total = self._db.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
            vectors = self._db.execute(
                "SELECT COUNT(*) FROM docs WHERE length(vec) > 0").fetchone()[0]
            by_kind = dict(self._db.execute(
                "SELECT kind, COUNT(*) FROM docs GROUP BY kind").fetchall())
        return {"path": str(self.path), "total": total, "vectors": vectors,
                "by_kind": by_kind,
                "enabled": self.enabled, "model": self.client.model if self.client else None}

    def clear(self, kinds: list[str] | None = None) -> int:
        with self._lock:
            if kinds:
                marks = ",".join("?" for _ in kinds)
                cur = self._db.execute(f"DELETE FROM docs WHERE kind IN ({marks})", list(kinds))
            else:
                cur = self._db.execute("DELETE FROM docs")
            self._db.commit()
            return cur.rowcount


# ---------------------------------------------------------------------------
# 打开 / 缓存
# ---------------------------------------------------------------------------

_STORE_CACHE: dict[str, VectorStore] = {}


def default_store_path(root: Path | None = None) -> Path:
    """向量库默认位置：<root>/.memory/memory.sqlite3（root 默认项目根）。

    【为什么放项目根】记忆跟随这套工具走（历史算例也在项目根下）；
    目录已写入 .gitignore，不会被提交。
    """
    base = (root or ROOT).resolve()
    return base / ".memory" / "memory.sqlite3"


def _local_client(model: str = "bge-m3", timeout: int = 30) -> EmbeddingClient:
    return EmbeddingClient(DEFAULT_BASES["ollama"], model, timeout=timeout)


def open_store(cfg: MemoryConfig, *, path: Path | None = None,
               use_cache: bool = True) -> VectorStore:
    """按配置打开记忆库；embedding 端点解析失败时也返回库，但 client=None
    （所有操作优雅降级，reason 记在结果里）。

    v6.0.1：embedding 不再要求用户选后端——配置的后端（默认本地 ollama
    bge-m3）连不上时自动落到本地 ollama；本地也没有才真正关闭记忆层。
    """
    p = Path(path) if path else default_store_path()
    key = str(p)
    if use_cache and key in _STORE_CACHE:
        return _STORE_CACHE[key]
    backend = (cfg.backend or "").strip().lower()
    client: EmbeddingClient | None = None
    fallback: EmbeddingClient | None = None
    # 模型是后端实现细节：config 留空就按后端自动选（v6.0.1 起网页不再让用户选）
    model = (cfg.model or "").strip() or default_model(backend)
    if backend not in ("off", "none", ""):
        try:
            base, key_ = resolve_endpoint(cfg)
            client = EmbeddingClient(base_url=base, model=model, api_key=key_,
                                     timeout=cfg.timeout)
            if not base.rstrip("/").startswith(DEFAULT_BASES["ollama"].rstrip("/")):
                # 远程后端 + 本地兜底：远程 401/402/断网时无缝换本地
                fallback = _local_client(timeout=cfg.timeout)
        except MemoryUnavailable:
            if backend not in ("off", "none", ""):
                # 配置的后端解析失败（缺 key/没勾确认）：直接试本地
                try:
                    client = _local_client(timeout=cfg.timeout)
                except Exception:  # noqa: BLE001 - 构造失败就当不可用
                    client = None
    store = VectorStore(p, client, fallback_client=fallback, top_k=cfg.top_k)
    if use_cache:
        _STORE_CACHE[key] = store
    return store


# ---------------------------------------------------------------------------
# 历史算例索引（历史算例模块的地基）
# ---------------------------------------------------------------------------

def remember_task(store, text: str, *, dir: str, source: str = "",
                  name: str = "", label: str = "") -> dict | None:
    """把一次"用户提交的工作"（任务原话 + 产出目录）存进记忆库。

    【什么时候调】所有写盘成功之后：单文件/批量/层间平移/旋转走
        /api/write 与 /api/batch/write，智能体走 agent_service.write——
        每个调用点都知道用户的原话和落盘目录。
    【为什么吞掉所有异常】记忆层是锦上添花：库挂了/没启用/端点断了，
        都不能影响写盘本身。失败返回 None，成功返回 remember() 的结果。
    """
    if store is None or not text or not str(text).strip():
        return None
    # 全部转 str：调用点常直接传 Path（job.output / ws 目录），sqlite/json
    # 都绑不了 WindowsPath——存库前统一归一成字符串。
    meta = {"dir": str(dir) if dir else "",
            "source": str(source) if source else "",
            "name": str(name) if name else "",
            "label": str(label) if label else ""}
    try:
        return store.remember(f"任务：{text}", kind="task", session="write",
                              meta={k: v for k, v in meta.items() if v})
    except Exception:  # noqa: BLE001 - 见上：记忆层绝不拖垮写盘
        return None


def _case_text(case_dir: Path, rel: str) -> str | None:
    """把一个算例目录压成一段可检索文本；解析失败返回 None（跳过）。"""
    from .incar import incar_dict, parse_incar
    from .kpoints import parse_kpoints_text
    from .poscar import read_poscar
    poscar = case_dir / "POSCAR"
    if not poscar.exists():
        return None
    try:
        st = read_poscar(poscar)
    except Exception:  # noqa: BLE001 - 坏文件跳过，不让索引整体失败
        return None
    species = "/".join(f"{s}{c}" for s, c in zip(st.species, st.counts))
    parts = [f"算例 {case_dir.name}（{rel}）",
             f"构成 {species}，共 {st.natoms} 个原子",
             f"晶格 a={st.lattice[0][0]:.3f} b={st.lattice[1][1]:.3f} c={st.lattice[2][2]:.3f} Å"]
    incar = case_dir / "INCAR"
    if incar.exists():
        try:
            keys = list(incar_dict(parse_incar(
                incar.read_text(encoding="utf-8-sig", errors="replace"))).keys())
            parts.append("INCAR 键：" + ",".join(keys[:20]))
        except Exception:  # noqa: BLE001
            pass
    kp = case_dir / "KPOINTS"
    if kp.exists():
        try:
            kpd = parse_kpoints_text(
                kp.read_text(encoding="utf-8-sig", errors="replace"),
                source=str(kp)).as_dict()
            mesh = kpd.get("mesh")
            parts.append(f"KPOINTS：mode={kpd.get('mode')}"
                         + (f" mesh={mesh}" if mesh else ""))
        except Exception:  # noqa: BLE001
            pass
    return "；".join(parts) + f"。目录：{case_dir}"


def index_runs(cfg: MemoryConfig, *, roots: list[Path] | None = None,
               limit: int | None = None,
               path: Path | None = None) -> dict:
    """扫描算例目录树，把每个含 POSCAR 的目录提一条摘要入向量库。

    默认扫 runs/ 与 batches/。同一目录内容没变时靠文本哈希去重，
    反复执行不会让库膨胀；算例内容变了会产生新条目（旧的留着，
    检索按相关度排序，meta.dir 可区分版本）。path 指定库文件位置
    （测试用它避开用户的真实记忆库）。
    """
    store = open_store(cfg, path=path, use_cache=path is None)
    scan_roots = roots or [ROOT / "runs", ROOT / "batches"]
    texts: list[str] = []
    metas: list[dict] = []
    skipped: list[str] = []
    for root in scan_roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for case in sorted(root.rglob("POSCAR")):
            d = case.parent
            rel = str(d.relative_to(ROOT)) if d.is_relative_to(ROOT) else str(d)
            text = _case_text(d, rel)
            if text is None:
                skipped.append(str(d))
                continue
            texts.append(text)
            metas.append({"dir": str(d), "name": d.name, "root": str(root)})
            if limit is not None and len(texts) >= int(limit):
                break
        if limit is not None and len(texts) >= int(limit):
            break
    stored = 0
    items: list[dict] = []
    # 逐目录一批（每批 ≤32 条 embedding）：保持可恢复的中断粒度
    for i in range(0, len(texts), 32):
        chunk_t = texts[i:i + 32]
        chunk_m = metas[i:i + 32]
        # 逐条 remember 以便每条带自己的 meta（批量接口共享 meta）
        for t, m in zip(chunk_t, chunk_m):
            r = store.remember(t, kind="case", session="index_runs", meta=m)
            if r.get("stored"):
                stored += 1
            items.append(r)
    return {"scanned": len(texts), "stored": stored,
            "embedded": sum(1 for it in items if it.get("embedded")),
            "skipped": skipped[:20], "skipped_total": len(skipped),
            "stats": store.stats(), "enabled": store.enabled, "items": items[:50]}


# ---------------------------------------------------------------------------
# CLI：python -m vasp_core.memory <index|search|stats|probe|clear>
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    from .config import load

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
    parser = argparse.ArgumentParser(
        prog="vasp_core.memory",
        description="embedding 记忆层：历史算例与超长会话历史的向量库"
                    "（index/search/stats/probe/clear）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_index = sub.add_parser("index", help="扫描 runs/ 与 batches/ 建索引")
    p_index.add_argument("--limit", type=int, default=None, help="本次最多索引多少个算例")
    p_index.add_argument("--root", action="append", default=None,
                         help="额外扫描目录（可多次；默认 runs/ 与 batches/）")
    p_search = sub.add_parser("search", help="语义检索历史")
    p_search.add_argument("query")
    p_search.add_argument("-k", type=int, default=None, help="返回条数（默认配置 top_k）")
    p_search.add_argument("--kind", action="append", default=None,
                          help="限定类别（case/tool_result/session_summary，可多次）")
    sub.add_parser("stats", help="查看向量库统计")
    sub.add_parser("probe", help="测试 embedding 端点连通性")
    p_clear = sub.add_parser("clear", help="清空向量库（或指定类别）")
    p_clear.add_argument("--kind", action="append", default=None)
    args = parser.parse_args(argv)

    cfg = load().memory
    try:
        if args.cmd == "probe":
            base, key = resolve_endpoint(cfg)
            model = (cfg.model or "").strip() or default_model(cfg.backend)
            info = EmbeddingClient(base_url=base, model=model, api_key=key,
                                   timeout=cfg.timeout).probe()
            print(f"[OK] {info['base_url']} model={info['model']} "
                  f"dims={info['dims']} latency={info['latency_ms']}ms")
            return 0
        store = open_store(cfg)
        if args.cmd == "index":
            roots = [Path(r).expanduser() for r in (args.root or [])] or None
            rep = index_runs(cfg, roots=roots, limit=args.limit)
            print(f"[索引] 扫描 {rep['scanned']} 个算例，新存 {rep['stored']} 条；"
                  f"跳过（解析失败）{rep['skipped_total']} 个")
            st = rep["stats"]
            print(f"[库] {st['path']} 总条数 {st['total']} by_kind={st['by_kind']}")
            if not rep["enabled"]:
                print("[提示] 记忆后端不可用：本次没有真正入库（详见 [memory] 配置）")
            return 0
        if args.cmd == "search":
            hits, reason = store.search(args.query, k=args.k, kinds=args.kind)
            if reason:
                print(f"[空] {reason}")
                return 3
            if not hits:
                print("[空] 没有命中（库是空的？先跑 python -m vasp_core.memory index）")
                return 0
            for h in hits:
                print(f"[{h['score']:+.3f}] ({h['kind']} {h['ts']} {h['meta'].get('dir', '')})")
                print(f"       {h['text'][:160]}")
            return 0
        if args.cmd == "stats":
            st = store.stats()
            print(f"[库] {st['path']}")
            print(f"[统计] 总条数 {st['total']} by_kind={st['by_kind']} "
                  f"enabled={st['enabled']} model={st['model']}")
            return 0
        if args.cmd == "clear":
            n = store.clear(kinds=args.kind)
            print(f"[清空] 删除 {n} 条" + (f"（kind in {args.kind}）" if args.kind else ""))
            return 0
    except MemoryUnavailable as exc:
        print(f"[不可用] {exc}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
