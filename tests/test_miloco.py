"""Real (no-mock) tests for the Miloco integration (ssr.integrations.miloco).

These exercise the module's own control flow — context-block degradation,
the habit-suggest state machine, the notify-bind store, and the webhook
handler's session pooling / idempotency / timeout behaviour — against a
lightweight in-test stand-in for SSRAgent rather than the real one, since
the real agent needs a live Gemini API key/network to run a turn. That
mirrors how test_mcp.py isolates MCPManager wiring with a real subprocess
but without ever calling the model.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ssr.config import Settings
from ssr.integrations.miloco import (
    MilocoAgentHandler,
    MilocoConfig,
    MilocoTools,
    apply_smart_home_scope,
    dynamic_prompt_blocks,
)


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    home.mkdir()
    proj.mkdir()
    s = Settings(home=home, project_dir=proj, default_model="gemini-3.1-flash-lite")
    s.ensure_dirs()
    return s


@pytest.fixture()
def cfg(tmp_path: Path) -> MilocoConfig:
    # A binary name that can't exist keeps every miloco-cli call in the
    # degrade-gracefully path without touching the network or filesystem
    # outside tmp_path.
    return MilocoConfig(home=tmp_path / "miloco_home", cli_bin="this-cli-does-not-exist-xyz")


# --------------------------------------------------------------- persona/context
def test_dynamic_prompt_blocks_degrades_without_miloco(cfg: MilocoConfig):
    # No miloco-cli, no config.json, no suggestions file: every block is
    # unavailable, so the result is empty rather than raising.
    assert dynamic_prompt_blocks(cfg) == ""


def test_dynamic_prompt_blocks_includes_pending_suggestions(cfg: MilocoConfig):
    cfg.home.mkdir(parents=True, exist_ok=True)
    (cfg.home / "ssr_habit_suggestions.json").write_text(json.dumps([
        {"key": "wake-7am", "title": "早起提醒", "detail": "每天 7 点叫起床", "state": "asked"},
        {"key": "still-pending", "title": "x", "detail": "y", "state": "pending"},
    ]), "utf-8")
    blocks = dynamic_prompt_blocks(cfg)
    assert "wake-7am" in blocks
    assert "早起提醒" in blocks
    # Only 'asked' suggestions are pending-user-response; 'pending' ones
    # haven't been delivered yet and must not show up here.
    assert "still-pending" not in blocks


def test_apply_smart_home_scope_sets_persona_and_context(settings: Settings, cfg: MilocoConfig):
    apply_smart_home_scope(settings, cfg)
    assert "家庭智能管家" in settings.rules_text
    titles = [c["title"] for c in settings.extra_context]
    assert any("Miloco data types" in t for t in titles)
    doc = next(c["text"] for c in settings.extra_context if "Miloco data types" in c["title"])
    assert "RuleAction" in doc  # the bundled reference doc, not an empty stub


def test_apply_smart_home_scope_composes_with_existing_rules(settings: Settings, cfg: MilocoConfig):
    settings.rules_text = "Always answer in English."
    apply_smart_home_scope(settings, cfg)
    assert "Always answer in English." in settings.rules_text
    assert "家庭智能管家" in settings.rules_text


# --------------------------------------------------------------------- tools
def test_habit_suggest_lifecycle(cfg: MilocoConfig):
    tools = MilocoTools(toolkit=None, cfg=cfg)

    assert "ERROR" in tools.miloco_habit_suggest("resolve", "wake-7am", resolution="accepted")

    out = tools.miloco_habit_suggest("propose", "wake-7am", title="早起提醒", detail="每天 7 点")
    assert "pending" in out
    # Re-proposing a still-pending suggestion is a no-op, not a duplicate.
    assert "already pending" in tools.miloco_habit_suggest("propose", "wake-7am", title="早起提醒")

    assert "asked" in tools.miloco_habit_suggest("asked", "wake-7am")
    pending = [s for s in json.loads((cfg.home / "ssr_habit_suggestions.json").read_text("utf-8"))]
    assert pending[0]["state"] == "asked"

    out = tools.miloco_habit_suggest("resolve", "wake-7am", resolution="accepted")
    assert "accepted" in out
    saved = json.loads((cfg.home / "ssr_habit_suggestions.json").read_text("utf-8"))
    assert saved[0]["state"] == "accepted"

    # Once resolved, dynamic_prompt_blocks must stop surfacing it as pending.
    assert "wake-7am" not in dynamic_prompt_blocks(cfg)


def test_habit_suggest_requires_key(cfg: MilocoConfig):
    tools = MilocoTools(toolkit=None, cfg=cfg)
    assert "ERROR" in tools.miloco_habit_suggest("propose", "", title="x")


def test_notify_bind_unbind(cfg: MilocoConfig):
    tools = MilocoTools(toolkit=None, cfg=cfg)
    assert "Bound 'alice'" in tools.miloco_notify_bind("alice")
    out = tools.miloco_notify_bind("bob")
    assert "alice" in out and "bob" in out
    # Binding the same key twice must not duplicate it.
    out = tools.miloco_notify_bind("alice")
    assert out.count("alice") == 1 or json.loads(
        (cfg.home / "ssr_notify_channels.json").read_text("utf-8")
    ).count("alice") == 1

    out = tools.miloco_notify_unbind("alice")
    assert "alice" not in json.loads((cfg.home / "ssr_notify_channels.json").read_text("utf-8"))
    assert "bob" in out

    tools.miloco_notify_unbind(all=True)
    assert json.loads((cfg.home / "ssr_notify_channels.json").read_text("utf-8")) == []


def test_im_push_degrades_without_cli(cfg: MilocoConfig):
    tools = MilocoTools(toolkit=None, cfg=cfg)
    assert "ERROR" in tools.miloco_im_push("hello")
    assert "ERROR" in tools.miloco_im_push("")


def test_tools_callables_are_bound_and_named():
    tools = MilocoTools(toolkit=None)
    names = {fn.__name__ for fn in tools.callables()}
    assert names == {
        "miloco_im_push", "miloco_notify_bind", "miloco_notify_unbind", "miloco_habit_suggest",
    }


# --------------------------------------------------------------------- webhook
class _FakeAgent:
    """Minimal stand-in for SSRAgent: just enough surface for
    MilocoAgentHandler (run/new_session/request_stop/close/settings)."""

    def __init__(self, reply: str = "ok", delay: float = 0.0, error: Exception | None = None):
        self.reply = reply
        self.delay = delay
        self.error = error
        self.settings = SimpleNamespace(rules_text=None)
        self.stopped = False
        self.closed = False
        self.session_title = ""

    def new_session(self, title: str = "") -> str:
        self.session_title = title
        return "sess-1"

    def run(self, message: str) -> str:
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error
        return self.reply

    def request_stop(self) -> bool:
        self.stopped = True
        return True

    def close(self) -> None:
        self.closed = True


def _handler(factory=None, **kw) -> MilocoAgentHandler:
    made: list[_FakeAgent] = []

    def default_factory():
        agent = _FakeAgent()
        made.append(agent)
        return agent

    h = MilocoAgentHandler(factory or default_factory, cfg=MilocoConfig(home=Path("/nonexistent")), **kw)
    h.made = made  # type: ignore[attr-defined]  # test-only bookkeeping
    return h


def test_webhook_unknown_action():
    resp = _handler().handle({"action": "bogus"})
    assert resp["code"] != 0
    assert resp["data"] is None


def test_webhook_agent_requires_message():
    resp = _handler().handle({"action": "agent", "payload": {}})
    assert resp["code"] == 0
    assert resp["data"]["status"] == "error"
    assert resp["data"]["runId"] is None


def test_webhook_agent_ok():
    resp = _handler().handle({"action": "agent", "payload": {"message": "hi", "sessionKey": "main"}})
    assert resp["code"] == 0
    assert resp["message"] == "ok"
    assert resp["data"]["status"] == "ok"
    assert resp["data"]["runId"]
    assert set(resp["data"].keys()) == {"runId", "status"}  # no stray 'error' key on success


def test_webhook_agent_error_propagates():
    h = _handler(lambda: _FakeAgent(error=RuntimeError("boom")))
    resp = h.handle({"action": "agent", "payload": {"message": "hi"}})
    assert resp["data"]["status"] == "error"
    assert "boom" in resp["data"]["error"]


def test_webhook_agent_timeout_requests_stop():
    made: list[_FakeAgent] = []

    def factory():
        agent = _FakeAgent(delay=1.0)
        made.append(agent)
        return agent

    h = _handler(factory)
    resp = h.handle({"action": "agent", "payload": {"message": "hi", "timeoutMs": 50}})
    assert resp["data"]["status"] == "timeout"
    assert made[0].stopped is True


def test_webhook_agent_idempotency_reuses_cached_response():
    calls = {"n": 0}

    def factory():
        calls["n"] += 1
        return _FakeAgent(reply=f"reply-{calls['n']}")

    h = _handler(factory)
    payload = {"message": "hi", "sessionKey": "main", "idempotencyKey": "abc-123"}
    first = h.handle({"action": "agent", "payload": payload})
    second = h.handle({"action": "agent", "payload": payload})
    assert first == second
    assert calls["n"] == 1  # the second call never ran a turn at all


def test_webhook_session_pool_reuses_agent_per_key():
    h = _handler()
    h.handle({"action": "agent", "payload": {"message": "a", "sessionKey": "main"}})
    h.handle({"action": "agent", "payload": {"message": "b", "sessionKey": "main"}})
    h.handle({"action": "agent", "payload": {"message": "c", "sessionKey": "rule"}})
    assert len(h.made) == 2  # one agent for 'main' (reused), one for 'rule'


def test_webhook_session_pool_cap_closes_oldest():
    h = _handler(max_session_agents=2)
    for key in ("a", "b", "c"):
        h.handle({"action": "agent", "payload": {"message": "hi", "sessionKey": key}})
    assert h.made[0].closed is True  # evicted when the 3rd distinct key arrived
    assert h.made[1].closed is False
    assert h.made[2].closed is False


def test_webhook_get_trace_lifecycle():
    h = _handler()
    resp = h.handle({"action": "agent", "payload": {"message": "hi"}})
    run_id = resp["data"]["runId"]

    trace = h.handle({"action": "get_trace", "payload": {"runId": run_id}})
    assert trace["data"]["status"] == "done"
    assert trace["data"]["runStatus"] == "ok"  # the turn's own outcome, distinct from trace status

    # Consumed once: a second poll for the same runId no longer finds it.
    trace_again = h.handle({"action": "get_trace", "payload": {"runId": run_id}})
    assert trace_again["data"]["status"] == "unknown"


def test_webhook_get_trace_unknown_run():
    resp = _handler().handle({"action": "get_trace", "payload": {"runId": "nope"}})
    assert resp["data"]["status"] == "unknown"


def test_webhook_reset_sessions_closes_agents():
    h = _handler()
    h.handle({"action": "agent", "payload": {"message": "hi", "sessionKey": "main"}})
    h.handle({"action": "agent", "payload": {"message": "hi", "sessionKey": "rule"}})
    resp = h.handle({"action": "reset_sessions", "payload": {"sessionKeys": ["main", "rule", "missing"]}})
    assert set(resp["data"]["reset"]) == {"main", "rule", "missing"}
    assert all(a.closed for a in h.made)


def test_webhook_handle_never_raises_on_malformed_body():
    resp = _handler().handle({})
    assert resp["code"] != 0
    resp = _handler().handle({"action": "agent", "payload": "not-a-dict"})
    assert resp["code"] == 0  # payload coerced to {}, treated as missing message
    assert resp["data"]["status"] == "error"
