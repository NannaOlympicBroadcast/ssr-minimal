"""The programmatic SDK: spawn an agent runtime and drive sessions from code.

Usage::

    from ssr.sdk import AgentRuntime, AgentSpec, SessionSpec, skill_text

    spec = AgentSpec(
        tools=["mypkg.tools:weather"],          # python tools (import specs)
        mcp_servers={"echo": {"command": "python", "args": ["echo_server.py"]}},
        skills=[skill_text("deploy", "# How to deploy\n..."), "/path/to/skills"],
        handlers=[{"event": "ci.failed", "kind": "subagent",
                   "prompt": "Investigate the CI failure."}],
        rules="Always answer in English.",
        disabled_tools=["web"],                  # switch off built-in tool groups
    )                                            # bus: self-hosted by default

    with AgentRuntime.start(spec) as rt:
        session = rt.create_session(SessionSpec(cwd="/repo"))
        task = session.add_task("Summarise the project structure")
        for event in session.events():           # live stream
            print(event["type"], event)
            if event.get("type") == "task_done":
                break
        print(task.result())

The runtime is a separate background process (``python -m ssr.sdk.host``); the
client talks to it exclusively over the event bus, so any other process
connected to the same bus can observe or drive the same sessions.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time
import uuid
from typing import Callable, Iterator

from ..bus import BusClient
from .spec import READY_MARKER, AgentSpec, SessionSpec, encode_parts


class SdkError(RuntimeError):
    pass


class TaskHandle:
    """A queued task (or btw side question) whose result can be awaited."""

    def __init__(self, session: "Session", task_id: str, kind: str):
        self.session = session
        self.id = task_id
        self.kind = kind  # "task" | "btw"
        self.reply: str | None = None
        self.error: str | None = None
        self._done = threading.Event()

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def _resolve(self, reply: str | None, error: str | None) -> None:
        self.reply = reply
        self.error = error
        self._done.set()

    def result(self, timeout: float | None = None) -> str:
        """Block until the task finished; return the agent's reply text."""
        if not self._done.wait(timeout):
            raise TimeoutError(f"task {self.id} did not finish within {timeout}s")
        if self.error is not None:
            raise SdkError(f"task {self.id} failed: {self.error}")
        return self.reply or ""


class Session:
    """One live session in the runtime: a task queue plus a live event stream."""

    def __init__(self, runtime: "AgentRuntime", info: dict):
        self.runtime = runtime
        self.id = info["session_id"]
        self.agent_id = info.get("agent_id")
        self.srdb_link = info.get("srdb")
        self.cwd = info.get("cwd")
        self.in_topic = f"ssr.session.{self.id}.in"
        self.event_topic = f"ssr.session.{self.id}.event"
        self._events: "queue.Queue[dict]" = queue.Queue()
        self._tasks: dict[str, TaskHandle] = {}
        self._tasks_lock = threading.Lock()
        self._callbacks: list[Callable[[dict], None]] = []
        self._closed = threading.Event()
        self._sub_id = runtime.client.subscribe(self.event_topic, self._on_event)

    # ------------------------------------------------------------ inbound
    def _on_event(self, bus_event) -> None:
        event = bus_event.payload if isinstance(bus_event.payload, dict) else {}
        etype = event.get("type")
        task_id = event.get("task_id")
        if etype in ("task_done", "btw_done") and task_id:
            with self._tasks_lock:
                handle = self._tasks.get(task_id)
            if handle is not None:
                handle._resolve(event.get("reply") or "", None)
        elif etype == "error" and task_id:
            with self._tasks_lock:
                handle = self._tasks.get(task_id)
            if handle is not None:
                handle._resolve(None, event.get("error") or "unknown error")
        elif etype == "session_closed":
            self._closed.set()
        self._events.put(event)
        for cb in list(self._callbacks):
            try:
                cb(event)
            except Exception:
                pass

    # ------------------------------------------------------------- publish
    def _send(self, payload: dict) -> None:
        self.runtime.client.publish(self.in_topic, payload)

    def add_task(
        self,
        text: str | None = None,
        *,
        parts: list | None = None,
        images: list | None = None,
        audio: list | None = None,
        files: list | None = None,
    ) -> TaskHandle:
        """Queue a task for the session's agent (FIFO, one turn at a time).

        ``text`` plus optional multimodal attachments: ``images`` / ``audio``
        are passed to the model inline; ``files`` are made available on disk
        and referenced in the prompt; ``parts`` appends pre-built part dicts.
        """
        wire = encode_parts(text=text, parts=parts, images=images, audio=audio, files=files)
        if not wire:
            raise ValueError("add_task needs text, parts, images, audio or files")
        task_id = uuid.uuid4().hex[:12]
        handle = TaskHandle(self, task_id, "task")
        with self._tasks_lock:
            self._tasks[task_id] = handle
        self._send({"op": "task", "task_id": task_id, "parts": wire})
        return handle

    def run(self, text: str, timeout: float | None = None, **kwargs) -> str:
        """Convenience: queue a task and block for its reply."""
        return self.add_task(text, **kwargs).result(timeout)

    def add_btw(self, question: str) -> TaskHandle:
        """Ask a side question that runs **alongside** the current task.

        This is the btw flow: it does not enter the task queue — the agent
        answers concurrently on an isolated toolkit while the main turn keeps
        running.
        """
        task_id = uuid.uuid4().hex[:12]
        handle = TaskHandle(self, task_id, "btw")
        with self._tasks_lock:
            self._tasks[task_id] = handle
        self._send({"op": "btw", "task_id": task_id, "question": question})
        return handle

    def stop(self) -> None:
        """Ask the running turn to stop at the next tool-call boundary."""
        self._send({"op": "stop"})

    def approve(self, decision: str = "allow", reason: str = "") -> None:
        """Resolve a pending command approval (``approval_request`` event).

        ``decision``: ``allow`` (once), ``always`` (persist the pattern) or
        ``deny`` — a denial ``reason`` is handed back to the model as guidance.
        """
        self._send({"op": "approval", "decision": decision, "reason": reason})

    # ------------------------------------------------------------- streaming
    def on_event(self, callback: Callable[[dict], None]) -> None:
        """Register a callback invoked for every session event (bus thread)."""
        self._callbacks.append(callback)

    def events(self, timeout: float | None = None) -> Iterator[dict]:
        """Iterate the live event stream.

        Yields every event dict as it arrives. Ends when the session is closed
        (after draining) or — when ``timeout`` is given — after that many
        seconds pass without an event.
        """
        while True:
            try:
                yield self._events.get(timeout=timeout)
            except queue.Empty:
                return
            if self._closed.is_set() and self._events.empty():
                return

    # ----------------------------------------------------------------- misc
    def describe(self) -> dict:
        """Fetch the host's live view of this session (via control ping)."""
        info = self.runtime.ping()
        for rec in info.get("sessions", []):
            if rec.get("session_id") == self.id:
                return rec
        raise SdkError(f"session {self.id} is not known to the runtime")

    def close(self, timeout: float = 15.0) -> None:
        if self._closed.is_set():
            return
        self.runtime._control({"op": "close_session", "session_id": self.id}, timeout)
        self._closed.set()
        try:
            self.runtime.client.unsubscribe(self._sub_id)
        except Exception:
            pass

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class AgentRuntime:
    """Handle to one agent host process, reached over the event bus.

    Create with :meth:`start` (spawn a fresh background process) or
    :meth:`attach` (join a runtime that is already listening on a bus).
    """

    def __init__(self, runtime_id: str, bus_url: str, api_key: str | None = None,
                 process: subprocess.Popen | None = None):
        self.runtime_id = runtime_id
        self.bus_url = bus_url
        self.process = process
        self.control_topic = f"ssr.rt.{runtime_id}.control"
        self.client = BusClient(
            bus_url, source=f"ssr-sdk:{uuid.uuid4().hex[:6]}", api_key=api_key
        ).connect()
        self._sessions: list[Session] = []

    # ------------------------------------------------------------- spawning
    @classmethod
    def start(
        cls,
        spec: AgentSpec | None = None,
        *,
        python: str = sys.executable,
        ready_timeout: float = 60.0,
        stderr=None,
    ) -> "AgentRuntime":
        """Spawn the background host process for ``spec`` and connect to it.

        The host runs the agent, its sub-agents and — unless ``spec.bus.url``
        points at an existing server — the bus server, all in that one separate
        process. The spec is fed to the host over stdin; the host answers with
        a ``SSR_RT_READY`` line carrying the runtime id and bus URL.
        """
        spec = spec or AgentSpec()
        import os

        env = {**os.environ, **{str(k): str(v) for k, v in (spec.env or {}).items()}}
        if spec.home:
            env["SSR_HOME"] = str(spec.home)
        proc = subprocess.Popen(
            [python, "-m", "ssr.sdk.host"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,  # None → inherit, so srdb links/logs stay visible
            text=True,
            encoding="utf-8",
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(spec.to_dict(), ensure_ascii=False) + "\n")
        proc.stdin.flush()

        ready_box: "queue.Queue[dict]" = queue.Queue()

        def _read_stdout() -> None:
            for line in proc.stdout:
                line = line.strip()
                if line.startswith(READY_MARKER):
                    try:
                        ready_box.put(json.loads(line[len(READY_MARKER):].strip()))
                    except json.JSONDecodeError:
                        continue
            # EOF: the process exited; unblock the waiter with a sentinel.
            ready_box.put({})

        threading.Thread(target=_read_stdout, daemon=True,
                         name="ssr-sdk-host-stdout").start()
        try:
            ready = ready_box.get(timeout=ready_timeout)
        except queue.Empty:
            proc.terminate()
            raise SdkError(f"host process not ready within {ready_timeout}s")
        if not ready.get("runtime_id"):
            code = proc.poll()
            raise SdkError(f"host process exited before becoming ready (code {code})")
        return cls(ready["runtime_id"], ready["bus_url"],
                   api_key=spec.bus.api_key, process=proc)

    @classmethod
    def attach(cls, bus_url: str, runtime_id: str,
               api_key: str | None = None) -> "AgentRuntime":
        """Connect to a runtime that is already serving on ``bus_url``."""
        rt = cls(runtime_id, bus_url, api_key=api_key, process=None)
        rt.ping()  # verify the runtime actually answers
        return rt

    # -------------------------------------------------------------- control
    def _control(self, payload: dict, timeout: float = 30.0) -> dict:
        reply_topic = f"ssr.rt.{self.runtime_id}.reply.{uuid.uuid4().hex}"
        box: "queue.Queue[dict]" = queue.Queue()
        sub = self.client.subscribe(
            reply_topic,
            lambda ev: box.put(ev.payload if isinstance(ev.payload, dict) else {}),
        )
        try:
            self.client.publish(self.control_topic, {**payload, "reply_topic": reply_topic})
            try:
                reply = box.get(timeout=timeout)
            except queue.Empty:
                raise SdkError(
                    f"runtime {self.runtime_id} did not answer '{payload.get('op')}' "
                    f"within {timeout}s"
                )
        finally:
            self.client.unsubscribe(sub)
        if not reply.get("ok"):
            raise SdkError(reply.get("error") or f"control op {payload.get('op')!r} failed")
        return reply

    def ping(self, timeout: float = 15.0) -> dict:
        return self._control({"op": "ping"}, timeout)

    def create_session(self, spec: SessionSpec | None = None,
                       timeout: float = 120.0, **kwargs) -> Session:
        """Create a session (working dir, rules, extra skills/MCP/tools…).

        Pass a :class:`SessionSpec` or its fields as keyword arguments.
        """
        if spec is None:
            spec = SessionSpec(**kwargs)
        elif kwargs:
            raise ValueError("pass either a SessionSpec or keyword fields, not both")
        reply = self._control({"op": "create_session", "spec": spec.to_dict()}, timeout)
        session = Session(self, reply)
        self._sessions.append(session)
        return session

    # ------------------------------------------------------------ lifecycle
    def shutdown(self, timeout: float = 20.0) -> None:
        """Stop the host process gracefully (falls back to terminate/kill)."""
        try:
            self._control({"op": "shutdown"}, timeout=min(timeout, 10.0))
        except Exception:
            pass
        if self.process is not None:
            try:
                self.process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()

    def close(self, shutdown: bool = True) -> None:
        """Close the client; by default also shut the host process down.

        Pass ``shutdown=False`` to leave the runtime serving in the background
        (reattach later with :meth:`attach`).
        """
        if shutdown:
            self.shutdown()
        try:
            self.client.close()
        except Exception:
            pass

    def __enter__(self) -> "AgentRuntime":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def wait_until(predicate: Callable[[], bool], timeout: float = 10.0,
               interval: float = 0.1) -> bool:
    """Poll ``predicate`` until true or ``timeout`` elapses (test helper)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()
