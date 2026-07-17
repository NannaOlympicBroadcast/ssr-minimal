"""Bus-handler action kinds (mcp_tool / shell / python) and config-declared
handlers (``settings.bus_handlers``)."""

from __future__ import annotations

import time
from types import SimpleNamespace

from ssr.config import Settings


def _settings(tmp_path):
    s = Settings(home=tmp_path / "home", project_dir=tmp_path / "proj")
    s.ensure_dirs()
    return s


# ---------------------------------------------------- handler-creation tools
def test_bus_create_handler_tools_build_correct_actions(tmp_path):
    from ssr.agent.tools import ToolKit

    tk = ToolKit(_settings(tmp_path), retriever=None, memory=None)
    captured = []
    tk.agent_instance = SimpleNamespace(
        create_bus_handler=lambda event, once=False, description="", action=None:
            captured.append((event, once, action)) or "hid",
    )
    tk.bus_create_mcp_handler("sensor.motion", "mcp__x__y", '{"a": 1}', "once")
    tk.bus_create_shell_handler("task.done", "echo hi")
    tk.bus_create_python_handler("foo.bar", "x = payload['n']")

    assert [a[2]["kind"] for a in captured] == ["mcp_tool", "shell", "python"]
    assert captured[0][2]["tool"] == "mcp__x__y" and captured[0][2]["args"] == {"a": 1}
    assert captured[0][1] is True  # once
    assert captured[1][2]["command"] == "echo hi" and captured[1][1] is False
    assert captured[2][2]["code"] == "x = payload['n']"


# ---------------------------------------------------- core action execution
def test_run_action_handler_executes_each_kind(tmp_path):
    from ssr.agent.core import SSRAgent
    from ssr.bus.events import BusEvent

    s = _settings(tmp_path)
    emitted, mcp_calls = [], []
    shim = SimpleNamespace(
        settings=s,
        mcp_manager=SimpleNamespace(call_tool=lambda t, a: mcp_calls.append((t, a)) or "ok"),
        toolkit=SimpleNamespace(run_command=lambda c: "ran"),
        bus=SimpleNamespace(),
        _emit=lambda *a, **k: emitted.append((a, k)),
    )
    ev = BusEvent(topic="t.x", payload={"n": 5}, source="src")

    SSRAgent._run_action_handler(
        shim, ev,
        {"kind": "python",
         "code": "open(str(settings.project_dir / 'out.txt'), 'w').write(str(payload['n']))"},
    )
    assert (s.project_dir / "out.txt").read_text() == "5"

    SSRAgent._run_action_handler(shim, ev, {"kind": "mcp_tool", "tool": "mcp__a__b", "args": {"k": 1}})
    assert mcp_calls == [("mcp__a__b", {"k": 1})]

    SSRAgent._run_action_handler(shim, ev, {"kind": "shell", "command": "echo hi"})
    assert emitted  # each kind emits a thinking line


# ------------------------------------------- config-declared (SDK) handlers
def test_settings_bus_handlers_registered_on_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("SSR_SRDB", "0")
    from ssr.agent.core import SSRAgent

    s = _settings(tmp_path)
    marker = s.project_dir / "fired.txt"
    s.bus_handlers = [
        {"event": "demo.fire", "kind": "python",
         "code": f"open({str(marker)!r}, 'w').write(topic)"},
        {"event": "task.*", "kind": "subagent", "prompt": "react", "type": "once"},
    ]
    agent = SSRAgent(s)
    try:
        registered = {h["pattern"]: h for h in agent.bus_handlers()}
        assert set(registered) == {"demo.fire", "task.*"}
        assert registered["demo.fire"]["kind"] == "python"
        assert registered["task.*"]["once"] is True

        # Publishing a matching event actually runs the python action.
        agent.bus.publish("demo.fire", {"x": 1})
        deadline = time.time() + 5.0
        while not marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert marker.read_text() == "demo.fire"
    finally:
        agent.close()
