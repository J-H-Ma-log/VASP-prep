#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""tests/test_llm_messages.py —— v4.8.0 探活报错文案（llm._http_reason）回归。

用户在设置页选 DeepSeek 预设、key 没填真实值时看到的是
"HTTP 401（端点可能不是 OpenAI 兼容）"——这句话没法照着修。
现在 401/403/404 各有明确的行动指引。
"""

from __future__ import annotations

import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from vasp_core import llm  # noqa: E402
from vasp_core.config import LlmConfig, load  # noqa: E402


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://x", code, "msg", {}, None)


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


if __name__ == "__main__":
    unittest.main()
