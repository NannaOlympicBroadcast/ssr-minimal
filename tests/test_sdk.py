"""SDK tests: spec serialisation, settings merging, and the host runtime
driven end-to-end over the bus (in-process with a stubbed model, and as a real
background subprocess for the no-LLM control/handler paths)."""

from __future__ import annotations

import base64
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from ssr.sdk.spec import (
    AgentSpec,
    BusSpec,
    SessionSpec,
    decode_parts,
    encode_parts,
    resolve_tool_spec,
    skill_text,
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------------- specs
def sample_tool(x: str) -> str:
    """A module-level function usable as an agent tool."""
    return x.upper()


def test_resolve_tool_spec_forms():
    assert resolve_tool_spec("os.path:basename") == "os.path:basename"
    assert resolve_tool_spec(sample_tool) == f"{sample_tool.__module__}:sample_tool"
    with pytest.raises(ValueError):
        resolve_tool_spec("no-colon")
    with pytest.raises(ValueError):
        def local_fn():
            pass
        resolve_tool_spec(local_fn)
    with pytest.raises(TypeError):
        resolve_tool_spec(42)


def test_agent_spec_roundtrip(tmp_path):
    spec = AgentSpec(
        name="demo",
        project_dir=str(tmp_path),
        model="gemini-x",
        tools=[sample_tool, "os.path:basename"],
        mcp_servers={"echo": {"command": "python", "args": ["e.py"]}},
        skills=[skill_text("s1", "# body"), str(tmp_path / "skills")],
        context=[{"category": "refs", "title": "t", "text": "x"}],
        handlers=[{"event": "a.b", "kind": "shell", "command": "true"}],
        hooks={"Stop": [{"command": "echo done"}]},
        rules="be brief",
        disabled_tools=["web"],
        auto_approve=False,
        bus=BusSpec(port=9911, api_key="k"),
        env={"FOO": "1"},
    )
    data = spec.to_dict()
    back = AgentSpec.from_dict(data)
    assert back.to_dict() == data
    assert back.tools == [f"{sample_tool.__module__}:sample_tool", "os.path:basename"]
    assert back.bus.serve is True and back.bus.port == 9911
    connected = AgentSpec.from_dict(AgentSpec(bus=BusSpec(url="ws://h:1")).to_dict())
    assert connected.bus.serve is False and connected.bus.url == "ws://h:1"


def test_session_spec_roundtrip():
    spec = SessionSpec(cwd="/x", rules="r", disabled_tools=None, auto_approve=None)
    back = SessionSpec.from_dict(spec.to_dict())
    assert back.disabled_tools is None and back.auto_approve is None
    spec2 = SessionSpec(disabled_tools=["shell"], auto_approve=True)
    back2 = SessionSpec.from_dict(spec2.to_dict())
    assert back2.disabled_tools == ["shell"] and back2.auto_approve is True


def test_encode_and_decode_parts(tmp_path):
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG-bytes")
    doc = tmp_path / "notes.txt"
    doc.write_text("hello", "utf-8")

    wire = encode_parts(
        text="describe this",
        images=[str(img), (b"RAW", "image/jpeg")],
        audio=[b"WAVE"],
        files=[str(doc), ("inline.bin", b"\x00\x01")],
    )
    kinds = [p["type"] for p in wire]
    assert kinds == ["text", "image", "image", "audio", "file", "file"]
    assert base64.b64decode(wire[1]["data"]) == b"\x89PNG-bytes"
    assert wire[2]["mime_type"] == "image/jpeg"
    assert wire[4]["path"] == str(doc)

    upload_dir = tmp_path / "uploads"
    parts = decode_parts(wire, upload_dir)
    assert parts[0] == {"type": "text", "text": "describe this"}
    assert parts[1]["type"] == "image" and parts[1]["data"] == b"\x89PNG-bytes"
    assert parts[3]["type"] == "audio" and parts[3]["data"] == b"WAVE"
    # file-by-path becomes a text reference; inline file is written to disk
    assert str(doc) in parts[4]["text"]
    saved = upload_dir / "inline.bin"
    assert saved.read_bytes() == b"\x00\x01"
    assert str(saved) in parts[5]["text"]


def test_build_session_settings_merge(tmp_path, monkeypatch):
    monkeypatch.setenv("SSR_HOME", str(tmp_path / "home"))
    from ssr.sdk.host import build_session_settings

    agent_spec = AgentSpec(
        project_dir=str(tmp_path / "base"),
        model="agent-model",
        rules="agent rules",
        tools=["os.path:basename"],
        mcp_servers={"a": {"command": "x"}},
        skills=[skill_text("inline", "body"), str(tmp_path / "sk")],
        hooks={"Stop": [{"command": "one"}]},
        disabled_tools=["web"],
        auto_approve=True,
    )
    (tmp_path / "base").mkdir()
    session_spec = SessionSpec(
        cwd=str(tmp_path / "proj"),
        rules="session rules",
        tools=["os.path:dirname"],
        mcp_servers={"b": {"command": "y"}},
        hooks={"Stop": [{"command": "two"}]},
        auto_approve=False,
    )
    (tmp_path / "proj").mkdir()

    s = build_session_settings(agent_spec, session_spec)
    assert s.project_dir == (tmp_path / "proj").resolve()
    assert s.default_model == "agent-model"
    assert "agent rules" in s.rules_text and "session rules" in s.rules_text
    assert s.agent_tools == ["os.path:basename", "os.path:dirname"]
    assert set(s.mcp_servers) == {"a", "b"}
    assert [h["command"] for h in s.extra_hooks["Stop"]] == ["one", "two"]
    assert s.extra_skills == [{"name": "inline", "content": "body"}]
    assert s.extra_skill_dirs == [Path(tmp_path / "sk")]
    assert s.disabled_tools == {"web"}
    assert s.auto_approve is False
    # session cwd default falls back to the agent's project_dir
    s2 = build_session_settings(agent_spec, SessionSpec())
    assert s2.project_dir == (tmp_path / "base").resolve()


# ----------------------------------------------------- in-process host + SDK
@pytest.fixture()
def host_runtime(tmp_path, monkeypatch):
    """A HostRuntime in this process with the LLM call stubbed out.

    The stub replaces only the provider round-trip (`SSRAgent._complete`), the
    same seam test_srdb uses; the bus server, control plane, session workers,
    event streaming and recording all run for real.
    """
    from ssr.agent.core import SSRAgent
    from ssr.sdk.host import HostRuntime

    monkeypatch.setenv("SSR_SRDB", "0")
    monkeypatch.setenv("SSR_HOME", str(tmp_path / "home"))

    calls: list[str] = []

    def fake_complete(self, contents, system_instruction, toolkit, max_iters, tag="ssr"):
        # run_parts may prepend a <retrieved_context> part; the user text is
        # the last text part of the final content.
        last = contents[-1]
        texts = [getattr(p, "text", "") or "" for p in (last.parts or [])]
        text = (texts[-1] if texts else "").strip()
        calls.append(f"{tag}:{text[:60]}")
        if tag == "ssr":
            time.sleep(0.4)  # keep the main turn busy so btw runs alongside
        return f"{tag}-reply:{text[:40]}"

    monkeypatch.setattr(SSRAgent, "_complete", fake_complete)

    spec = AgentSpec(
        project_dir=str(tmp_path / "proj"),
        bus=BusSpec(port=_free_port()),
        rules="test rules",
    )
    (tmp_path / "proj").mkdir()
    host = HostRuntime(spec)
    try:
        yield host, calls
    finally:
        host.shutdown()
        host._outbound.put(None)
        host.client.close()


def test_host_session_task_queue_btw_and_stream(host_runtime):
    from ssr.sdk.client import AgentRuntime

    host, calls = host_runtime
    rt = AgentRuntime.attach(host.bus_url, host.runtime_id)
    try:
        info = rt.ping()
        assert info["ok"] and info["sessions"] == []

        session = rt.create_session(SessionSpec())
        assert session.agent_id and session.id

        seen: list[dict] = []
        session.on_event(seen.append)

        # Two queued tasks run strictly in order; a btw runs alongside task 1.
        t1 = session.add_task("first task")
        t2 = session.add_task("second task")
        btw = session.add_btw("side question")

        assert "btw-reply:" in btw.result(timeout=30)
        r1 = t1.result(timeout=30)
        r2 = t2.result(timeout=30)
        assert r1 == "ssr-reply:first task"
        assert r2 == "ssr-reply:second task"

        # The stub saw the main turns in queue order, and the btw turn ran
        # while task 1 held the worker (calls are appended at turn entry).
        main_calls = [c for c in calls if c.startswith("ssr:")]
        assert main_calls[0].endswith("first task")
        assert main_calls[1].endswith("second task")
        assert any(c.startswith("btw:") for c in calls)

        # The live stream carried the agent's own events plus lifecycle ones.
        types = [e.get("type") for e in seen]
        for expected in ("task_queued", "task_started", "turn_start", "reply", "task_done"):
            assert expected in types, f"missing {expected} in {types}"

        # describe() reflects the host's live view.
        desc = session.describe()
        assert desc["session_id"] == session.id and desc["queued"] == 0

        session.close()
        assert rt.ping()["sessions"] == []
    finally:
        rt.close(shutdown=False)


def test_host_session_rules_and_recording(host_runtime):
    from ssr.sdk.client import AgentRuntime

    host, _calls = host_runtime
    rt = AgentRuntime.attach(host.bus_url, host.runtime_id)
    try:
        session = rt.create_session(SessionSpec(rules="only speak french"))
        runtime = host.sessions[session.id]
        # Rules from the agent spec and the session spec are both loaded.
        rules = runtime.agent.system_instruction()
        assert "test rules" in rules and "only speak french" in rules

        reply = session.run("bonjour", timeout=30)
        assert reply.startswith("ssr-reply:")
        # The turn was recorded to the session store (append-only transcript).
        recorded = runtime.agent.sessions.get(runtime.agent.session_id)
        roles = [t["role"] for t in recorded["turns"]]
        assert roles[:2] == ["user", "assistant"]
        session.close()
    finally:
        rt.close(shutdown=False)


def test_stop_interrupts_running_turn(tmp_path, monkeypatch):
    from ssr.agent.core import SSRAgent
    from ssr.sdk.client import AgentRuntime
    from ssr.sdk.host import HostRuntime

    monkeypatch.setenv("SSR_SRDB", "0")
    monkeypatch.setenv("SSR_HOME", str(tmp_path / "home"))

    def slow_complete(self, contents, system_instruction, toolkit, max_iters, tag="ssr"):
        # Cooperative loop honouring should_stop, like the real provider loop.
        for _ in range(100):
            if self.should_stop(tag):
                return "stopped"
            time.sleep(0.05)
        return "finished"

    monkeypatch.setattr(SSRAgent, "_complete", slow_complete)
    host = HostRuntime(AgentSpec(project_dir=str(tmp_path), bus=BusSpec(port=_free_port())))
    rt = AgentRuntime.attach(host.bus_url, host.runtime_id)
    try:
        session = rt.create_session(SessionSpec())
        task = session.add_task("long running")
        # Wait until the turn is actually running, then stop it.
        deadline = time.time() + 10
        while time.time() < deadline and not host.sessions[session.id].agent.is_busy():
            time.sleep(0.05)
        session.stop()
        assert task.result(timeout=15) == "stopped"
    finally:
        rt.close(shutdown=False)
        host.shutdown()
        host._outbound.put(None)
        host.client.close()


def test_remote_approval_roundtrip(tmp_path, monkeypatch):
    """auto_approve=False routes run_command approval over the event stream."""
    from ssr.agent.core import SSRAgent
    from ssr.sdk.client import AgentRuntime
    from ssr.sdk.host import HostRuntime

    monkeypatch.setenv("SSR_SRDB", "0")
    monkeypatch.setenv("SSR_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SSR_AUTO_APPROVE", raising=False)

    def command_complete(self, contents, system_instruction, toolkit, max_iters, tag="ssr"):
        # Drive the toolkit like the model would: run a command needing approval.
        return toolkit.run_command("printf approved-ran")

    monkeypatch.setattr(SSRAgent, "_complete", command_complete)
    host = HostRuntime(AgentSpec(project_dir=str(tmp_path), bus=BusSpec(port=_free_port()),
                                 auto_approve=False))
    rt = AgentRuntime.attach(host.bus_url, host.runtime_id)
    try:
        session = rt.create_session(SessionSpec())

        approvals: list[dict] = []
        done = threading.Event()

        def on_event(ev):
            if ev.get("type") == "approval_request":
                approvals.append(ev)
                done.set()

        session.on_event(on_event)
        task = session.add_task("run it")
        assert done.wait(15), "no approval_request event arrived"
        assert "printf approved-ran" in approvals[0]["command"]
        session.approve("allow")
        out = task.result(timeout=15)
        assert "approved-ran" in out and out.startswith("exit=0")

        # Denial with a reason is handed back to the model as guidance.
        done.clear()
        task2 = session.add_task("run it again")
        assert done.wait(15)
        session.approve("deny", reason="use ls instead")
        out2 = task2.result(timeout=15)
        assert "DENIED" in out2 and "use ls instead" in out2
    finally:
        rt.close(shutdown=False)
        host.shutdown()
        host._outbound.put(None)
        host.client.close()


# ------------------------------------------------------- real subprocess E2E
def test_subprocess_runtime_end_to_end(tmp_path):
    """Spawn the real background host process and drive it over the bus.

    No LLM turn runs: this covers process boot (ready line), the control
    plane, session creation with config-declared bus handlers, handler firing
    from an externally published event, and shutdown.
    """
    from ssr.sdk.client import AgentRuntime, wait_until

    marker = tmp_path / "proj" / "fired.txt"
    (tmp_path / "proj").mkdir()
    repo_root = str(Path(__file__).resolve().parent.parent)
    spec = AgentSpec(
        project_dir=str(tmp_path / "proj"),
        home=str(tmp_path / "home"),
        bus=BusSpec(port=_free_port()),
        env={
            "PYTHONPATH": repo_root + os.pathsep + os.environ.get("PYTHONPATH", ""),
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
        },
    )
    rt = AgentRuntime.start(spec, ready_timeout=120)
    try:
        assert rt.process is not None and rt.process.poll() is None
        info = rt.ping()
        assert info["ok"] and info["runtime_id"] == rt.runtime_id

        session = rt.create_session(SessionSpec(handlers=[{
            "event": "demo.go",
            "kind": "python",
            "code": "open(str(settings.project_dir / 'fired.txt'), 'w').write(topic)",
        }]))
        assert session.srdb_link and session.srdb_link.startswith("tcp://")

        described = rt.ping()["sessions"]
        assert [s["session_id"] for s in described] == [session.id]

        # Fire the handler from outside: publish onto the runtime's bus.
        rt.client.publish("demo.go", {"n": 1})
        fired = wait_until(
            lambda: marker.exists() and marker.read_text() == "demo.go", timeout=20
        )
        assert fired, "bus handler did not fire"

        session.close()
    finally:
        rt.close()  # graceful shutdown, then terminate as fallback
    assert rt.process.poll() is not None, "host process should have exited"
