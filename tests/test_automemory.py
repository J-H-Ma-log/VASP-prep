"""自动记忆（v6.1.0）测试：关键词召回、预算、降级、注入块。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from vasp_core import automemory  # noqa: E402
from vasp_core.automemory import extract_keywords, recall  # noqa: E402
from vasp_core.memory import VectorStore, _pack  # noqa: E402

from _fixtures import Base, FakeEmbedClient  # noqa: E402


def _store(tmp: Path, *, client=None) -> VectorStore:
    return VectorStore(tmp / "mem.sqlite3", client or FakeEmbedClient())


class KeywordTests(unittest.TestCase):
    def test_material_formulas(self) -> None:
        kws = extract_keywords("把 MoS2 和 BN 分别扩成 3x3x1")
        self.assertIn("MoS2", kws)
        self.assertIn("BN", kws)

    def test_param_with_value(self) -> None:
        kws = extract_keywords("IVDW 调到 11，ENCUT=500")
        self.assertIn("IVDW=11", kws)
        self.assertIn("ENCUT=500", kws)

    def test_param_without_value(self) -> None:
        self.assertIn("ISPIN", extract_keywords("打开 ISPIN"))

    def test_algorithms(self) -> None:
        kws = extract_keywords("用 optPBE、optB86b、vdW-DF2、SCAN 各做一个")
        for name in ("optPBE", "optB86b", "vdW-DF2", "SCAN"):
            self.assertIn(name, kws)

    def test_history_path(self) -> None:
        kws = extract_keywords("参考 runs\\MoS2-2\\POSCAR 的 INCAR")
        self.assertIn("runs/MoS2-2/POSCAR", kws)

    def test_op_words(self) -> None:
        kws = extract_keywords("扩胞后上层旋转 60 度，再加真空")
        for w in ("扩胞", "旋转", "真空"):
            self.assertIn(w, kws)

    def test_stopwords_ignored(self) -> None:
        kws = extract_keywords("读取 POSCAR 和 INCAR，然后写成 KPOINTS")
        self.assertNotIn("POSCAR", kws)
        self.assertNotIn("INCAR", kws)
        self.assertNotIn("KPOINTS", kws)

    def test_dedupe_and_order(self) -> None:
        kws = extract_keywords("MoS2 扩胞，MoS2 再扩胞")
        self.assertEqual(kws.count("MoS2"), 1)
        self.assertLess(kws.index("MoS2"), kws.index("扩胞"))

    def test_empty(self) -> None:
        self.assertEqual(extract_keywords(""), [])


class RecallTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.store = _store(self.tmp)
        self.store.remember(
            "任务：MoS2 双层扩 3x3x1，上层旋转 60°，IVDW=11 产出 runs/mos2-rotate",
            kind="task", meta={"dir": "runs/mos2-rotate"})
        self.store.remember("任务：BN 双层加真空 15 Å，POTCAR 用 PAW_PBE B/N",
                            kind="task", meta={"dir": "runs/bn-vac"})
        self.store.remember(
            "任务：In2Se3 单层做 optPBE 和 vdW-DF2 对比，ENCUT=500",
            kind="task", meta={"dir": "runs/in2se3-algo"})

    def test_hit_by_material(self) -> None:
        rec = recall(self.store, "再做一次 MoS2 的扩胞和旋转，这次用 IVDW=2",
                     use_semantic=False)
        self.assertEqual(rec["reason"], "ok")
        self.assertEqual(len(rec["hits"]), 1)
        self.assertIn("MoS2", rec["text"])
        self.assertIn("【记忆】", rec["text"])
        self.assertIn("我提交的任务", rec["text"])

    def test_formula_outranks_op_word(self) -> None:
        """命中的材料式权重 3.0，比只命中"旋转"的 1.0 更优先。"""
        rec = recall(self.store, "MoS2 旋转", use_semantic=False)
        self.assertEqual(rec["hits"][0]["text"][:2], "任务")
        self.assertIn("MoS2", rec["hits"][0]["text"])

    def test_top_k_limit(self) -> None:
        rec = recall(self.store, "任务", top_k=2, use_semantic=False)
        self.assertLessEqual(len(rec["hits"]), 2)

    def test_char_budget(self) -> None:
        rec = recall(self.store, "任务", top_k=3, limit_chars=200,
                     use_semantic=False)
        self.assertLessEqual(len(rec["text"]), 400)   # header 之外至少截断

    def test_no_match_falls_back_to_recent(self) -> None:
        rec = recall(self.store, "帮我把石墨烯也处理一下", use_semantic=False)
        self.assertEqual(rec["reason"], "ok")
        self.assertTrue(rec["hits"])          # 最近记录兜底，不是空

    def test_store_none(self) -> None:
        rec = recall(None, "MoS2", use_semantic=False)
        self.assertEqual(rec["text"], "")
        self.assertEqual(rec["reason"], "记忆层关闭")

    def test_empty_store(self) -> None:
        empty = VectorStore(self.tmp / "empty.sqlite3", FakeEmbedClient())
        rec = recall(empty, "MoS2", use_semantic=False)
        self.assertEqual(rec["text"], "")
        self.assertIn("没有记录", rec["reason"])

    def test_kinds_filter_excludes_notes(self) -> None:
        only_note = VectorStore(self.tmp / "note.sqlite3", FakeEmbedClient())
        only_note.remember("笔记：MoS2 的 POSCAR 有 6 个原子", kind="note")
        rec = recall(only_note, "MoS2", use_semantic=False)
        self.assertEqual(rec["text"], "")     # note 不参与自动召回
        self.assertIn("没有记录", rec["reason"])

    def test_text_only_store_still_recalls(self) -> None:
        """embedding 不可用、只有文字时，关键词召回照样工作。"""
        store = VectorStore(self.tmp / "text.sqlite3", None)
        store.remember("任务：MoS2 双层扩胞并旋转", kind="task")
        rec = recall(store, "继续 MoS2 的扩胞", use_semantic=False)
        self.assertEqual(rec["reason"], "ok")
        self.assertIn("MoS2", rec["text"])

    def test_semantic_failure_does_not_break(self) -> None:
        store = VectorStore(self.tmp / "fail.sqlite3",
                            FakeEmbedClient(fail=True))
        store.remember("任务：MoS2 扩胞", kind="task")
        rec = recall(store, "MoS2 扩胞", use_semantic=True)
        self.assertEqual(rec["reason"], "ok")
        self.assertIn("MoS2", rec["text"])

    def test_recency_bonus_prefers_newer(self) -> None:
        """同一关键词命中时，新记录（30 天内）排在旧记录前面。"""
        store = VectorStore(self.tmp / "rec.sqlite3", FakeEmbedClient())
        store.remember("任务：MoS2 真空层", kind="task")
        with store._lock:
            store._db.execute(
                "INSERT INTO docs(kind, session, ts, text, text_hash,"
                " meta_json, vec) VALUES (?,?,?,?,?,?,?)",
                ("task", "", "2020-01-01T00:00:00", "任务：MoS2 真空层（旧）",
                 "h-old", "{}", _pack([1.0] * FakeEmbedClient.DIM)))
            store._db.commit()
        rec = recall(store, "MoS2 真空层", use_semantic=False)
        self.assertNotIn("（旧）", rec["hits"][0]["text"])

    def test_keywords_reported(self) -> None:
        rec = recall(self.store, "再做一次 MoS2 的扩胞和旋转",
                     use_semantic=False)
        self.assertIn("MoS2", rec["keywords"])


class DegradeTests(Base):
    def test_text_only_remember(self) -> None:
        store = VectorStore(self.tmp / "t.sqlite3", None)
        r = store.remember("只有文字没有向量")
        self.assertTrue(r["stored"])
        self.assertFalse(r["embedded"])
        self.assertIn("text-only", r["reason"])
        self.assertEqual(store.stats()["vectors"], 0)

    def test_recent_texts_full_text(self) -> None:
        store = _store(self.tmp)
        long_text = "任务：" + "MoS2 扩胞 " * 40
        store.remember(long_text, kind="task")
        rows = store.recent_texts(kinds=["task"], limit=5)
        self.assertEqual(len(rows), 1)
        self.assertIn("MoS2", rows[0]["text"])
        self.assertGreater(len(rows[0]["text"]), 200)   # 全文，不是摘要

    def test_recent_texts_kinds_and_limit(self) -> None:
        store = _store(self.tmp)
        store.remember("a", kind="task")
        store.remember("b", kind="case")
        store.remember("c", kind="note")
        rows = store.recent_texts(kinds=["task", "case"], limit=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "case")     # 新的在前


class SeedTests(Base):
    def _cfg(self):
        from vasp_core.config import Config
        cfg = Config()
        cfg.agent.auto_memory = True
        cfg.agent.auto_memory_top_k = 3
        cfg.agent.auto_memory_chars = 800
        return cfg

    def test_seed_and_hint(self) -> None:
        from vasp_core.agent_service import _auto_memory_seed
        store = _store(self.tmp)
        store.remember("任务：MoS2 双层扩 3x3x1 并旋转 60°", kind="task")
        text, hint = _auto_memory_seed(store, "再做一次 MoS2 扩胞", self._cfg())
        self.assertIn("【记忆】", text)
        self.assertIn("MoS2", text)
        self.assertIn("已自动注入 1 条", hint)
        self.assertIn("MoS2", hint)

    def test_seed_disabled(self) -> None:
        from vasp_core.agent_service import _auto_memory_seed
        store = _store(self.tmp)
        store.remember("任务：MoS2 扩胞", kind="task")
        cfg = self._cfg()
        cfg.agent.auto_memory = False
        text, hint = _auto_memory_seed(store, "MoS2 扩胞", cfg)
        self.assertEqual((text, hint), ("", ""))

    def test_seed_silent_on_store_error(self) -> None:
        from vasp_core.agent_service import _auto_memory_seed

        class Broken:
            def recent_texts(self, **kw):
                raise OSError("库文件坏了")

        text, hint = _auto_memory_seed(Broken(), "MoS2", self._cfg())
        self.assertEqual((text, hint), ("", ""))


class CarryTests(unittest.TestCase):
    def test_carry_survives_compaction(self) -> None:
        from vasp_core.agent import _compact_messages

        messages = [{"role": "system", "content": "系统"}]
        for i in range(6):
            messages.append({"role": "user", "content": f"任务 {i}"})
            messages.append({"role": "assistant", "content": f"回答 {i}"})
            messages.append({"role": "user", "content": f"追问 {i}"})
        seed = "【记忆】以下是相关历史：\n- 任务：MoS2 扩胞"
        new, dropped, lines = _compact_messages(
            messages, task="任务", keep_recent=2, memory=None,
            session_id="s", carry=seed)
        self.assertGreater(dropped, 0)
        self.assertEqual(new[0]["role"], "system")
        self.assertTrue(any(seed in str(m.get("content")) for m in new))


if __name__ == "__main__":
    unittest.main()
