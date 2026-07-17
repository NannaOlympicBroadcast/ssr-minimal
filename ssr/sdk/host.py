"""The agent host process — ``python -m ssr.sdk.host``.

This is the single background process the SDK spawns to run an agent runtime:
the agent(s), their sub-agents (bus-handler agents run in-process on threads)
and — when the spec chooses self-hosting — the bus server itself.

Boot protocol:

1. Read one line of JSON (:class:`~ssr.sdk.spec.AgentSpec`) from **stdin**.
2. Join the bus: connect to ``spec.bus.url``, or start a
   :class:`ssr.bus.server.BusServer` on ``spec.bus.host:port`` via
   ``serve_in_thread`` — reusing an already-bound server on a port conflict,
   exactly like the embedded-bus startup of the original main process.
3. Print one ``SSR_RT_READY {json}`` line on **stdout** carrying the runtime id
   and bus URL, then serve forever.

Control plane (over the bus, all payloads JSON):

* ``ssr.rt.<rid>.control``  ``{op, reply_topic?, ...}`` with ops
  ``create_session`` / ``close_session`` / ``ping`` / ``shutdown``; replies are
  published on the caller's ``reply_topic``.
* ``ssr.session.<sid>.in``  ``{op, ...}`` with ops ``task`` (queued, FIFO),
  ``btw`` (concurrent side question), ``stop`` (interrupt the running turn) and
  ``approval`` (resolve a pending command approval).
* ``ssr.session.<sid>.event`` — every event the session's agent emits
  (``turn_start`` / ``thinking`` / ``tool_call`` / ``tool_result`` / ``reply`` /
  ``sub_agent`` / ``bus_event`` / …) plus host lifecycle events
  (``task_queued`` / ``task_started`` / ``task_done`` / ``btw_done`` /
  ``approval_request`` / ``session_closed`` / ``error``).

Each session is a full :class:`~ssr.agent.core.SSRAgent` bound to the session's
working directory and merged configuration; its built-in bus is bridged to the
runtime's bus server, so ``bus_publish`` / bus handlers interoperate across
sessions and with external programs. Tasks queue on a per-session worker thread
(one turn at a time); ``btw`` runs alongside via
:meth:`SSRAgent.answer_side_question`, which the interactive REPL used for the
same purpose.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import traceback
import uuid
from pathlib import Path

from ..agent.core import SSRAgent
from ..agent.tools import _auto_approve_enabled
from ..approval import (
    ApprovalDecision,
    RemoteApprovalHandler,
    get_active_approval,
)
from ..bus import BusClient
from ..config import Settings, load_settings
from .spec import READY_MARKER, AgentSpec, SessionSpec, decode_parts


def _log(msg: str) -> None:
    print(f"[ssr-host] {msg}", file=sys.stderr, flush=True)


def build_session_settings(agent_spec: AgentSpec, session_spec: SessionSpec) -> Settings:
    """Merge the agent base spec and one session's spec into a Settings object.

    The same on-disk configuration the runtime always used (``~/.ssr/.env``,
    ``mcp.json``, ``rules.md``, skill dirs, ``hooks.json`` …) still loads via
    :func:`load_settings`; spec-provided pieces are layered on top through the
    Settings fields the loaders consume.
    """
    cwd = session_spec.cwd or agent_spec.project_dir or None
    settings = load_settings(cwd)

    model = session_spec.model or agent_spec.model
    if model:
        settings.default_model = model

    rules_parts = [t for t in (agent_spec.rules, session_spec.rules) if t and t.strip()]
    settings.rules_text = "\n\n".join(rules_parts) or None

    dir_skills: list[Path] = []
    inline_skills: list[dict] = []
    for entry in [*(agent_spec.skills or []), *(session_spec.skills or [])]:
        if isinstance(entry, dict):
            inline_skills.append(entry)
        else:
            dir_skills.append(Path(entry))
    settings.extra_skill_dirs = dir_skills
    settings.extra_skills = inline_skills

    settings.extra_context = [*(agent_spec.context or []), *(session_spec.context or [])]

    hooks: dict = {}
    for source in (agent_spec.hooks or {}), (session_spec.hooks or {}):
        for event, entries in source.items():
            if isinstance(entries, dict):
                entries = [entries]
            hooks.setdefault(event, []).extend(e for e in entries if isinstance(e, dict))
    settings.extra_hooks = hooks

    settings.mcp_servers = {**(agent_spec.mcp_servers or {}),
                            **(session_spec.mcp_servers or {})}
    settings.agent_tools = [*(agent_spec.tools or []), *(session_spec.tools or [])]
    settings.bus_handlers = [*(agent_spec.handlers or []), *(session_spec.handlers or [])]

    disabled = (agent_spec.disabled_tools if session_spec.disabled_tools is None
                else session_spec.disabled_tools)
    settings.disabled_tools = set(disabled or [])

    auto = (agent_spec.auto_approve if session_spec.auto_approve is None
            else bool(session_spec.auto_approve))
    settings.auto_approve = bool(auto)

    settings.ensure_dirs()
    return settings


class SessionRuntime:
    """One live session: an :class:`SSRAgent` plus its FIFO task worker."""

    def __init__(self, host: "HostRuntime", session_id: str, agent: SSRAgent,
                 auto_approve: bool, approval_timeout: float):
        self.host = host
        self.session_id = session_id
        self.agent = agent
        self.event_topic = f"ssr.session.{session_id}.event"
        self.in_topic = f"ssr.session.{session_id}.in"
        self._tasks: "queue.Queue[dict | None]" = queue.Queue()
        self._closed = threading.Event()

        # Stream every event the agent emits (same tap srdb.watch uses).
        self._observer = lambda ev: self.host.publish_event(self.event_topic, ev)
        agent.add_event_observer(self._observer)

        # Route command approvals over the event stream unless auto-approved.
        # SSR_AUTO_APPROVE keeps its historical force-on meaning.
        if not auto_approve and not _auto_approve_enabled():
            handler = RemoteApprovalHandler(
                send_fn=self._send_approval_request, timeout=approval_timeout
            )
            handler.toolkit = agent.toolkit
            agent.toolkit.approval_handler = handler
            agent.toolkit.approval_context = {"target": session_id}

        self._in_listener = self.host.client.subscribe(self.in_topic, self._on_inbound)
        self._worker = threading.Thread(
            target=self._work_loop, daemon=True, name=f"ssr-session-{session_id}"
        )
        self._worker.start()

    # ------------------------------------------------------------- inbound
    def _on_inbound(self, event) -> None:
        payload = event.payload if isinstance(event.payload, dict) else {}
        op = payload.get("op")
        if op == "task":
            task = {"task_id": payload.get("task_id") or uuid.uuid4().hex[:12],
                    "parts": payload.get("parts") or []}
            # Announce before enqueueing so task_queued precedes task_started.
            self.host.publish_event(self.event_topic,
                                    {"type": "task_queued", "task_id": task["task_id"]})
            self._tasks.put(task)
        elif op == "btw":
            task_id = payload.get("task_id") or uuid.uuid4().hex[:12]
            question = str(payload.get("question") or "").strip()
            if not question:
                self.host.publish_event(self.event_topic,
                                        {"type": "error", "task_id": task_id,
                                         "error": "btw requires a question"})
                return
            # The btw flow: answer alongside the running main turn, on its own
            # thread with an isolated toolkit (never blocks the task queue).
            def side() -> None:
                answer = self.agent.answer_side_question(question)
                self.host.publish_event(self.event_topic,
                                        {"type": "btw_done", "task_id": task_id,
                                         "reply": answer})
            threading.Thread(target=side, daemon=True).start()
        elif op == "stop":
            stopped = self.agent.request_stop()
            self.host.publish_event(self.event_topic,
                                    {"type": "stop_requested", "accepted": bool(stopped)})
        elif op == "approval":
            self._resolve_approval(payload)

    # ------------------------------------------------------------ approvals
    def _send_approval_request(self, target, text) -> None:
        pending = get_active_approval()
        self.host.publish_event(self.event_topic, {
            "type": "approval_request",
            "command": pending.command if pending is not None else "",
            "text": text,
        })

    def _resolve_approval(self, payload: dict) -> None:
        pending = get_active_approval()
        if pending is None:
            self.host.publish_event(self.event_topic,
                                    {"type": "error", "error": "no approval is pending"})
            return
        decision = str(payload.get("decision") or "").strip().lower()
        if decision in ("allow", "allow_once", "approve", "ok", "yes"):
            pending.decision = ApprovalDecision.ALLOW_ONCE
        elif decision in ("always", "always_allow", "alwaysallow"):
            pending.decision = ApprovalDecision.ALWAYS_ALLOW
        else:
            pending.decision = ApprovalDecision.DENY
            pending.reason = str(payload.get("reason") or "Denied by user")
        pending.event.set()

    # -------------------------------------------------------------- worker
    def _work_loop(self) -> None:
        while not self._closed.is_set():
            task = self._tasks.get()
            if task is None:
                return
            task_id = task["task_id"]
            self.host.publish_event(self.event_topic,
                                    {"type": "task_started", "task_id": task_id})
            try:
                upload_dir = self.agent.settings.project_state_dir / "uploads" / task_id
                parts = decode_parts(task["parts"], upload_dir)
                if not parts:
                    raise ValueError("task carried no usable parts")
                reply = self.agent.run_parts(parts)
                self.host.publish_event(self.event_topic,
                                        {"type": "task_done", "task_id": task_id,
                                         "reply": reply})
            except Exception as e:
                self.host.publish_event(self.event_topic,
                                        {"type": "error", "task_id": task_id,
                                         "error": f"{type(e).__name__}: {e}",
                                         "traceback": traceback.format_exc()})

    # --------------------------------------------------------------- close
    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        self._tasks.put(None)
        try:
            self.host.client.unsubscribe(self._in_listener)
        except Exception:
            pass
        try:
            self.agent.remove_event_observer(self._observer)
        except Exception:
            pass
        try:
            self.agent.close()
        except Exception:
            pass
        self.host.publish_event(self.event_topic, {"type": "session_closed"})

    def describe(self) -> dict:
        return {
            "session_id": self.session_id,
            "agent_id": self.agent.agent_id,
            "srdb": self.agent.srdb_link,
            "cwd": str(self.agent.settings.project_dir),
            "busy": self.agent.is_busy(),
            "queued": self._tasks.qsize(),
            "recording_session": self.agent.session_id,
        }


class HostRuntime:
    """The per-process runtime: bus membership, control plane, sessions."""

    def __init__(self, spec: AgentSpec):
        self.spec = spec
        self.runtime_id = uuid.uuid4().hex[:8]
        self.sessions: dict[str, SessionRuntime] = {}
        self._sessions_lock = threading.Lock()
        self._shutdown = threading.Event()
        self._bus_server = None  # keep a reference so the thread isn't GC'd
        self.bus_url = self._join_bus()

        # The host's own bus client carries the control plane and every outbound
        # session event. Events are published from a dedicated thread (below),
        # never from a bus callback thread — publishing from the client's own
        # loop thread would deadlock the round-trip, which is exactly why the
        # webchat channel ran its turns on a worker thread.
        self.client = BusClient(
            self.bus_url, source=f"ssr-host:{self.runtime_id}",
            api_key=self.spec.bus.api_key,
        ).connect()
        self._outbound: "queue.Queue[tuple[str, dict] | None]" = queue.Queue()
        self._publisher = threading.Thread(
            target=self._publish_loop, daemon=True, name="ssr-host-publish"
        )
        self._publisher.start()

        self.control_topic = f"ssr.rt.{self.runtime_id}.control"
        self.client.subscribe(self.control_topic, self._on_control)

    # ----------------------------------------------------------------- bus
    def _join_bus(self) -> str:
        bus = self.spec.bus
        if bus.url:
            return bus.url
        from ..bus.server import serve_in_thread

        url = f"ws://{bus.host}:{bus.port}"
        try:
            self._bus_server, _ = serve_in_thread(
                bus.host, bus.port, api_key=bus.api_key,
                name=f"ssr-bus:{self.runtime_id}",
            )
            _log(f"bus server listening on {url}")
        except OSError:
            # Port already in use → an existing bus server; join it instead.
            _log(f"bus already running at {url}; joining it")
        return url

    def publish_event(self, topic: str, event: dict) -> None:
        self._outbound.put((topic, event))

    def _publish_loop(self) -> None:
        while True:
            item = self._outbound.get()
            if item is None:
                return
            topic, event = item
            try:
                self.client.publish(topic, event)
            except Exception as e:
                _log(f"event publish failed on {topic}: {e}")

    # ------------------------------------------------------------- control
    def _on_control(self, event) -> None:
        # Dispatch off the bus client's loop thread: session creation is heavy
        # (MCP server spawn, embedder init) and must not stall other RPCs —
        # the same reason srdb runs its dispatch in an executor.
        threading.Thread(target=self._handle_control, args=(event,),
                         daemon=True, name="ssr-host-control").start()

    def _handle_control(self, event) -> None:
        payload = event.payload if isinstance(event.payload, dict) else {}
        op = payload.get("op")
        reply_topic = payload.get("reply_topic")

        def reply(body: dict) -> None:
            if reply_topic:
                self.publish_event(reply_topic, body)

        try:
            if op == "create_session":
                info = self.create_session(SessionSpec.from_dict(payload.get("spec")))
                reply({"ok": True, **info})
            elif op == "close_session":
                sid = str(payload.get("session_id") or "")
                closed = self.close_session(sid)
                reply({"ok": closed,
                       **({} if closed else {"error": f"no such session: {sid}"})})
            elif op == "ping":
                with self._sessions_lock:
                    described = [s.describe() for s in self.sessions.values()]
                reply({"ok": True, "runtime_id": self.runtime_id, "pid": os.getpid(),
                       "bus_url": self.bus_url, "sessions": described})
            elif op == "shutdown":
                reply({"ok": True})
                # Give the reply a moment to flush through the publisher thread.
                threading.Thread(target=self._delayed_shutdown, daemon=True).start()
            else:
                reply({"ok": False, "error": f"unknown control op: {op!r}"})
        except Exception as e:
            _log(f"control {op} failed: {e}\n{traceback.format_exc()}")
            reply({"ok": False, "error": f"{type(e).__name__}: {e}"})

    def _delayed_shutdown(self) -> None:
        import time

        time.sleep(0.5)
        self.shutdown()

    # ------------------------------------------------------------ sessions
    def create_session(self, session_spec: SessionSpec) -> dict:
        settings = build_session_settings(self.spec, session_spec)
        # Every session agent bridges its in-process bus to the runtime's bus
        # server, so bus tools and handlers interop across sessions/processes.
        settings.bus_url = self.bus_url
        settings.bus_api_key = self.spec.bus.api_key
        agent = SSRAgent(settings)
        session_id = f"{self.runtime_id}-{uuid.uuid4().hex[:8]}"
        runtime = SessionRuntime(
            self, session_id, agent,
            auto_approve=bool(settings.auto_approve),
            approval_timeout=self.spec.approval_timeout,
        )
        with self._sessions_lock:
            self.sessions[session_id] = runtime
        _log(f"session {session_id} created (agent {agent.agent_id}, "
             f"cwd {settings.project_dir})")
        return runtime.describe()

    def close_session(self, session_id: str) -> bool:
        with self._sessions_lock:
            runtime = self.sessions.pop(session_id, None)
        if runtime is None:
            return False
        runtime.close()
        return True

    # ------------------------------------------------------------ lifecycle
    def shutdown(self) -> None:
        with self._sessions_lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for runtime in sessions:
            try:
                runtime.close()
            except Exception:
                pass
        self._shutdown.set()

    def serve_forever(self) -> None:
        ready = {
            "runtime_id": self.runtime_id,
            "bus_url": self.bus_url,
            "control_topic": self.control_topic,
            "pid": os.getpid(),
            "self_hosted_bus": self._bus_server is not None,
        }
        print(f"{READY_MARKER} {json.dumps(ready, ensure_ascii=False)}", flush=True)
        try:
            self._shutdown.wait()
        except KeyboardInterrupt:
            pass
        self._outbound.put(None)
        try:
            self.client.close()
        except Exception:
            pass
        _log("shut down")


def main() -> int:
    raw = sys.stdin.readline()
    if not raw.strip():
        print("usage: echo '<AgentSpec JSON>' | python -m ssr.sdk.host", file=sys.stderr)
        return 2
    spec = AgentSpec.from_dict(json.loads(raw))

    for key, value in (spec.env or {}).items():
        os.environ[str(key)] = str(value)
    if spec.home:
        os.environ["SSR_HOME"] = str(spec.home)

    host = HostRuntime(spec)
    host.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
