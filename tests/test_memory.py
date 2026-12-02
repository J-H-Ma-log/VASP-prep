#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""tests/test_memory.py —— v4.5.0 embedding 记忆层（memory.py）回归测试。

覆盖五类：
1. 隐私门（resolve_endpoint）：backend=off / 未知后端 / 远程未确认 / 远程无 key
   四条拒绝路径，以及本地端点与"确认+有 key"的放行路径；is_remote 的回环判定。
2. EmbeddingClient：URL 拼接（/v1 有无）、网络失败 → MemoryUnavailable（带行动
   指引）、响应形状错误 → MemoryUnavailable、成功路径（mock urlopen）。
3. VectorStore（FakeEmbedClient，不联网）：入库/检索往返、哈希去重、批量失败
   整批降级（不半存半丢）、client=None 全降级、stats/clear。
4. index_runs：runs/ 与 batches/ 各放一个算例 → kind=case 入库；重跑去重；
   坏 POSCAR 跳过不拖垮索引。
5. open_store：backend=off 时 enabled=False、检索返回空 + reason。

所有产物落在 tests/_tmp/memory_xxx（仓库内，结束即删）；全程不联网。
"""

from __future__ import annotations

import io
import json
import shutil
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _fixtures import Base, FakeEmbedClient  # noqa: E402
from vasp_core import memory as memory_mod  # noqa: E402
from vasp_core.config import MemoryConfig  # noqa: E402
from vasp_core.memory import (  # noqa: E402
    DEFAULT_BASES,
    EmbeddingClient,
    MemoryUnavailable,
    VectorStore,
    index_runs,
    is_remote,
    open_store,
    resolve_endpoint,
)


def _cfg(**kw) -> MemoryConfig:
    """一个本地 ollama 配置作为底稿，按用例覆盖字段。"""
    base = dict(backend="ollama", model="bge-m3", base_url="",
                api_key_env="SILICONFLOW_API_KEY", api_key="",
                confirm_remote=False, timeout=5, top_k=3)
    base.update(kw)
    return MemoryConfig(**base)


# ---------------------------------------------------------------------------
# 1. 隐私门
# ---------------------------------------------------------------------------

class PrivacyGateTests(unittest.TestCase):
    def test_off_rejected_with_hint(self) -> None:
        with self.assertRaises(MemoryUnavailable) as ctx:
            resolve_endpoint(_cfg(backend="off"))
        self.assertIn("backend='ollama'", str(ctx.exception))

    def test_unknown_backend_rejected(self) -> None:
        with self.assertRaises(MemoryUnavailable) as ctx:
            resolve_endpoint(_cfg(backend="pinecone"))
        self.assertIn("未知记忆后端", str(ctx.exception))

    def test_remote_without_confirm_rejected(self) -> None:
        base, key = DEFAULT_BASES["siliconflow"], None
        self.assertTrue(is_remote(base))
        with self.assertRaises(MemoryUnavailable) as ctx:
            resolve_endpoint(_cfg(backend="siliconflow", base_url=base))
        self.assertIn("confirm_remote", str(ctx.exception))

    def test_remote_without_key_rejected(self) -> None:
        base = DEFAULT_BASES["siliconflow"]
        with self.assertRaises(MemoryUnavailable) as ctx:
            resolve_endpoint(_cfg(backend="siliconflow", base_url=base,
                                  confirm_remote=True))
        self.assertIn("API key", str(ctx.exception))

    def test_remote_confirmed_with_key_allowed(self) -> None:
        base = DEFAULT_BASES["siliconflow"]
        got_base, got_key = resolve_endpoint(_cfg(
            backend="siliconflow", base_url=base, confirm_remote=True,
            api_key="sk-test"))
        self.assertEqual(got_base, base.rstrip("/"))
        self.assertEqual(got_key, "sk-test")

    def test_local_ollama_allowed_without_key(self) -> None:
        got_base, got_key = resolve_endpoint(_cfg())
        self.assertEqual(got_base, DEFAULT_BASES["ollama"])
        self.assertIsNone(got_key)

    def test_is_remote_loopback_variants(self) -> None:
        self.assertFalse(is_remote("http://127.0.0.1:11434/v1"))
        self.assertFalse(is_remote("http://localhost:8000"))
        self.assertFalse(is_remote("http://[::1]:11434"))
        self.assertTrue(is_remote("https://api.siliconflow.cn/v1"))
        self.assertTrue(is_remote("http://192.168.1.5:11434/v1"))
        self.assertTrue(is_remote("not a url"))          # 解析失败当远程（宁可多拦）
        self.assertTrue(is_remote(""))


# ---------------------------------------------------------------------------
# 2. EmbeddingClient（不联网：失败走真网络错误，成功走 mock）
# ---------------------------------------------------------------------------

class EmbeddingClientTests(unittest.TestCase):
    def test_url_building(self) -> None:
        self.assertEqual(
            EmbeddingClient("http://127.0.0.1:11434/v1", "bge-m3")._url(),
            "http://127.0.0.1:11434/v1/embeddings")
        self.assertEqual(
            EmbeddingClient("http://127.0.0.1:11434", "bge-m3")._url(),
            "http://127.0.0.1:11434/v1/embeddings")

    def test_unreachable_endpoint_raises_with_hint(self) -> None:
        # 127.0.0.1:1 几乎必然连接拒绝——真网络失败路径，不 mock
        client = EmbeddingClient("http://127.0.0.1:1/v1", "bge-m3", timeout=2)
        with self.assertRaises(MemoryUnavailable) as ctx:
            client.embed(["你好"])
        self.assertIn("无法连接", str(ctx.exception))
        self.assertIn("ollama", str(ctx.exception))

    def test_success_response_parsed(self) -> None:
        client = EmbeddingClient("http://127.0.0.1:11434/v1", "bge-m3")
        body = json.dumps({"data": [{"embedding": [0.1, 0.2]},
                                    {"embedding": [0.3, 0.4]}]}).encode()
        fake_resp = mock.MagicMock()
        fake_resp.read.return_value = body
        fake_resp.__enter__ = mock.MagicMock(return_value=fake_resp)
        fake_resp.__exit__ = mock.MagicMock(return_value=False)
        with mock.patch.object(memory_mod.urllib.request, "urlopen",
                               return_value=fake_resp) as mocked:
            vecs = client.embed(["甲", "乙"])
        self.assertEqual(vecs, [[0.1, 0.2], [0.3, 0.4]])
        req = mocked.call_args[0][0]
        self.assertEqual(req.full_url, "http://127.0.0.1:11434/v1/embeddings")
        self.assertEqual(json.loads(req.data.decode())["input"], ["甲", "乙"])

    def test_bad_shape_raises(self) -> None:
        client = EmbeddingClient("http://127.0.0.1:11434/v1", "bge-m3")
        body = json.dumps({"data": [{"embedding": [0.1]}]}).encode()  # 要 2 条给 1 条
        fake_resp = mock.MagicMock()
        fake_resp.read.return_value = body
        fake_resp.__enter__ = mock.MagicMock(return_value=fake_resp)
        fake_resp.__exit__ = mock.MagicMock(return_value=False)
        with mock.patch.object(memory_mod.urllib.request, "urlopen",
                               return_value=fake_resp):
            with self.assertRaises(MemoryUnavailable) as ctx:
                client.embed(["甲", "乙"])
        self.assertIn("形状不对", str(ctx.exception))

    def test_empty_input_short_circuit(self) -> None:
        self.assertEqual(EmbeddingClient("http://127.0.0.1:1", "m").embed([]), [])


# ---------------------------------------------------------------------------
# 3. VectorStore（FakeEmbedClient，不联网）
# ---------------------------------------------------------------------------

class VectorStoreTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.store = VectorStore(self.tmp / "mem.sqlite3", FakeEmbedClient())

    def test_remember_and_search_roundtrip(self) -> None:
        r = self.store.remember("把 MoS2 扩成 3x3x1 并加 15 A 真空",
                                kind="note", session="s1", meta={"tag": "x"})
        self.assertTrue(r["stored"])
        self.assertEqual(r["dims"], FakeEmbedClient.DIM)
        hits, reason = self.store.search("扩胞真空")
        self.assertIsNone(reason)
        self.assertTrue(hits)
        top = hits[0]
        self.assertEqual(top["kind"], "note")
        self.assertEqual(top["session"], "s1")
        self.assertEqual(top["meta"], {"tag": "x"})
        self.assertGreater(top["score"], 0.0)
        self.assertIn("MoS2", top["text"])

    def test_dedup_by_hash(self) -> None:
        text = "同一段文本只存一份"
        first = self.store.remember(text)
        again = self.store.remember(text)
        self.assertTrue(first["stored"])
        self.assertFalse(again["stored"])
        self.assertEqual(again["reason"], "duplicate")
        self.assertEqual(again["id"], first["id"])

    def test_batch_failure_marks_all_items(self) -> None:
        store = VectorStore(self.tmp / "mem2.sqlite3", FakeEmbedClient(fail=True))
        rep = store.remember_many(["a", "b", "c"], kind="tool_result")
        self.assertEqual(rep["stored_count"], 0)
        self.assertTrue(all(it["reason"].startswith("embed-failed") for it in rep["items"]))
        self.assertEqual(store.stats()["total"], 0)   # 不半存半丢

    def test_disabled_store_degrades(self) -> None:
        store = VectorStore(self.tmp / "mem3.sqlite3", None)
        r = store.remember("随便什么")
        self.assertFalse(r["stored"])
        self.assertIn("未启用", r["reason"])
        hits, reason = store.search("查询")
        self.assertEqual(hits, [])
        self.assertIn("未启用", reason)

    def test_kinds_filter(self) -> None:
        self.store.remember("算例文本", kind="case")
        self.store.remember("工具结果文本", kind="tool_result")
        hits, reason = self.store.search("文本", kinds=["tool_result"])
        self.assertIsNone(reason)
        self.assertEqual([h["kind"] for h in hits], ["tool_result"])

    def test_stats_and_clear(self) -> None:
        self.store.remember("甲", kind="case")
        self.store.remember("乙", kind="tool_result")
        st = self.store.stats()
        self.assertEqual(st["total"], 2)
        self.assertEqual(st["by_kind"], {"case": 1, "tool_result": 1})
        self.assertEqual(self.store.clear(kinds=["case"]), 1)
        self.assertEqual(self.store.stats()["total"], 1)
        self.assertEqual(self.store.clear(), 1)
        self.assertEqual(self.store.stats()["total"], 0)


# ---------------------------------------------------------------------------
# 6. remember_task —— "我提交的任务"写入钩子（v4.8.0）
# ---------------------------------------------------------------------------

class RememberTaskTests(Base):
    def _store(self) -> VectorStore:
        return VectorStore(self.tmp / "t.sqlite3", FakeEmbedClient())

    def test_stores_utterance_with_meta(self) -> None:
        store = self._store()
        r = memory_mod.remember_task(store, "扩成 3x3x1 加真空",
                                     dir=r"X:\runs\MoS2", source=r"X:\materials\MoS2",
                                     name="MoS2", label="recipe_write")
        self.assertIsNotNone(r)
        self.assertTrue(r["stored"])
        hits, reason = store.search("扩成 3x3x1 真空", kinds=["task"])
        self.assertIsNone(reason)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["kind"], "task")
        self.assertEqual(hits[0]["meta"]["dir"], r"X:\runs\MoS2")
        self.assertEqual(hits[0]["meta"]["label"], "recipe_write")
        self.assertIn("任务：扩成 3x3x1", hits[0]["text"])

    def test_none_store_and_blank_text_return_none(self) -> None:
        self.assertIsNone(memory_mod.remember_task(None, "任何", dir="d"))
        self.assertIsNone(memory_mod.remember_task(self._store(), "   ", dir="d"))

    def test_never_raises_even_if_store_blows_up(self) -> None:
        class Boom:
            def remember(self, *a, **kw):
                raise RuntimeError("库炸了")
        self.assertIsNone(
            memory_mod.remember_task(Boom(), "扩胞", dir=r"X:\runs\a"))


# ---------------------------------------------------------------------------
# 4. index_runs —— 历史算例索引
# ---------------------------------------------------------------------------

POSCAR_MINI = """MoS2 mini
1.0
  3.19 0 0
  1.6 2.76 0
  0 0 24.8
Mo S
1 2
Direct
  0.2 0.2 0.45
  0.5 0.5 0.51
  0.5 0.5 0.39
"""

INCAR_MINI = "ENCUT = 520\nIVDW = 11\n"


class IndexRunsTests(Base):
    def setUp(self) -> None:
        super().setUp()
        # index_runs 内部 open_store(cfg) 走模块级缓存（按库路径缓存）；
        # 不清缓存的话，前一个用例用真 ollama 端点建过的默认库会被复用，
        # "死端口必失败"的断言就不可靠了。
        memory_mod._STORE_CACHE.clear()
        self.addCleanup(memory_mod._STORE_CACHE.clear)

    def _fake_tree(self) -> None:
        (self.tmp / "runs" / "MoS2-3x1").mkdir(parents=True)
        (self.tmp / "runs" / "MoS2-3x1" / "POSCAR").write_text(
            POSCAR_MINI, encoding="utf-8")
        (self.tmp / "runs" / "MoS2-3x1" / "INCAR").write_text(
            INCAR_MINI, encoding="utf-8")
        (self.tmp / "batches" / "b1" / "MoS2-rot").mkdir(parents=True)
        (self.tmp / "batches" / "b1" / "MoS2-rot" / "POSCAR").write_text(
            POSCAR_MINI, encoding="utf-8")

    def test_index_and_dedup(self) -> None:
        self._fake_tree()
        store = VectorStore(self.tmp / "mem.sqlite3", FakeEmbedClient())
        # 扫描计数：index_runs 里 open_store(cfg) 对本地端点总会拿到真 client，
        # 本机没起 ollama → 每条 remember 都 embed-failed（stored=0），
        # 但扫描/跳过统计仍然可断言；入库与去重语义用 Fake client 重放验证。
        # 本机 ollama 可能在跑（11434 真 embedding 会成功）——断言"入库 0 条"
        # 必须不依赖它：base_url 指向必拒端口，embed 恒失败；
        # path 指向测试临时库，绝不碰用户的真实记忆库。
        rep = index_runs(_cfg(base_url="http://127.0.0.1:1/v1"),
                         roots=[self.tmp / "runs", self.tmp / "batches"],
                         limit=10, path=self.tmp / "idx.sqlite3")
        self.assertEqual(rep["scanned"], 2)
        self.assertEqual(rep["skipped_total"], 0)
        self.assertEqual(rep["stored"], 0)
        self.assertTrue(rep["items"])
        # 重放 _case_text 的摘要（与 index_runs 入库段同一条路径）
        from vasp_core.memory import _case_text
        texts = []
        for root in (self.tmp / "runs", self.tmp / "batches"):
            for poscar in sorted(root.rglob("POSCAR")):
                texts.append(_case_text(poscar.parent, "rel"))
        self.assertEqual(len(texts), 2)
        self.assertIn("Mo1/S2", texts[0])
        r1 = store.remember(texts[0], kind="case", session="index_runs")
        r2 = store.remember(texts[1], kind="case", session="index_runs")
        self.assertTrue(r1["stored"] and r2["stored"])
        again = store.remember(texts[0], kind="case", session="index_runs")
        self.assertEqual(again["reason"], "duplicate")
        hits, reason = store.search("MoS2 算例 构成")
        self.assertIsNone(reason)
        self.assertTrue(any("MoS2" in h["text"] for h in hits))

    def test_broken_poscar_skipped(self) -> None:
        bad = self.tmp / "runs" / "bad-case"
        bad.mkdir(parents=True)
        (bad / "POSCAR").write_text("这不是一个合法的 POSCAR", encoding="utf-8")
        rep = index_runs(_cfg(base_url="http://127.0.0.1:1/v1"),
                         roots=[self.tmp / "runs"], path=self.tmp / "idx2.sqlite3")
        self.assertEqual(rep["scanned"], 0)
        self.assertEqual(rep["skipped_total"], 1)


# ---------------------------------------------------------------------------
# 5. open_store —— 配置到库的装配
# ---------------------------------------------------------------------------

class OpenStoreTests(Base):
    def test_off_backend_gives_degraded_store(self) -> None:
        store = open_store(_cfg(backend="off"),
                           path=self.tmp / "m.sqlite3", use_cache=False)
        self.assertFalse(store.enabled)
        hits, reason = store.search("任何")
        self.assertEqual(hits, [])
        self.assertIn("未启用", reason)

    def test_local_backend_gives_real_client(self) -> None:
        store = open_store(_cfg(backend="ollama"),
                           path=self.tmp / "m2.sqlite3", use_cache=False)
        self.assertTrue(store.enabled)
        self.assertEqual(store.client.model, "bge-m3")


# ---------------------------------------------------------------------------
# 3b. list_recent —— 历史算例页"按时间浏览"
# ---------------------------------------------------------------------------

class ListRecentTests(Base):
    def _store(self) -> VectorStore:
        return VectorStore(self.tmp / "mem.sqlite3", FakeEmbedClient())

    def test_browse_newest_first_no_score(self) -> None:
        store = self._store()
        store.remember("算例甲", kind="case")
        store.remember("工具结果乙", kind="tool_result")
        items, reason = store.list_recent()
        self.assertIsNone(reason)
        self.assertEqual([i["kind"] for i in items], ["tool_result", "case"])
        self.assertTrue(all(i["score"] is None for i in items))
        # 文本进 snippet；meta 至少是空 dict
        self.assertEqual(items[0]["meta"], {})

    def test_kinds_filter(self) -> None:
        store = self._store()
        store.remember("甲", kind="case")
        store.remember("乙", kind="tool_result")
        store.remember("丙", kind="session_summary")
        items, reason = store.list_recent(kinds=["case", "session_summary"])
        self.assertIsNone(reason)
        self.assertEqual(sorted(i["kind"] for i in items),
                         ["case", "session_summary"])

    def test_degraded_store(self) -> None:
        store = VectorStore(self.tmp / "mem2.sqlite3", None)
        items, reason = store.list_recent()
        self.assertEqual(items, [])
        self.assertIn("未启用", reason)

    def test_limit(self) -> None:
        store = self._store()
        for i in range(5):
            store.remember(f"第 {i} 条")
        items, _ = store.list_recent(limit=3)
        self.assertEqual(len(items), 3)


if __name__ == "__main__":
    unittest.main()
