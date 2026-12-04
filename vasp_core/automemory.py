"""自动记忆（v6.1.0）：会话开始前自动找出相关历史，注入 prompt。

对标 VASPilot 的做法：它用 CrewAI 的 ``memory=True``（STM / 实体 / LTM
三套 Chroma 记忆），每个 task 开始前由框架**自动**检索并注入相关片段，
模型完全不需要知道"记忆"存在。我们之前只有 ``search_history`` 工具，
要模型主动调用——本地 4B 模型几乎不会调，所以体感像没有记忆。

本模块提供同样的效果，但保持纯标准库：

1. **关键词召回（保底，不依赖 embedding）**：从任务描述里抽材料式
   （MoS2/BN/In2Se3）、INCAR 参数（IVDW=11）、算法名（optPBE）、路径、
   操作词（扩胞/旋转/真空），与记忆库里的任务记录/历史算例/会话结论
   做加权匹配。即使 Ollama 和云端都不可用，也能召回。
2. **语义补充（可选）**：embedding 在线时，把余弦相似度高的记录补进来
   （关键词没覆盖到的近义描述）。
3. **预算控制**：默认最多 3 条、总长 800 字符，注入到任务消息之后，
   不会把上下文又撑爆。

调用方（agent_service）把返回的 text 作为 seed 交给 run_agent，
即 ``【记忆】…`` 那条 user 消息。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

# 常被误当成化学式的词（POSCAR 会被 [A-Z][a-z]? 规则拼出来）
_STOPWORD_FORMULAS = {
    "POSCAR", "CONTCAR", "INCAR", "KPOINTS", "POTCAR", "VASP", "OUTCAR",
    "OSZICAR", "vasprun", "XML", "JSON", "API", "MP", "DFT", "PBE", "SCAN",
}

_FORMULA_RE = re.compile(r"\b(?:[A-Z][a-z]?\d*){2,}\b")
# 全大写双字母式（BN、BC…）要靠"两个都是元素符号"判定，
# 否则 MP/DFT/TS 这类缩写全会被当成材料。
_SINGLE_LETTER_ELEMENTS = set("BCNOFPSKVYIUW")
_PARAM_RE = re.compile(
    r"\b(IVDW|ENCUT|ISIF|EDIFFG?|SIGMA|ISMEAR|NELM|NSW|IBRION|POTIM|ISPIN|"
    r"KSPACING|LUSE_VDW|GGA|METAGGA|PARAM1|PARAM2|LASPH|AGGAC|BPARAM|"
    r"Zab_vdW)\b(?:\s*(?:=|调到|设为|设置成|改成|改为|为|到)\s*"
    r"([-+]?\d+(?:\.\d+)?))?")
_ALGO_RE = re.compile(
    r"\b(optPBE|optB88|optB86b|rev-vdW-DF2|vdW-DF2|vdW-DF|rVV10|SCAN|"
    r"D3|D4|D2|TS|MBD)\b", re.IGNORECASE)
_PATH_RE = re.compile(r"(?:runs|batches|materials|imports)[\\/][\w\-.\\/]*",
                      re.IGNORECASE)
_OP_WORDS = ("扩胞", "超胞", "旋转", "平移", "滑移", "真空", "赝势", "算法",
             "迭代", "批量", "吸附", "替换", "空位", "能带", "弛豫", "极化")

_WEIGHTS = {"formula": 3.0, "param": 2.0, "algo": 2.0, "path": 2.0,
            "op": 1.0}

_KIND_LABEL = {
    "task": "我提交的任务",
    "case": "历史算例",
    "session_summary": "此前的智能体会话",
    "note": "笔记",
}


def extract_keywords(text: str) -> list[str]:
    """从一句话里抽出可匹配的关键词（去重、保序）。"""
    if not text:
        return []
    out: list[str] = []

    def _add(tok: str) -> None:
        tok = tok.strip()
        if tok and tok not in out:
            out.append(tok)

    for m in _FORMULA_RE.finditer(text):
        tok = m.group(0)
        if tok in _STOPWORD_FORMULAS or len(tok) < 2:
            continue
        if any(c.islower() or c.isdigit() for c in tok):
            _add(tok)
        elif (len(tok) == 2 and tok[0] in _SINGLE_LETTER_ELEMENTS
              and tok[1] in _SINGLE_LETTER_ELEMENTS):
            # BN / BC 这类全大写双字母式：两个字母都得是元素符号，
            # 否则 MP/DFT/TS 这类缩写会被误当材料
            _add(tok)
    for m in _PARAM_RE.finditer(text):
        key = m.group(1).upper()
        val = m.group(2)
        _add(f"{key}={val}" if val else key)
    for m in _ALGO_RE.finditer(text):
        _add(m.group(1))
    for m in _PATH_RE.finditer(text):
        _add(m.group(0).replace("\\", "/").rstrip("/"))
    for word in _OP_WORDS:
        if word in text:
            _add(word)
    return out


def _weights_of(keyword: str) -> float:
    if "=" in keyword:
        return _WEIGHTS["param"]
    if keyword in _OP_WORDS:
        return _WEIGHTS["op"]
    if re.fullmatch(r"(?:[A-Z][a-z]?\d*){2,}", keyword):
        return _WEIGHTS["formula"]
    if "/" in keyword or "\\" in keyword:
        return _WEIGHTS["path"]
    return _WEIGHTS["algo"]


def _score(text: str, keywords: list[str]) -> float:
    if not text or not keywords:
        return 0.0
    score = 0.0
    for kw in keywords:
        if kw and kw in text:
            score += _weights_of(kw)
    return score


def _line(rec: dict, width: int = 200) -> str:
    label = _KIND_LABEL.get(rec.get("kind", ""), rec.get("kind", ""))
    text = re.sub(r"\s+", " ", rec.get("text", "")).strip()
    if len(text) > width:
        text = text[:width] + "…"
    ts = str(rec.get("ts", ""))[:10]
    return f"- [{label} {ts}] {text}"


def recall(store: Any, task: str, *, top_k: int = 3,
           limit_chars: int = 800, use_semantic: bool = True) -> dict:
    """挑出与 task 相关的历史记录，返回可直接注入的文本块。

    返回 ``{"text": str, "hits": [...], "keywords": [...], "reason": str}``。
    ``text`` 为空表示没有可用记忆（reason 说明原因）。
    """
    top_k = max(1, min(int(top_k), 8))
    limit_chars = max(200, min(int(limit_chars), 4000))
    if store is None:
        return {"text": "", "hits": [], "keywords": [], "reason": "记忆层关闭"}
    try:
        rows = store.recent_texts(kinds=["task", "case", "session_summary"],
                                  limit=300)
    except Exception as exc:  # noqa: BLE001 - 召回失败不能拖垮会话
        return {"text": "", "hits": [], "keywords": [],
                "reason": f"读取记忆库失败：{exc}"}
    if not rows:
        return {"text": "", "hits": [], "keywords": [],
                "reason": "记忆库还没有记录"}

    keywords = extract_keywords(task)
    scored: list[tuple[float, dict]] = []
    if keywords:
        for rec in rows:
            score = _score(rec["text"], keywords)
            # 新记录略加权：同样命中时优先最近的
            if score:
                scored.append((score + _recency_bonus(rec), rec))
    if not scored:
        # 没命中关键词：退化为"最近两条"，仍比没有强（例如"继续上次的"）
        for rec in rows[:2]:
            scored.append((0.1, rec))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    hits = [rec for _, rec in scored[:top_k]]

    # 可选语义补充：关键词没覆盖到时，靠 embedding 找近义描述
    if use_semantic and len(hits) < top_k:
        try:
            sem, _reason = store.search(task, k=top_k)
            seen_ids = {h["id"] for h in hits}
            for item in sem:
                if item["id"] in seen_ids or (item.get("score") or 0) < 0.35:
                    continue
                with_full = next((r for r in rows if r["id"] == item["id"]),
                                 None)
                if with_full is not None:
                    hits.append(with_full)
                if len(hits) >= top_k:
                    break
        except Exception:  # noqa: BLE001 - 语义通道坏了就走关键词
            pass

    lines: list[str] = []
    used = 0
    for rec in hits:
        line = _line(rec)
        if used + len(line) > limit_chars and lines:
            break
        lines.append(line)
        used += len(line) + 1
    if not lines:
        return {"text": "", "hits": [], "keywords": keywords,
                "reason": "没有相关记录"}
    text = ("【记忆】以下是记忆库里与你当前任务可能相关的历史（来自你以前"
            "提交的任务、历史算例或智能体会话）。它们可能不完整，只作参考；"
            "与当前任务无关就忽略，不要照搬：\n" + "\n".join(lines))
    return {"text": text, "hits": hits, "keywords": keywords,
            "reason": "ok"}


def _recency_bonus(rec: dict) -> float:
    try:
        ts = datetime.fromisoformat(str(rec.get("ts", "")))
    except ValueError:
        return 0.0
    days = max(0.0, (datetime.now() - ts).total_seconds() / 86400.0)
    return max(0.0, 1.0 - days / 30.0) * 0.5
