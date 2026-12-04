#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""tests/test_llm_messages.py —— 探活报错文案 + v6.0.1 key 直通回归。

用户在设置页选 DeepSeek 预设、key 没填真实值时看到的是
"HTTP 401（端点可能不是 OpenAI 兼容）"——这句话没法照着修。
现在 401/403/404 各有明确的行动指引。

v6.0.1 追加：probe/list_models 曾经完全不发 Authorization 头，云端端点
明明 key 正确也永远 401；以及 /models 列表滞后于服务端别名时误判离线。
"""

from __future__ import annotations

import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vasp_core import llm  # noqa: E402
from vasp_core.config import LlmConfig, load  # noqa: E402


def _http_error(code: int, body: bytes | None = None) -> urllib.error.HTTPError:
    fp = io.BytesIO(body) if body is not None else None
    return urllib.error.HTTPError("http://x", code, "msg", {}, fp)


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class HttpReasonTests(unittest.TestCase):
    def test_401_and_403_point_to_api_key(self) -> None:
        for code in (401, 403):
            msg = llm._http_reason(_http_error(code))
            self.assertIn(str(code), msg)
            self.assertIn("API key", msg)
            self.assertIn("Ollama", msg)   # 顺带说明本地端点不需要 key

    def test_404_points_to_base_url(self) -> None:
        msg = llm._http_reason(_http_error(404))
        self.assertIn("404", msg)
        self.assertIn("/v1", msg)

    def test_402_maps_to_balance_not_key(self) -> None:
        """402 容易被误当成 key/地址问题：必须点破"余额不足"。"""
        msg = llm._http_reason(_http_error(402))
        self.assertIn("402", msg)
        self.assertIn("余额", msg)
        self.assertNotIn("API key", msg)

    def test_other_codes_stay_generic(self) -> None:
        msg = llm._http_reason(_http_error(502))
        self.assertIn("502", msg)

    def test_probe_surfaces_reason(self) -> None:
        # probe() 的 HTTPError 分支现在走 _http_reason（不直接联网）
        cfg = load()
        cfg.llm = LlmConfig(enabled=True, base_url="https://fake.invalid/v1",
                            model="m")
        with mock.patch.object(llm, "_get_json",
                               side_effect=_http_error(401)):
            r = llm.probe(cfg)
        self.assertFalse(r.available)
        self.assertIn("API key", r.reason)

    def test_401_reason_carries_endpoint_message(self) -> None:
        """端点自己说的话要透出来：区分"key 无效"和"余额不足"。"""
        body = b'{"error":{"message":"Authentication Fails (no such user)"}}'
        msg = llm._http_reason(_http_error(401, body))
        self.assertIn("Authentication Fails", msg)


class ProbeAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        llm._ALIAS_CACHE.clear()   # 别名探测有 120s 缓存，用例之间互不影响

    def _cfg(self, key: str) -> object:
        cfg = load()
        cfg.llm = LlmConfig(enabled=True, base_url="https://api.deepseek.com/v1",
                            model="deepseek-chat", api_key=key)
        return cfg

    def test_probe_sends_bearer_header(self) -> None:
        """v6.0.1 核心回归：探活必须带 Authorization。"""
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["auth"] = req.get_header("Authorization")
            seen["url"] = req.full_url
            return _FakeResp({"data": [{"id": "deepseek-chat"}]})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            r = llm.probe(self._cfg("sk-abc"))
        self.assertTrue(r.available, r.reason)
        self.assertEqual(seen["auth"], "Bearer sk-abc")
        self.assertEqual(seen["url"], "https://api.deepseek.com/v1/models")

    def test_placeholder_key_not_sent(self) -> None:
        """本地 Ollama 的占位 key "ollama" 不该发给服务端。"""
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["auth"] = req.get_header("Authorization")
            return _FakeResp({"data": [{"id": "qwen3.5:4b"}]})

        cfg = load()
        cfg.llm = LlmConfig(enabled=True, base_url="http://127.0.0.1:11434/v1",
                            model="qwen3.5:4b", api_key="ollama")
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            llm.probe(cfg)
        self.assertIsNone(seen["auth"])

    def test_model_alias_accepted_when_list_lags(self) -> None:
        """/models 只列 deepseek-flash，但 deepseek-chat 请求成功 → 在线。"""
        cfg = self._cfg("sk-abc")
        with mock.patch.object(llm, "_get_json",
                               return_value={"data": [{"id": "deepseek-flash"}]}), \
             mock.patch.object(llm, "_post_json",
                               return_value={"choices": [{"index": 0}]}):
            r = llm.probe(cfg)
        self.assertTrue(r.available)
        self.assertIn("别名", r.reason)

    def test_model_alias_rejected_when_chat_fails(self) -> None:
        cfg = self._cfg("sk-abc")
        with mock.patch.object(llm, "_get_json",
                               return_value={"data": [{"id": "deepseek-flash"}]}), \
             mock.patch.object(llm, "_post_json", side_effect=OSError("boom")):
            r = llm.probe(cfg)
        self.assertFalse(r.available)
        self.assertIn("deepseek-chat", r.reason)


if __name__ == "__main__":
    unittest.main()
