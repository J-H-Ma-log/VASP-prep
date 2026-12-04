#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""agent.py —— OpenAI 兼容 /chat/completions 的 tool-calling 智能体循环。

它做什么
--------
把一个自然语言任务交给模型，模型可以调用 vasp_core.tools 里的 19 个工具
（读结构 / 读 INCAR / 读 KPOINTS / 读文件 / 提配方 / 校验 / 写算例 /
施加结构操作 / 编辑 INCAR / 编辑 KPOINTS / 整文替换 / 会话校验 / 落盘 /
核验结果 / 提交提示 / 检索记忆）。
循环完全用标准库 urllib 实现，不依赖 openai SDK，方便离线环境部署。

两种工作模式（v4.4.0）
----------------------
* tools（原生 function calling）：模型返回 tool_calls，协议标准；
* json（JSON 动作协议）：端点不支持 tools 时自动降级，模型每步只输出
  {"action": 名字, "args": {...}} 或 {"final": "答复"}。
  降级条件：首次带 tools 的请求收到 HTTP 4xx（本地小模型网关的常见表现）。

上下文预算与记忆（v4.5.0）
--------------------------
本地小模型的窗口小，且 Ollama 默认 num_ctx≈4096 从**头部**截断请求——
system 纪律和原任务最先被丢，模型就开始"忘记自己在干什么"。防线三层：
1. 压缩：每轮请求前估算体量，超过 context_chars（默认 8000 字符）就把
   旧历史压成一行摘要，原样保留 system + 任务重述 + 最近 keep_recent 轮；
2. 记忆：压缩丢掉的全文先存进 memory.py 的向量库（可 search_history 找回）；
3. 去重：同名同参数且状态未变的只读调用直接返回"与第 N 轮相同"的桩，
   杜绝复读机式 read_structure 刷爆上下文。

事件化循环
----------
run_agent() 是生成器，逐个产出事件（turn_start / model_text / tool_call /
tool_result / mode_fallback / notice / final），CLI 只取最终答复，网页把
事件流实时画成时间线——同一条循环，两种消费方式，绝不出现两套循环。

智能体模式（--source）
----------------------
传 --source 后先建 `.tmp_agent/<会话>/workspace/` 暂存工作区（源目录只读），
apply_ops / edit_incar / edit_kpoints / replace_file_text / validate_inputs /
commit_job 这些会话工具才可用；不传时这些工具会返回 no-session 拒绝，
配方流工具（propose_recipe → validate_recipe → write_inputs）不受影响。

安全边界
--------
* 只有 write_inputs / commit_job 真正写用户磁盘：需要 --yes-write 且参数
  confirm=true（两道闸）；apply_ops 等四个"暂存写"工具只改 .tmp_agent 副本。
* 本程序没有任何提交作业的代码路径；submit_hint 只返回命令文本。
* 模型不可达/返回格式错误时直接报错退出，**绝不伪造工具结果或最终答案**。
* 记忆层（embedding 后端）挂掉只降级：压缩照常、检索返回空——绝不拖垮循环。

退出码
------
0  完成（模型给出最终答复，且所有工具调用正常结束）
2  参数/配置问题，或超过 --max-turns 仍未结束
7  模型服务不可达 / HTTP 错误 / 响应不是 OpenAI 兼容格式

典型用法
--------
    set OPENAI_API_KEY=sk-...
    python -m vasp_core.agent "把 C:\\work\\cu\\POSCAR 扩成 2x2x2，ENCUT 600" \
        --base-url https://api.deepseek.com/v1 --model deepseek-chat

    # 只读演练（不写盘）：
    python -m vasp_core.agent --task-file task.txt --base-url ... --model ...
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from .config import load as config_load
from .errors import InputError, PrepError, StructureError
from .memory import VectorStore, open_store
from .tools import TOOLS, dispatch, tool_specs_openai
from .workspace import create as workspace_create

__all__ = ["AgentError", "main", "call_model", "run_once", "run_agent"]

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_MODEL = 7

SYSTEM_PROMPT = """你是 VASP 前处理助手，负责把用户的中文需求变成可复核的 VASP 算例输入。

严格遵守下面的工作顺序与边界：
1. 信息不足时先调用 workspace_status / read_structure / read_incar / read_file /
   read_kpoints 了解现状，不要猜测文件路径和文件内容。
2. 改结构的任务用 apply_ops 对暂存副本施加操作（op 名与配方一致，index 一律 1 基）；
   改 INCAR 用 edit_incar；改 KPOINTS 用 edit_kpoints；只有结构化工具确实做不到时
   才用 replace_file_text 整文替换并说明原因。所有编辑只发生在暂存副本上，
   源目录只读，没有任何工具能改源文件。
3. INCAR 的危险键（DFT+U/NELECT/泛函/电荷类）默认拒绝；确实需要时说明理由并传
   allow_dangerous=true，并在最终答复里明确提醒用户人工复核。
4. 修改完成后调用 validate_inputs 做交叉校验，把 issues 如实转述给用户；
   有 ERROR 必须先修复，不要 commit。
5. 只有用户明确同意后才能调用 commit_job（confirm=true），out_dir 必须是尚不存在的
   新目录；网页会话里写入由用户点按钮完成，此时不要调用 commit_job。
6. 配方流工具（propose_recipe / validate_recipe / write_inputs）仍然可用，适合
   "一句话生成整个算例"的场景；与暂存编辑路线不要在同一个任务里反复横跳。
7. verify_run 核验已有结果；submit_hint 只给出 --dry-run 命令文本，
   绝不自动提交作业，也不要声称已经提交。
8. 所有数值以工具结果为准；工具失败就如实说明失败原因，绝不编造结果或路径。
9. 同一个文件/路径不要反复读：需要更早的信息或找历史算例时用 search_history
   （语义检索记忆库，含本会话被压缩的历史与 runs/、batches/ 里的算例摘要）。

回复使用中文，简洁、分点，明确区分"文件里记录的 / 程序计算的 / 你的推断"。"""


JSON_ACTION_PROMPT = """你是 VASP 前处理智能体。每一步只输出一个 JSON 对象，不要输出任何其他文字：
调用工具：{"action": "<工具名>", "args": {<参数对象>}}
任务完成：{"final": "<给用户的中文答复>"}

可用工具：
{tools_brief}

纪律：先读后改（read_file / read_kpoints / read_structure）；改完必须 validate_inputs
并把结果转述给用户；commit_job 需要 confirm=true 且 out_dir 是不存在的新目录；
所有编辑只发生在暂存副本上，源目录只读；工具参数里的 index 一律 1 基；
绝不编造工具结果；危险键需要 allow_dangerous=true 并在 final 里提醒用户。"""


def _tools_brief() -> str:
    """把注册表压成"名字: 一句话"清单，塞进 JSON 动作协议的系统提示。"""
    lines = []
    for tool in TOOLS.values():
        desc = " ".join(tool["description"].split())
        if len(desc) > 120:
            desc = desc[:120] + "…"
        lines.append(f"- {tool['name']}: {desc}")
    return "\n".join(lines)


def _json_system_prompt() -> str:
    return JSON_ACTION_PROMPT.replace("{tools_brief}", _tools_brief())


class AgentError(Exception):
    """智能体循环的可预期失败：带退出码与中文原因，供 main 统一处理。"""

    def __init__(self, message: str, *, exit_code: int = EXIT_USAGE) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


class TraceWriter:
    """把每一步事件写成 JSONL（一行一个 JSON），同时负责终端打印。

    为什么单独一个类：终端展示要短（截断长文本），落盘要全（便于事后排查幻觉）；
    两件事放在一处，保证"看到的"和"存档的"来自同一次调用。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        # 每次启动覆盖旧 trace：一次会话一份记录，避免多次运行混在一起难以对照。
        self._fh = path.open("w", encoding="utf-8")
        self.run_index = 0

    def log(self, event: str, **data: Any) -> dict:
        record = {
            "ts": datetime.now().isoformat(timespec="milliseconds"),
            "run": self.run_index,
            "event": event,
            **data,
        }
        self._fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        self._fh.flush()
        return record

    def close(self) -> None:
        try:
            self._fh.close()
        except OSError:
            pass


def _preview(text: str, limit: int = 400) -> str:
    """终端预览：长文本截断，避免一次工具输出刷屏到看不见关键信息。"""
    text = (text or "").replace("\n", "\\n")
    return text if len(text) <= limit else text[:limit] + f"…(+{len(text) - limit} 字符)"


def _chat_url(base_url: str) -> str:
    """拼 /chat/completions；允许用户直接给完整 endpoint（本地网关常见）。"""
    base = base_url.rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def call_model(*, base_url: str, api_key: str | None, model: str,
               messages: list[dict], tools: list[dict], timeout: float) -> dict:
    """请求一次 chat/completions，返回 assistant message。

    做什么：标准库 urllib POST，检查 HTTP 状态、JSON 结构与 choices[0].message。
    为什么不用 openai SDK：任务要求仅标准库；而且失败时我们要拿到原始 HTTP 文本，
            SDK 的异常信息有时会吞掉服务端返回的具体错误。
    不这样做：把网络异常抛成 traceback，用户分不清"没网/密钥错/模型名错"。
    还有别的办法：requests/aiohttp（第三方依赖，离线环境可能装不上）。
    """
    url = _chat_url(base_url)
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "stream": False,
    }
    if tools:
        # 不带 tools 的请求是 JSON 动作协议模式：省略字段而不是传空数组，
        # 有些严格网关会把 "tools": [] 当成非法参数。
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:800]
        except Exception:  # noqa: BLE001 - 读错误体失败不应掩盖原始 HTTP 错误
            detail = ""
        raise AgentError(
            f"模型服务返回 HTTP {exc.code}：{detail or exc.reason}",
            exit_code=EXIT_MODEL,
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AgentError(
            f"无法连接模型服务 {url}：{exc}（检查 --base-url、网络与代理；不伪造结果）",
            exit_code=EXIT_MODEL,
        ) from exc

    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise AgentError("模型服务返回的不是合法 JSON（可能命中了错误的 URL）",
                         exit_code=EXIT_MODEL) from exc

    if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
        raise AgentError(f"模型响应缺少 choices：{_preview(str(data), 300)}", exit_code=EXIT_MODEL)
    choice = data["choices"][0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise AgentError("模型响应缺少 choices[0].message", exit_code=EXIT_MODEL)
    # 诊断信息（finish_reason 与思考字段）：本地思考模型（如 Ollama 的
    # qwen3 系）会把输出放进非标准的 reasoning 字段、content 留空——
    # 空响应报错时要用它区分"模型没说话"和"话在思考字段里"。
    message = dict(message)
    message["_finish_reason"] = choice.get("finish_reason")
    reasoning = message.get("reasoning") or message.get("reasoning_content")
    if reasoning:
        message["_reasoning"] = str(reasoning)
    return message


# 单条工具结果回放给模型的最大字符数：本地小模型上下文窗口小
# （Ollama 默认常见 4096），超长结果会被静默截断甚至挤掉系统提示。
_RESULT_MAX_CHARS = 6000
# 上下文总字符超过这个值就发一条 WARN（约 7.5k token）。
_CTX_WARN_CHARS = 30000


def _replayable(message: dict) -> dict:
    """只保留回放需要的标准字段：剥掉 _ 前缀诊断键与非标准扩展（reasoning）。

    为什么：把 reasoning/诊断键原样回放给端点，部分严格网关会当非法字段拒绝；
    标准 OpenAI 协议里 assistant 消息只需要 role/content/tool_calls。
    """
    out = {"role": message.get("role", "assistant"),
           "content": message.get("content") or ""}
    if message.get("tool_calls"):
        out["tool_calls"] = message["tool_calls"]
    return out


def _cap_result_json(result_json: str) -> str:
    """工具结果超长时截中间，保头尾；中间缺口明确标注，不伪造完整性。"""
    if len(result_json) <= _RESULT_MAX_CHARS:
        return result_json
    head, tail = 3600, 1800
    cut = len(result_json) - head - tail
    return (result_json[:head]
            + f"...[工具结果过长，已省略中间 {cut} 字符]..."
            + result_json[-tail:])


def _ctx_chars(messages: list[dict]) -> int:
    """粗估上下文体量（只算 content；tool_calls 参数一般不大）。"""
    return sum(len(str(m.get("content") or "")) for m in messages)


def _turn_boundary(messages: list[dict], keep_recent: int) -> int | None:
    """找压缩边界：返回保留尾段的起始下标；没什么可压时返回 None。

    一个 assistant 消息和它后面的所有 tool 结果是**不可拆的块**——只留半截
    会被 API 直接拒绝（tool 消息必须有前置 tool_calls）。所以边界必须落在
    assistant 块的开头：从尾部数 keep_recent 个 assistant 块，边界 =
    最先保留的那个 assistant 的下标。
    """
    idxs = [i for i, m in enumerate(messages) if m.get("role") == "assistant"]
    if len(idxs) <= max(1, keep_recent):
        return None
    return idxs[-max(1, keep_recent)]


def _compact_messages(messages: list[dict], *, task: str, keep_recent: int,
                      memory: Any, session_id: str,
                      carry: str | None = None) -> tuple[list[dict], int, list[str]]:
    """把预算外的旧历史压成一条"任务重述+历史摘要"消息，返回 (新消息表, 丢弃条数, 摘要行)。

    丢掉的工具结果全文先 remember 进记忆库（失败只降级，绝不抛）——
    窗口里有界的是摘要，无限的是外存；模型需要时用 search_history 找回。

    carry：压缩后仍要保留的注入块（v6.1.0 自动记忆/续会话语义）——它不在
    最近 keep_recent 轮里，不显式带回就被一起压掉了。
    """
    start = _turn_boundary(messages, keep_recent)
    if start is None:
        return messages, 0, []
    # tools 模式的 tool 消息只带 tool_call_id：先建 id→工具名 的映射再摘要
    call_names: dict[Any, str] = {}
    for m in messages[:start]:
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            call_names[tc.get("id")] = fn.get("name") or "?"
    lines: list[str] = []
    docs: list[str] = []
    for i, m in enumerate(messages[1:start], start=1):
        role = m.get("role")
        content = str(m.get("content") or "")
        if role == "assistant":
            names = [(tc.get("function") or {}).get("name") or "?"
                     for tc in (m.get("tool_calls") or [])]
            head = content.strip().replace("\n", " ")[:80]
            if names:
                lines.append(f"- 模型调用工具：{', '.join(names)}"
                             + (f"（说明：{head}）" if head else ""))
            elif head:
                lines.append(f"- 模型说：{head}")
        elif role == "tool":
            name = call_names.get(m.get("tool_call_id"), "?")
            lines.append(f"- 工具 {name} 返回：{content.strip()[:100]}")
            docs.append(content)
        elif role == "user":
            if content.startswith("【前情摘要】") or content.startswith("【任务重述】"):
                continue  # 上一轮压缩/续会话的载体，本条摘要已承载其信息
            head = content.strip().replace("\n", " ")[:80]
            if head:
                lines.append(f"- 注入消息：{head}")
    mem_note = ""
    if memory is not None and docs:
        try:
            r = memory.remember_many(docs, kind="tool_result", session=session_id,
                                     meta={"compact": True})
            mem_note = (f"（{r['stored_count']}/{len(docs)} 条全文已存入记忆库，"
                        "可用 search_history 检索）")
        except Exception as exc:  # noqa: BLE001 - 记忆层故障绝不拖垮压缩
            mem_note = f"（全文入库失败：{exc}）"
    summary = (f"【任务重述】原任务：{task}\n\n【历史摘要】以下是更早步骤的一行摘要"
               f"{mem_note}：\n" + "\n".join(lines[:40]))
    if len(lines) > 40:
        summary += f"\n…（共 {len(lines)} 条，只显示前 40 条）"
    new_messages = [messages[0], {"role": "user", "content": summary}]
    if carry:
        new_messages.append({"role": "user", "content": carry})
    new_messages += messages[start:]
    return new_messages, start - 1, lines


def _empty_diagnosis(base_url: str, messages: list[dict],
                     finish_reason: str | None, reasoning: str | None,
                     turn: int) -> str:
    """连续空响应停止时的完整诊断，帮用户自己定位 Ollama 侧问题。"""
    parts = [f"模型连续 3 次返回空响应（第 {turn} 轮请求，"
             f"n_messages={len(messages)}，约 {_ctx_chars(messages)} 字符）"]
    if finish_reason:
        parts.append(f"finish_reason={finish_reason}（length=输出长度被截断）")
    if reasoning:
        parts.append(f"思考字段 reasoning 非空（前 120 字：{reasoning[:120]}）——"
                     "思考模型把输出放在了 reasoning 里、content 为空")
    if "11434" in base_url or "ollama" in base_url.lower():
        parts.append("Ollama 提示：默认上下文窗口小，多轮工具结果容易被截断——"
                     "设 OLLAMA_CONTEXT_LENGTH=16384 重启 Ollama，或减少一次性读入的"
                     "结构/文件数量；qwen3 系思考模型也可换非思考变体")
    return "；".join(parts)


def _tool_error(name: str, code: str, message: str) -> dict:
    """构造与 dispatch 失败同构的结果，让模型看到的错误形状始终一致。"""
    return {"ok": False, "tool": name, "error": {"code": code, "message": message,
                                                 "field": None, "detail": None}}


def _extract_action(text: str) -> dict | None:
    """从模型文本里提取动作 JSON；不是合法对象就返回 None。

    容忍 ```json 围栏与前后闲话：截取第一个配平的大括号块再解析。
    为什么不做更激进的修复（补引号/去注释）：猜出来的 action 比失败更危险。
    """
    if not text:
        return None
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s).strip()
    if not s.startswith("{"):
        i = s.find("{")
        if i < 0:
            return None
        s = s[i:]
    depth = 0
    in_str = False
    esc = False
    for idx, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(s[:idx + 1])
                except ValueError:
                    return None
                return obj if isinstance(obj, dict) else None
    return None


def run_agent(*, base_url: str, api_key: str | None, model: str, task: str,
              max_turns: int, yes_write: bool, timeout: float,
              trace: TraceWriter | None = None, ctx: dict | None = None,
              run_label: int = 0, cancel_check: Any = None,
              context_chars: int = 8000, keep_recent: int = 6,
              memory: Any = None, seed_summary: str | None = None):
    """事件化智能体循环（生成器）：CLI 与网页共用同一条循环。

    产出事件（dict）：
      {"event": "turn_start", "turn": n, "mode": "tools"|"json"}
      {"event": "model_text", "turn": n, "text": ..., "tool_calls": [...]}
      {"event": "mode_fallback", "turn": n, "reason": ...}   # tools→json 降级
      {"event": "notice", "turn": n, "level": "warn", "message": ...}
      {"event": "tool_call", "turn": n, "id": ..., "name": ..., "args": {...}}
      {"event": "tool_result", "turn": n, "id": ..., "name": ..., "ok": ...,
       "result": ..., "error": ...}
      {"event": "final", "text": ...}                        # 收尾
    失败抛 AgentError。cancel_check 是无参函数，返回 True 表示用户要求停止。
    容错：模型空响应先提醒重试（连续 3 次带完整诊断停止）；单条工具结果
    超过 6000 字符截中间保留头尾；上下文超过 context_chars 压缩历史
    （全文进记忆库，可用 search_history 检索）；同名同参数且状态未变的
    只读工具调用直接返回"与第 N 轮相同"的桩。
    memory 是 memory.VectorStore（可为 None=关闭）；seed_summary 用于续会话
    （把上一阶段的结论作为前情注入，避免模型重复已完成的步骤）。
    """
    if not 1 <= max_turns <= 50:
        raise AgentError("max_turns 必须在 1–50 之间")
    if context_chars < 1000:
        raise AgentError("context_chars 至少 1000（太小会每轮都在压缩）")
    if not 2 <= keep_recent <= 20:
        raise AgentError("keep_recent 必须在 2–20 之间")

    # 工作区路径感知（v4.5.0）：system prompt 明确告知暂存区位置与纪律，
    # 防止模型迷路去读 runs/、batches/ 里的旧文件（v4.4.x 实测故障）。
    sys_text = SYSTEM_PROMPT
    ws = (ctx or {}).get("workspace")
    if ws is not None:
        sys_text += (
            f"\n\n【本次会话】暂存工作区：{ws.dir}\n"
            f"你的所有修改都在这个目录（POSCAR/INCAR/KPOINTS 副本）；"
            f"源目录 {ws.source} 从头到尾只读。\n"
            "要了解你改过的文件的当前状态，用 workspace_status / read_file / "
            "read_structure（暂存 POSCAR 的绝对路径就是上面的目录）；"
            "不要去读 runs/、batches/ 或源目录里的旧文件来了解改动——"
            "那是历史算例，与本会话无关。")

    messages: list[dict] = [
        {"role": "system", "content": sys_text},
        {"role": "user", "content": task},
    ]
    if seed_summary:
        messages.append({"role": "user", "content":
                         f"【前情摘要】此前阶段已完成：\n{seed_summary}\n"
                         "请接着完成本次要求，不要重复已完成的步骤。"})
    session_id = str((ctx or {}).get("session_id", ""))
    tool_specs = tool_specs_openai()
    mode = "tools"
    json_failures = 0
    empty_strikes = 0
    ctx_warned = False
    # 去重账本：key = 工具名|参数|状态纪元。暂存写成功会推进纪元，
    # 之后的"同参数读"会真正重跑（状态变了结果才会变）。
    seen: dict[str, tuple[int, Any]] = {}
    epoch = 0

    def _stopped() -> bool:
        try:
            return bool(cancel_check()) if cancel_check is not None else False
        except Exception:  # noqa: BLE001 - 取消钩子坏了不能拖垮主循环
            return False

    def _remember_final(text: str) -> None:
        """把"任务+最终答复"存进记忆库（跨会话检索用）；失败静默降级。"""
        if memory is None:
            return
        try:
            memory.remember(f"任务：{task}\n最终答复：{text}",
                            kind="session_summary", session=session_id,
                            meta={"task": task[:200]})
        except Exception:  # noqa: BLE001
            pass

    for turn in range(1, max_turns + 1):
        if _stopped():
            raise AgentError("已按用户要求停止", exit_code=EXIT_USAGE)
        # 上下文预算（v4.5.0）：超过就压缩——丢旧工具结果全文（先入记忆库），
        # 保 system + 任务重述 + 最近 keep_recent 轮。放在请求前，
        # 保证每轮发出去的体量有界，本地小模型不再被"从头部截断"。
        if _ctx_chars(messages) > context_chars:
            messages, dropped, _lines = _compact_messages(
                messages, task=task, keep_recent=keep_recent,
                memory=memory, session_id=session_id, carry=seed_summary)
            if dropped:
                note = (f"上下文超过预算 {context_chars} 字符：已把 {dropped} 条"
                        "更早的历史压缩成摘要，最近几轮原样保留")
                if memory is not None:
                    note += "；被压缩的全文已存入记忆库，需要时用 search_history 检索"
                else:
                    note += "（记忆层未启用，丢弃的全文不保留）"
                print(f"[run {run_label}][ctx] {note}", flush=True)
                yield {"event": "notice", "turn": turn, "level": "warn",
                       "message": note}
        if trace:
            trace.log("request", turn=turn, url=_chat_url(base_url), model=model,
                      n_messages=len(messages), mode=mode,
                      ctx_chars=_ctx_chars(messages))
        print(f"[run {run_label}][turn {turn}] -> 请求模型"
              f"（messages={len(messages)}，mode={mode}，"
              f"ctx≈{_ctx_chars(messages)} 字符）", flush=True)
        yield {"event": "turn_start", "turn": turn, "mode": mode}

        try:
            message = call_model(base_url=base_url, api_key=api_key, model=model,
                                 messages=messages,
                                 tools=None if mode == "json" else tool_specs,
                                 timeout=timeout)
        except AgentError as exc:
            # HTTP 4xx 且还没降级过：端点多半不支持 function calling，
            # 切 JSON 动作协议重试一次；再失败就把原始错误抛出去。
            if (mode == "tools" and exc.exit_code == EXIT_MODEL
                    and "HTTP" in exc.message):
                mode = "json"
                messages[0]["content"] = _json_system_prompt()
                reason = f"端点不支持 tools（{exc.message[:140]}），已切换 JSON 动作协议"
                print(f"[run {run_label}][mode] {reason}", flush=True)
                yield {"event": "mode_fallback", "turn": turn, "reason": reason}
                message = call_model(base_url=base_url, api_key=api_key, model=model,
                                     messages=messages, tools=None, timeout=timeout)
            else:
                raise

        content = message.get("content") or ""
        tool_calls = message.get("tool_calls") or []
        finish_reason = message.get("_finish_reason")
        reasoning = message.get("_reasoning")
        if content.strip() or tool_calls:
            empty_strikes = 0
        call_briefs = [{"id": tc.get("id"),
                        "name": (tc.get("function") or {}).get("name"),
                        "arguments": (tc.get("function") or {}).get("arguments")}
                       for tc in tool_calls]
        if trace:
            trace.log("response", turn=turn, content=content,
                      finish_reason=finish_reason, has_reasoning=bool(reasoning),
                      tool_calls=[{"id": b["id"], "name": b["name"],
                                   "arguments": b["arguments"]} for b in call_briefs])
        print(f"[run {run_label}][turn {turn}] <- 模型"
              f"（content={_preview(content, 120)!r}, tool_calls={len(tool_calls)}）", flush=True)
        yield {"event": "model_text", "turn": turn, "text": content,
               "tool_calls": call_briefs}

        if not ctx_warned and _ctx_chars(messages) > _CTX_WARN_CHARS:
            ctx_warned = True
            yield {"event": "notice", "turn": turn, "level": "warn",
                   "message": f"上下文已超过 {_CTX_WARN_CHARS} 字符，本地小模型可能因"
                              "窗口不足截断输入（Ollama 可设 OLLAMA_CONTEXT_LENGTH=16384 "
                              "重启生效；或减少一次性读入的文件/结构数量）"}

        pending: list[tuple[str, str, Any]] = []
        if tool_calls:
            for call in tool_calls:
                function = call.get("function") or {}
                pending.append((call.get("id") or f"call_{turn}_{len(messages)}",
                                function.get("name") or "",
                                function.get("arguments")))
        elif not content.strip():
            # 空响应（本地小模型/思考模型常见）：先温和提醒重试，
            # 连续 3 次再带完整诊断停止，不直接炸掉整个会话。
            empty_strikes += 1
            if empty_strikes > 2:
                raise AgentError(_empty_diagnosis(base_url, messages,
                                                  finish_reason, reasoning, turn),
                                 exit_code=EXIT_MODEL)
            hint = ("你的上一条回复是空的。请直接调用一个工具，或用一段话给出最终答复；"
                    "不要输出空内容。")
            if mode == "json":
                hint += ' 只输出 {"action": …, "args": …} 或 {"final": …}。'
            messages.append({"role": "user", "content": hint})
            yield {"event": "notice", "turn": turn, "level": "warn",
                   "message": f"模型返回空响应（第 {empty_strikes} 次），已提醒重试"
                              "（连续 3 次将停止并给出诊断）"}
            continue
        else:
            action = _extract_action(content)
            if mode == "tools" and action is None:
                # tools 模式下的普通最终答复
                _remember_final(content)
                yield {"event": "final", "text": content}
                return
            if action is None or ("action" not in action and "final" not in action):
                json_failures += 1
                if json_failures >= 2:
                    raise AgentError("模型连续 2 次没有输出合法的动作 JSON，已停止"
                                     "（换支持工具调用的模型，或检查端点日志）",
                                     exit_code=EXIT_MODEL)
                messages.append(_replayable(message))
                messages.append({"role": "user",
                                 "content": "你的上一条输出不是合法的动作 JSON。"
                                            "只输出 {\"action\": …, \"args\": …} 或 "
                                            "{\"final\": …}，不要有其他文字。"})
                yield {"event": "notice", "turn": turn, "level": "warn",
                       "message": "模型输出不是合法动作 JSON，已提醒重试（连续 2 次将停止）"}
                continue
            json_failures = 0
            if "final" in action:
                text = str(action.get("final") or "").strip()
                if not text:
                    raise AgentError("模型的 final 是空的", exit_code=EXIT_MODEL)
                _remember_final(text)
                yield {"event": "final", "text": text}
                return
            pending.append((f"json_{turn}", str(action.get("action") or ""),
                            action.get("args")))

        # 回放时剥掉诊断键与非标准字段（reasoning 等），只留 role/content/tool_calls；
        # tool 消息要用这里的 id 对应，不要重建字段。
        messages.append(_replayable(message))

        for call_id, name, raw_args in pending:
            if _stopped():
                raise AgentError("已按用户要求停止", exit_code=EXIT_USAGE)
            yield {"event": "tool_call", "turn": turn, "id": call_id,
                   "name": name, "args": raw_args}
            try:
                if isinstance(raw_args, dict):
                    args = raw_args
                else:
                    args = json.loads(raw_args or "{}")
                if not isinstance(args, dict):
                    raise ValueError("arguments 不是 JSON 对象")
            except (ValueError, TypeError) as exc:
                result = _tool_error(name, "invalid-arguments",
                                     f"工具参数不是合法 JSON 对象：{exc}")
                print(f"[run {run_label}][turn {turn}][tool] {name} 参数解析失败：{exc}",
                      flush=True)
            else:
                info = TOOLS.get(name)
                if (info is not None and info.get("mutating")
                        and not info.get("staging") and not yes_write):
                    # 这是智能体层的写盘闸：write_inputs/commit_job 这类真正
                    # 写用户磁盘的工具，即使模型自己写 confirm=true 也不能写；
                    # 暂存写（staging）不算——那只是改 .tmp_agent 的副本。
                    result = _tool_error(
                        name, "write-not-confirmed",
                        "该工具会写用户文件，但本次运行没有加 --yes-write；"
                        "请先向用户展示校验结果并等待确认"
                        "（网页会话里写入由用户点「写入」按钮完成）。")
                else:
                    result = dispatch(name, args, ctx)
                ok = bool(result.get("ok"))
                # 去重与状态纪元（v4.5.0）：只读工具同名同参数且状态未变 →
                # 直接回"与第 N 轮相同"的桩，杜绝复读机式读文件刷爆上下文；
                # 暂存写成功推进纪元，之后同参数的读会真正重跑（状态变了）。
                if ok and info is not None and not info.get("mutating"):
                    dk = (f"{name}|"
                          f"{json.dumps(args, ensure_ascii=False, sort_keys=True)}"
                          f"|{epoch}")
                    if dk in seen:
                        prev_turn, prev_res = seen[dk]
                        result = {"ok": True, "tool": name, "dedup": True,
                                  "note": (f"与第 {prev_turn} 轮的同名同参数调用结果"
                                           "完全相同（状态未变化）。如确需重读："
                                           "改变参数，或先用其它工具修改状态。"),
                                  "result_head": json.dumps(prev_res,
                                                            ensure_ascii=False)[:400]}
                    else:
                        seen[dk] = (turn, result.get("result"))
                if ok and info is not None and info.get("mutating") and info.get("staging"):
                    epoch += 1
                if trace:
                    trace.log("tool_result", turn=turn, tool=name, ok=ok,
                              mutating=bool((info or {}).get("mutating")),
                              error=result.get("error"),
                              result=result.get("result"))
                print(f"[run {run_label}][turn {turn}][tool] {name} -> "
                      f"{'ok' if ok else 'rejected:' + str((result.get('error') or {}).get('code'))}",
                      flush=True)

            result_json = _cap_result_json(json.dumps(result, ensure_ascii=False))
            if mode == "tools" and any(b["id"] == call_id for b in call_briefs):
                messages.append({"role": "tool", "tool_call_id": call_id,
                                 "content": result_json})
            else:
                messages.append({"role": "user",
                                 "content": f"工具 {name} 返回：\n{result_json}"})
            yield {"event": "tool_result", "turn": turn, "id": call_id,
                   "name": name, "ok": bool(result.get("ok")),
                   "result": result.get("result"), "error": result.get("error"),
                   "dedup": bool(result.get("dedup")),
                   "note": result.get("note")}

    raise AgentError(f"超过 --max-turns={max_turns} 仍未得到最终答复（已停止，避免无限循环）")


def run_once(*, base_url: str, api_key: str | None, model: str, task: str,
             max_turns: int, yes_write: bool, timeout: float, trace: TraceWriter,
             ctx: dict | None = None, run_label: int | None = None,
             cancel_check: Any = None, context_chars: int = 8000,
             keep_recent: int = 6, memory: VectorStore | None = None,
             seed_summary: str | None = None) -> str:
    """跑完一次完整对话，返回模型最终文本；失败抛 AgentError。

    CLI 兼容入口：消费 run_agent 的事件流只取 final。网页用 run_agent
    直接拿事件流画时间线，不走这里。
    """
    label = trace.run_index if run_label is None else run_label
    final = None
    for ev in run_agent(base_url=base_url, api_key=api_key, model=model,
                        task=task, max_turns=max_turns, yes_write=yes_write,
                        timeout=timeout, trace=trace, ctx=ctx,
                        run_label=label, cancel_check=cancel_check,
                        context_chars=context_chars, keep_recent=keep_recent,
                        memory=memory, seed_summary=seed_summary):
        if ev.get("event") == "final":
            final = ev.get("text")
    if final is None:
        raise AgentError("循环结束却没有得到最终答复（内部错误）", exit_code=EXIT_MODEL)
    return final


def build_parser() -> argparse.ArgumentParser:
    """命令行参数。默认值尽量从环境变量取，便于在 CI/本地复用。"""
    parser = argparse.ArgumentParser(
        prog="vasp_core.agent",
        description="用 OpenAI 兼容接口驱动 VASP 前处理工具（只读工具 + 确认后写盘）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "例子：\n"
            "  python -m vasp_core.agent \"把 POSCAR 扩成 2x2x2，ENCUT 600\" \\\n"
            "      --base-url https://api.deepseek.com/v1 --model deepseek-chat\n"
            "  python -m vasp_core.agent --task-file task.txt --base-url ... --model ... --yes-write\n"
        ),
    )
    parser.add_argument("task", nargs="?", default=None, help="自然语言任务（也可用 --task-file）")
    parser.add_argument("--task-file", default=None, help="从文件读取任务文本")
    parser.add_argument("--base-url", default=os.environ.get("OPENAI_BASE_URL", ""),
                        help="OpenAI 兼容 base URL（默认取 OPENAI_BASE_URL）")
    parser.add_argument("--model", default=os.environ.get("OPENAI_MODEL", ""),
                        help="模型名（默认取 OPENAI_MODEL）")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY",
                        help="保存 API key 的环境变量名；传空字符串表示不鉴权（默认 OPENAI_API_KEY）")
    parser.add_argument("--max-turns", type=int, default=12,
                        help="最大模型轮数，1–50（默认 12）")
    parser.add_argument("--yes-write", action="store_true",
                        help="允许 mutating 工具（write_inputs/commit_job）；不加时写盘工具一律被拒")
    parser.add_argument("--source", default=None,
                        help="智能体模式：源目录（建暂存工作区，启用 apply_ops/edit_* 等"
                             "会话工具；源目录本身只读，最终落盘仍需确认）")
    parser.add_argument("--runs", type=int, default=1,
                        help="连续跑几次完整任务（1–10，默认 1；用于观察稳定性，首次失败即停）")
    parser.add_argument("--timeout", type=float, default=60.0,
                        help="单次 HTTP 请求超时秒数（默认 60）")
    parser.add_argument("--context-chars", type=int, default=None,
                        help="上下文预算（字符），超过压缩历史；默认取 [agent].context_chars")
    parser.add_argument("--keep-recent", type=int, default=None,
                        help="压缩时原样保留最近几个 assistant 轮；默认取 [agent].keep_recent")
    parser.add_argument("--no-memory", action="store_true",
                        help="关闭记忆层（默认按 [memory] 配置；backend=off 时本来就关）")
    parser.add_argument("--trace", default="agent_trace.jsonl",
                        help="trace JSONL 输出路径（默认当前目录 agent_trace.jsonl）")
    return parser


def main(argv: list[str] | None = None) -> int:
    """入口：校验配置 → 连跑 --runs 次 → 返回退出码。

    做什么：把参数/环境/任务文本三类错误在联网前挡住，再进入循环。
    为什么先挡：没有 base_url/model/key 时发请求只会得到晦涩的 401/404，
            用户误以为是工具坏了；明确提示"缺什么"更省时间。
    不这样做：用户看到 HTTP 错误后反复重试，浪费轮次且无信息量。
    还有别的办法：配置文件；当前项目坚持环境变量 + 命令行，够用且可审计。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    parser = build_parser()
    args = parser.parse_args(argv)

    # ---- 任务文本 ----
    task = args.task
    if args.task_file:
        if task:
            print("[错误] 不能同时给位置参数 task 和 --task-file", file=sys.stderr)
            return EXIT_USAGE
        task_path = Path(args.task_file).expanduser()
        if not task_path.exists():
            print(f"[错误] --task-file 不存在：{task_path}", file=sys.stderr)
            return EXIT_USAGE
        task = task_path.read_text(encoding="utf-8-sig", errors="replace")
    if not task or not task.strip():
        print("[错误] 缺少任务：给一个位置参数，或用 --task-file 指定文件", file=sys.stderr)
        return EXIT_USAGE
    task = task.strip()

    # ---- 连接配置 ----
    base_url = (args.base_url or "").strip()
    model = (args.model or "").strip()
    if not base_url:
        print("[错误] 缺少 --base-url（或环境变量 OPENAI_BASE_URL）；不会尝试任何网络请求。",
              file=sys.stderr)
        return EXIT_USAGE
    if not model:
        print("[错误] 缺少 --model（或环境变量 OPENAI_MODEL）；不会伪造模型名。", file=sys.stderr)
        return EXIT_USAGE

    api_key: str | None = None
    if args.api_key_env:
        api_key = os.environ.get(args.api_key_env)
        if not api_key:
            print(f"[错误] 环境变量 {args.api_key_env} 未设置；"
                  f"若本地服务不需要鉴权，请传 --api-key-env ''。", file=sys.stderr)
            return EXIT_USAGE

    if not 1 <= args.max_turns <= 50:
        print("[错误] --max-turns 必须在 1–50 之间", file=sys.stderr)
        return EXIT_USAGE
    if not 1 <= args.runs <= 10:
        print("[错误] --runs 必须在 1–10 之间", file=sys.stderr)
        return EXIT_USAGE
    if args.timeout <= 0:
        print("[错误] --timeout 必须为正数", file=sys.stderr)
        return EXIT_USAGE

    trace_path = Path(args.trace).expanduser()
    trace = TraceWriter(trace_path)

    # 上下文预算与记忆层（v4.5.0）：默认取 [agent]/[memory] 配置，
    # 命令行可覆盖；记忆后端不可用时 open_store 返回降级库（client=None），
    # 循环照常工作，只是没有检索/入库。
    cfg = config_load()
    context_chars = (args.context_chars if args.context_chars is not None
                     else cfg.agent.context_chars)
    keep_recent = (args.keep_recent if args.keep_recent is not None
                   else cfg.agent.keep_recent)
    if not 1000 <= context_chars <= 200000:
        print(f"[错误] 上下文预算超出合理范围（1000–200000）：{context_chars}",
              file=sys.stderr)
        return EXIT_USAGE
    memory: VectorStore | None = None
    if not args.no_memory:
        memory = open_store(cfg.memory)
    mem_status = (f"memory={cfg.memory.backend}"
                  + ("（降级：端点不可用，仅压缩不入库）" if memory and not memory.enabled else ""))
    print(f"[配置] model={model} base_url={_chat_url(base_url)} "
          f"max_turns={args.max_turns} runs={args.runs} yes_write={args.yes_write} "
          f"tools={len(TOOLS)} version={__version__}", flush=True)
    print(f"[配置] ctx_budget={context_chars} keep_recent={keep_recent} {mem_status}",
          flush=True)
    print(f"[配置] trace -> {trace_path}", flush=True)

    # 智能体模式：建暂存工作区（源目录只读），把工作区和任务元数据放进 ctx。
    ctx: dict | None = None
    if args.source:
        session_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        try:
            ws = workspace_create(args.source, session_id)
        except (InputError, StructureError, PrepError) as exc:
            print(f"[错误] 无法建立暂存工作区：{exc}", file=sys.stderr)
            return EXIT_USAGE
        ctx = {"workspace": ws, "session_id": ws.session_id,
               "meta": {"task": task, "model": model,
                        "finished_at": datetime.now().isoformat(timespec="seconds")}}
        print(f"[配置] 智能体模式：源目录={ws.source} 暂存 -> {ws.dir}", flush=True)

    try:
        for run_index in range(1, args.runs + 1):
            trace.run_index = run_index
            trace.log("run_start", task=task, yes_write=args.yes_write,
                      max_turns=args.max_turns, model=model,
                      context_chars=context_chars, keep_recent=keep_recent)
            print(f"\n===== run {run_index}/{args.runs} =====", flush=True)
            try:
                final = run_once(base_url=base_url, api_key=api_key, model=model,
                                 task=task, max_turns=args.max_turns,
                                 yes_write=args.yes_write, timeout=args.timeout,
                                 trace=trace, ctx=ctx, context_chars=context_chars,
                                 keep_recent=keep_recent, memory=memory)
            except AgentError as exc:
                trace.log("run_failed", run=run_index, error=exc.message,
                          exit_code=exc.exit_code)
                print(f"\n[失败] {exc.message}", file=sys.stderr)
                return exc.exit_code
            trace.log("run_final", run=run_index, final=final)
            print(f"\n[最终答复]\n{final}", flush=True)
    finally:
        trace.close()

    print(f"\n[完成] trace 已写入 {trace_path}", flush=True)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
