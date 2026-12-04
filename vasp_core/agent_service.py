#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""agent_service.py —— 网页「智能体」页签的会话管理。

职责
----
把 agent.run_agent 的事件流接到 webui 的轮询接口上：
* start(source, task, cfg)：探活模型 → 建暂存工作区 → 后台线程跑循环；
* status(after_seq)：取事件增量 + 暂存文件 diff（网页轮询画时间线）；
* stop()：只设标志位，循环在下一次检查点（每轮开始/每个工具前）自行退出；
* write(name)：用户点「写入」后把暂存文件落成 runs/<名称>/（新目录，
  绝不覆盖），并生成 agent_report.md；
* resume(session_id, instruction, cfg)（v4.5.0）：写入后**会话不终结**——
  用户可以说"现在把顶层旋转 60°"，同一暂存区继续跑下一阶段，
  实现"扩胞一个结果 + 旋转另一个结果"的多阶段任务（多次写入）。

多结果工作流（v4.5.0）
----------------------
一个会话 = 一个暂存工作区，可以多轮"改→写入→继续改→再写入"：
running → pending_write/done →（write，状态回 done，written_dirs 追加）
→（resume，带前情摘要与新指令）→ running → ……
每次写入都落在独立的新目录，互不覆盖；历史全文进记忆库
（memory.VectorStore，cfg.memory 配置），resume 的前情摘要由此更稳。

安全边界
--------
* 网页会话一律 yes_write=False：write_inputs / commit_job 这类真正写用户
  磁盘的工具在循环里被拦（write-not-confirmed），落盘只有 write() 一条路，
  且必须用户点按钮；源目录只读，暂存只在 .tmp_agent/<会话>/workspace/。
* 同一时刻只允许一个会话：8GB 显卡跑不动两个模型，两个会话交错写暂存
  也只会让 diff 语义混乱。
* trace JSONL 落在会话目录里（agent_trace.jsonl），事后可回放每一步。

会话状态
--------
running（循环进行中）→ pending_write（有变更等写入）/ done（无变更或已写入）
→ 可 resume 回 running；异常进入 error；用户停止进入 stopped。
"""

from __future__ import annotations

import json
import threading
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .agent import AgentError, TraceWriter, run_agent
from .automemory import recall as recall_memory
from .config import Config, ROOT
from .errors import FileConflict, InputError, PrepError, StructureError
from .llm import probe as llm_probe
from .memory import open_store
from .workspace import (Workspace, commit as ws_commit,
                        create as workspace_create)

__all__ = ["AgentServiceError", "start", "status", "stop", "write", "resume",
           "current_session"]

_MAX_EVENTS = 1000        # 事件缓冲上限（正常会话几十个事件，超限截断最旧的）
_NAME_MAX = 60            # 与 webui._clean_run_name 同规则
_FORBIDDEN = set('\\/:*?"<>|')


class AgentServiceError(PrepError):
    """智能体会话层的可预期失败（webui 按 PrepError → HTTP 400 处理）。"""


@dataclass
class AgentSession:
    """一次智能体会话的全部状态（网页轮询只读它，不改它）。"""

    id: str
    source: Path
    task: str
    model: str
    workspace: Workspace
    trace: TraceWriter
    state: str = "running"          # running/pending_write/done/stopped/error
    events: list[dict] = field(default_factory=list)
    final_text: str | None = None
    error: str | None = None
    written_dirs: list[dict] = field(default_factory=list)  # v4.5.0：多次写入的记录
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    started_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    finished_at: str | None = None
    _seq: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # -- 事件缓冲 ----------------------------------------------------------

    def push(self, event: dict) -> None:
        with self._lock:
            self._seq += 1
            item = {"seq": self._seq,
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    **event}
            self.events.append(item)
            if len(self.events) > _MAX_EVENTS:
                del self.events[:len(self.events) - _MAX_EVENTS]

    def events_after(self, after_seq: int) -> list[dict]:
        with self._lock:
            return [e for e in self.events if e["seq"] > after_seq]

    # -- 汇总 --------------------------------------------------------------

    def to_dict(self, *, after_seq: int = 0, include_diffs: bool = True) -> dict:
        changed = self.workspace.changed_files()
        data = {
            "session_id": self.id,
            "source": str(self.source),
            "task": self.task,
            "model": self.model,
            "state": self.state,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "final_text": self.final_text,
            "error": self.error,
            "written_dirs": self.written_dirs,
            "workspace_dir": str(self.workspace.dir),
            "changed_files": changed,
            "events": self.events_after(after_seq),
            "last_seq": self._seq,
        }
        if include_diffs:
            diffs = {}
            for name in ("POSCAR", "INCAR", "KPOINTS"):
                d = self.workspace.diff_for(name)
                if d:
                    diffs[name] = d
            data["diffs"] = diffs
        return data


# ---------------------------------------------------------------------------
# 模块级单会话
# ---------------------------------------------------------------------------

_SESSION: AgentSession | None = None
_LOCK = threading.Lock()


def current_session() -> AgentSession | None:
    return _SESSION


def _clean_run_name(name: str) -> str:
    """与 webui._clean_run_name 同规则：干净目录名，≤60 字。"""
    cleaned = (name or "").strip().strip(".").strip()
    cleaned = "".join(ch for ch in cleaned if ch not in _FORBIDDEN and ch >= " ")
    return cleaned[:_NAME_MAX].strip()


def _sweep_old_sessions(keep_dir: Path) -> None:
    """清理 .tmp_agent 里的旧会话目录（尽力而为，失败不阻塞）。"""
    root = keep_dir.parent
    try:
        for child in root.iterdir():
            if child.is_dir() and child != keep_dir:
                shutil.rmtree(child, ignore_errors=True)
    except OSError:
        pass


def _run_loop(session: AgentSession, *, base_url: str, api_key: str | None,
              model: str, ctx: dict, max_turns: int, task: str | None = None,
              seed_summary: str | None = None, memory=None,
              context_chars: int = 8000, keep_recent: int = 6) -> None:
    """线程主体：消费 run_agent 事件流；失败转 state，绝不抛出线程。

    task 缺省用会话原始任务；resume 时传"新指令（含原始任务回指）"。
    seed_summary 是续会话的前情（上一阶段做过了什么），交给 run_agent
    注入，防止模型重复已完成的步骤。
    """
    try:
        for ev in run_agent(base_url=base_url, api_key=api_key, model=model,
                            task=task or session.task, max_turns=max_turns,
                            yes_write=False,           # 网页会话：模型永远不能直接写盘
                            timeout=180.0, trace=session.trace, ctx=ctx,
                            run_label=1,
                            cancel_check=session.cancel.is_set,
                            context_chars=context_chars, keep_recent=keep_recent,
                            memory=memory, seed_summary=seed_summary):
            session.push(ev)
            if ev.get("event") == "final":
                session.final_text = ev.get("text")
        session.state = "pending_write" if session.workspace.changed_files() else "done"
        session.push({"event": "done", "state": session.state})
    except AgentError as exc:
        session.state = "stopped" if exc.message.startswith("已按用户要求停止") else "error"
        session.error = exc.message
        session.push({"event": "error", "message": exc.message})
    except Exception as exc:  # noqa: BLE001 - 线程里任何异常都要变成会话状态
        session.state = "error"
        session.error = f"{type(exc).__name__}: {exc}"
        session.push({"event": "error", "message": session.error})
    finally:
        session.finished_at = datetime.now().isoformat(timespec="seconds")
        session.trace.close()


def _seed_from_events(session: AgentSession) -> str:
    """从事件流抽一份"前情摘要"：每个工具调用一行 + 最终答复，给 resume 注入。"""
    lines: list[str] = []
    for ev in session.events:
        kind = ev.get("event")
        if kind == "tool_call":
            args_brief = json.dumps(ev.get("args"), ensure_ascii=False)[:120]
            lines.append(f"- 调用 {ev.get('name')}({args_brief})")
        elif kind == "tool_result":
            mark = "成功" if ev.get("ok") else "失败"
            lines.append(f"- {ev.get('name')} → {mark}")
    if session.final_text:
        ft = " ".join(str(session.final_text).split())
        lines.append(f"- 上一阶段结论：{ft[:200]}")
    if session.written_dirs:
        for w in session.written_dirs:
            lines.append(f"- 已写入：{w['out_dir']}")
    if not lines:
        return "（无；这是本会话的第一段）"
    return "\n".join(lines[:60])


def _auto_memory_seed(memory, task: str, cfg: Config) -> tuple[str, str]:
    """自动记忆（v6.1.0）：会话开始前找出相关历史，返回 (注入块, 提示语)。

    对标 VASPilot/CrewAI 的 memory=True —— 框架自动检索并注入，模型不用
    调任何工具。召回失败只静默（返回空），绝不影响会话本身。
    """
    if not getattr(cfg.agent, "auto_memory", True):
        return "", ""
    try:
        rec = recall_memory(
            memory, task,
            top_k=cfg.agent.auto_memory_top_k,
            limit_chars=cfg.agent.auto_memory_chars,
            use_semantic=bool(memory is not None and memory.enabled))
    except Exception:  # noqa: BLE001 - 记忆召回不能拖垮会话
        return "", ""
    if not rec.get("text"):
        return "", ""
    kw = "、".join(rec.get("keywords") or [])[:60]
    hint = f"已自动注入 {len(rec.get('hits') or [])} 条相关历史记忆"
    if kw:
        hint += f"（关键词：{kw}）"
    return rec["text"], hint


def start(source: str, task: str, cfg: Config, *, max_turns: int = 16) -> dict:
    """开启一次智能体会话；同一时刻只允许一个，正在运行时拒绝。"""
    global _SESSION
    task = (task or "").strip()
    if not task:
        raise AgentServiceError("任务不能为空：告诉智能体要做什么（改 INCAR？换 K 点？平移一层？）")
    with _LOCK:
        if _SESSION is not None and _SESSION.state == "running" and _SESSION.thread is not None:
            if _SESSION.thread.is_alive():
                raise AgentServiceError(
                    f"已有智能体会话在运行（{_SESSION.id}）；先点「停止」或等它结束。")
        # 探活：智能体必须有模型，规则模式兜底在这里没有意义（循环协议不同）。
        pr = llm_probe(cfg)
        if not pr.available:
            raise AgentServiceError(f"模型不可用：{pr.reason}；智能体模式必须有可用的模型服务")
        model = cfg.llm.model
        session_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        try:
            ws = workspace_create(source, session_id)
        except (InputError, StructureError, PrepError) as exc:
            raise AgentServiceError(f"无法建立暂存工作区：{exc}") from exc
        _sweep_old_sessions(ws.dir)
        trace = TraceWriter(ws.dir / "agent_trace.jsonl")
        session = AgentSession(id=session_id, source=Path(source).resolve(),
                               task=task, model=model, workspace=ws, trace=trace)
        # 记忆层（v4.5.0）：按 [memory] 配置打开；后端不可用时拿到降级库
        # （client=None），循环照常、只是没有入库/检索。
        memory = open_store(cfg.memory) if cfg.memory.backend != "off" else None
        ctx = {"workspace": ws, "session_id": session_id,
               "memory": memory,
               "meta": {"task": task, "model": model,
                        "finished_at": ""}}   # 结束时由线程回填
        seed, mem_hint = _auto_memory_seed(memory, task, cfg)
        if mem_hint:
            session.push({"event": "notice", "level": "info",
                          "message": mem_hint})
        thread = threading.Thread(
            target=_run_loop,
            kwargs=dict(session=session, base_url=cfg.llm.base_url,
                        api_key=cfg.llm.api_key or None, model=model, ctx=ctx,
                        max_turns=max_turns, memory=memory,
                        seed_summary=seed or None,
                        context_chars=cfg.agent.context_chars,
                        keep_recent=cfg.agent.keep_recent),
            name=f"agent-{session_id}", daemon=True)
        session.thread = thread
        _SESSION = session
        thread.start()
        return session.to_dict(include_diffs=False)


def status(session_id: str | None = None, after_seq: int = 0) -> dict:
    """轮询会话状态与事件增量。"""
    session = _SESSION
    if session is None:
        raise AgentServiceError("还没有智能体会话；先在「智能体」页签发起一次任务")
    if session_id and session_id != session.id:
        raise AgentServiceError(
            f"会话 {session_id} 已被新的会话 {session.id} 取代（每次只保留最近一个）")
    return session.to_dict(after_seq=after_seq)


def stop(session_id: str | None = None) -> dict:
    """请求停止当前会话；循环在下一个检查点自行退出（不是强杀线程）。"""
    session = _SESSION
    if session is None:
        raise AgentServiceError("没有可停止的会话")
    if session_id and session_id != session.id:
        raise AgentServiceError("会话已更新，无需停止旧会话")
    if session.state == "running":
        session.cancel.set()
        return {"ok": True, "state": "stopping", "session_id": session.id}
    return {"ok": True, "state": session.state, "session_id": session.id}


def _free_out_dir(base: Path) -> Path:
    """给写入目标找一个不存在的名字：base、base_2、base_3……

    【为什么自动加 _2】网页上写的是"同名自动加 _2，绝不覆盖旧结果"。
    v6.1.0 及以前 write() 只会抛 FileConflict（页面承诺没兑现），
    用户留空输出名称时更是直接报"输出名称不能为空"——
    v6.1.1 起：空名字回退到 `<源目录名>_out`，重名自动加后缀，
    绝不覆盖已有目录。
    """
    if not base.exists():
        return base
    for i in range(2, 1000):
        cand = base.with_name(f"{base.name}_{i}")
        if not cand.exists():
            return cand
    raise FileConflict(f"同名目录太多（{base.name} 已到 _999），换个输出名称吧")


def write(session_id: str, name: str, cfg: Config) -> dict:
    """把暂存文件落成 runs/<名称>/（新目录，绝不覆盖）；只有用户点「写入」走这里。

    v4.5.0：写入不再终结会话——状态回到 done，written_dirs 追加记录；
    用户可以继续 resume 改下一阶段，实现"扩胞一份 + 旋转一份"多结果。
    """
    session = _SESSION
    if session is None:
        raise AgentServiceError("没有可写入的会话")
    if session_id != session.id:
        raise AgentServiceError("会话已更新，请刷新页面后重试")
    if session.state == "running":
        raise AgentServiceError("会话还在运行，等它结束（或先停止）再写入")
    cleaned = _clean_run_name(name)
    if not cleaned:
        if (name or "").strip():
            raise AgentServiceError("输出名称不能全是特殊字符（换个普通名字，或直接留空）")
        # 留空 = 源目录名_out（网页上的提示，v6.1.1 起真正兑现）
        cleaned = _clean_run_name(session.source.name + "_out") or "agent_out"
    out_dir = _free_out_dir((ROOT / cfg.paths.default_output / cleaned).resolve())
    meta = {"task": session.task, "model": session.model,
            "finished_at": session.finished_at or ""}
    from .tools import _agent_report  # 复用会话报告构造（含最新校验结果）
    written = ws_commit(session.workspace, out_dir,
                        report=_agent_report(session.workspace, meta))
    session.written_dirs.append({"out_dir": str(out_dir), "files": written,
                                 "ts": datetime.now().isoformat(timespec="seconds")})
    session.state = "done"
    session.push({"event": "written", "out_dir": str(out_dir),
                  "files": written, "written_count": len(session.written_dirs)})
    # v4.8.0：智能体落盘也算一次"提交的工作"——任务原话 + 产出目录进记忆库。
    # start 里创建的记忆层不跨线程保存，这里按会话重建（open_store 有缓存）；
    # backend=off 或库挂掉时 remember_task 收到 None/降级库都会静默跳过，
    # 绝不影响写盘本身。
    from .memory import remember_task
    remember_task(_session_memory(session, cfg), session.task, dir=str(out_dir),
                  source=session.source, name=cleaned, label="agent_write")
    return {"session_id": session.id, "written": written, "out_dir": str(out_dir),
            "written_count": len(session.written_dirs),
            "hint": "会话未结束：可继续输入新要求（如旋转 60°）后再写入下一个结果"}


def resume(session_id: str, instruction: str, cfg: Config) -> dict:
    """续接同一会话：同一暂存区跑下一阶段（v4.5.0 多结果工作流的核心）。

    前情摘要从事件流抽取（做过哪些工具调用 + 上一阶段结论 + 已写入目录），
    新指令成为本轮任务；模型在同一暂存区继续编辑，写入时落新目录。
    """
    session = _SESSION
    if session is None:
        raise AgentServiceError("没有可续接的会话")
    if session_id != session.id:
        raise AgentServiceError("会话已更新，无法续接旧会话")
    if session.state == "running":
        if session.thread is not None and session.thread.is_alive():
            raise AgentServiceError("会话还在运行，等它结束（或先停止）再续接")
    if session.state in ("error", "stopped"):
        raise AgentServiceError(f"会话已结束（{session.state}）；请开新会话")
    instruction = (instruction or "").strip()
    if not instruction:
        raise AgentServiceError("续接指令不能为空：告诉智能体下一阶段做什么"
                                "（如「把顶层旋转 60° 再产出一个结果」）")
    with _LOCK:
        if session.thread is not None and session.thread.is_alive():
            raise AgentServiceError("会话线程仍在运行，无法续接")
        session.cancel.clear()          # 上次 stop 的标志位要清掉才能再跑
        session.final_text = None
        session.error = None
        session.finished_at = None
        session.state = "running"
        task = f"{instruction}\n（这是同一会话的下一阶段；原始任务：{session.task}）"
        memory = _session_memory(session, cfg)
        ctx = {"workspace": session.workspace, "session_id": session.id,
               "memory": memory,
               "meta": {"task": session.task, "model": session.model,
                        "finished_at": ""}}
        seed = _seed_from_events(session)
        mem_text, mem_hint = _auto_memory_seed(memory, task, cfg)
        if mem_text:
            seed = f"{seed}\n\n{mem_text}"
            session.push({"event": "notice", "level": "info",
                          "message": mem_hint})
        thread = threading.Thread(
            target=_run_loop,
            kwargs=dict(session=session, base_url=cfg.llm.base_url,
                        api_key=cfg.llm.api_key or None, model=session.model,
                        ctx=ctx, max_turns=16, task=task,
                        seed_summary=seed, memory=memory,
                        context_chars=cfg.agent.context_chars,
                        keep_recent=cfg.agent.keep_recent),
            name=f"agent-{session.id}-resume", daemon=True)
        session.thread = thread
        thread.start()
        return session.to_dict(include_diffs=False)


def _session_memory(session: AgentSession, cfg: Config):
    """续接时重建记忆库连接（start 里创建的不跨线程保存；open_store 有缓存）。"""
    if cfg.memory.backend == "off":
        return None
    return open_store(cfg.memory)
