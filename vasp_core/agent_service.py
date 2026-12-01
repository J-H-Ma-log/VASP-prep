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
  绝不覆盖），并生成 agent_report.md。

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
running（循环进行中）→ pending_write（有变更等写入）/ done（无变更）
→ written；异常进入 error；用户停止进入 stopped。
"""

from __future__ import annotations

import threading
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .agent import AgentError, TraceWriter, run_agent
from .config import Config, ROOT
from .errors import FileConflict, InputError, PrepError, StructureError
from .llm import probe as llm_probe
from .workspace import (Workspace, commit as ws_commit,
                        create as workspace_create)

__all__ = ["AgentServiceError", "start", "status", "stop", "write", "current_session"]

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
    state: str = "running"          # running/pending_write/done/written/stopped/error
    events: list[dict] = field(default_factory=list)
    final_text: str | None = None
    error: str | None = None
    written_to: str | None = None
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
            "written_to": self.written_to,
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
              model: str, ctx: dict, max_turns: int) -> None:
    """线程主体：消费 run_agent 事件流；失败转 state，绝不抛出线程。"""
    try:
        for ev in run_agent(base_url=base_url, api_key=api_key, model=model,
                            task=session.task, max_turns=max_turns,
                            yes_write=False,           # 网页会话：模型永远不能直接写盘
                            timeout=180.0, trace=session.trace, ctx=ctx,
                            run_label=1,
                            cancel_check=session.cancel.is_set):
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
        ctx = {"workspace": ws,
               "meta": {"task": task, "model": model,
                        "finished_at": ""}}   # 结束时由线程回填
        thread = threading.Thread(
            target=_run_loop,
            kwargs=dict(session=session, base_url=cfg.llm.base_url,
                        api_key=cfg.llm.api_key or None, model=model, ctx=ctx,
                        max_turns=max_turns),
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


def write(session_id: str, name: str, cfg: Config) -> dict:
    """把暂存文件落成 runs/<名称>/（新目录，绝不覆盖）；只有用户点「写入」走这里。"""
    session = _SESSION
    if session is None:
        raise AgentServiceError("没有可写入的会话")
    if session_id != session.id:
        raise AgentServiceError("会话已更新，请刷新页面后重试")
    if session.state == "running":
        raise AgentServiceError("会话还在运行，等它结束（或先停止）再写入")
    if session.state == "written":
        raise AgentServiceError(f"这个会话已经写入过：{session.written_to}；"
                                "要再写一份请开新会话")
    cleaned = _clean_run_name(name)
    if not cleaned:
        raise AgentServiceError("输出名称不能为空（不能全是特殊字符）")
    out_dir = (ROOT / cfg.paths.default_output / cleaned).resolve()
    if out_dir.exists():
        raise FileConflict(f"目标目录已存在：{out_dir}（换个名称；绝不覆盖已有算例）")
    meta = {"task": session.task, "model": session.model,
            "finished_at": session.finished_at or ""}
    from .tools import _agent_report  # 复用会话报告构造（含最新校验结果）
    written = ws_commit(session.workspace, out_dir,
                        report=_agent_report(session.workspace, meta))
    session.written_to = str(out_dir)
    session.state = "written"
    session.push({"event": "written", "out_dir": str(out_dir), "files": written})
    return {"session_id": session.id, "written": written, "out_dir": str(out_dir)}
