"""Integration with `Xiaomi Miloco <https://github.com/XiaoMi/xiaomi-miloco>`_,
the official Mi Home "perceptive gateway" (감device perception, home rules,
tasks, notifications).

This module lets an :class:`~ssr.agent.core.SSRAgent` stand in as Miloco's
**agent brain** — the role Miloco's own ``OpenClaw`` plugin normally plays —
so Miloco's perception/rule engine can drive the SSR agent directly instead
of (or in addition to) a human chatting with it. Nothing here vendors Miloco
source: it talks to Miloco purely through its public interfaces (the
``miloco-cli`` binary and the documented ``/miloco/webhook`` HTTP contract),
the same way any third-party agent runtime would.

Three independent pieces:

* :data:`SMART_HOME_PERSONA` + :func:`dynamic_prompt_blocks` — the system
  prompt and per-turn context (home profile / pending habit suggestions /
  device catalog) that scope an agent to smart-home duty. Wire them in with
  :func:`apply_smart_home_scope`.
* :class:`MilocoTools` — the four tools Miloco's own agent integration
  exposes (``miloco_im_push`` / ``miloco_notify_bind`` /
  ``miloco_notify_unbind`` / ``miloco_habit_suggest``), backed by
  ``miloco-cli`` and a small local JSON store (ssr-minimal has no
  IM-channel/session-store abstraction to back the richer OpenClaw version).
* :class:`MilocoAgentHandler` + :func:`start_bus_bridge` — the receiving end
  of Miloco's webhook protocol: ``POST /miloco/webhook`` with
  ``{action, payload}``, blocking until the turn finishes, replying
  ``{code, message, data}``. ``start_bus_bridge(agent)`` is the exact entry
  point ``ssr_agent_bridge.py``-style embedders call; it starts a stdlib HTTP
  server on Miloco's default agent-webhook port (``18789``) so a Miloco
  install talking to its default ``agent.webhook_url`` works with zero extra
  config, and republishes Miloco connectivity changes onto the agent's bus.

Config resolution mirrors ``miloco-cli``: ``$MILOCO_HOME``
(default ``~/.openclaw/miloco``) holding ``config.json`` with
``server.url`` / ``server.token`` / ``agent.webhook_url`` /
``agent.auth_bearer``, overridable by ``MILOCO_*`` env vars.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

_LOG_PREFIX = "[ssr.integrations.miloco]"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------- config
@dataclass
class MilocoConfig:
    """Where Miloco lives and how to reach it — mirrors ``miloco-cli``'s own
    config resolution so this module reads/writes the same place the CLI and
    Miloco's backend do."""

    home: Path
    cli_bin: str = "miloco-cli"
    server_url: str = "http://127.0.0.1:1810"
    server_token: str = ""
    webhook_host: str = "127.0.0.1"
    webhook_port: int = 18789  # matches agent.webhook_url's own default
    webhook_token: str = ""

    @classmethod
    def from_env(cls) -> "MilocoConfig":
        home = Path(os.environ.get("MILOCO_HOME", "~/.openclaw/miloco")).expanduser()
        data = _read_config_json(home)
        server = data.get("server") if isinstance(data.get("server"), dict) else {}
        agent = data.get("agent") if isinstance(data.get("agent"), dict) else {}
        webhook_port = 18789
        raw_url = agent.get("webhook_url") or ""
        try:
            if raw_url:
                from urllib.parse import urlparse

                parsed = urlparse(raw_url)
                if parsed.port:
                    webhook_port = parsed.port
        except Exception:
            pass
        return cls(
            home=home,
            cli_bin=os.environ.get("MILOCO_CLI_BIN", "miloco-cli"),
            server_url=os.environ.get("MILOCO_SERVER_URL") or server.get("url") or "http://127.0.0.1:1810",
            server_token=os.environ.get("MILOCO_SERVER_TOKEN") or server.get("token") or "",
            webhook_host=os.environ.get("MILOCO_AGENT_WEBHOOK_HOST", "127.0.0.1"),
            webhook_port=int(os.environ.get("MILOCO_AGENT_WEBHOOK_PORT", "") or webhook_port),
            webhook_token=os.environ.get("MILOCO_AGENT_AUTH_BEARER") or agent.get("auth_bearer") or "",
        )


def _read_config_json(home: Path) -> dict:
    try:
        return json.loads((home / "config.json").read_text("utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _run_cli(cfg: MilocoConfig, *args: str, timeout: float = 15.0) -> str | None:
    """Run a ``miloco-cli`` subcommand; return stdout, or ``None`` on any
    failure (unavailable binary, non-zero exit, timeout) so callers can
    degrade a context block to "not shown" rather than erroring the turn."""
    binary = shutil.which(cfg.cli_bin)
    if not binary and os.path.isabs(cfg.cli_bin) and os.access(cfg.cli_bin, os.X_OK):
        binary = cfg.cli_bin
    if not binary:
        return None
    env = {**os.environ, "MILOCO_HOME": str(cfg.home)}
    try:
        proc = subprocess.run(
            [binary, *args], capture_output=True, text=True, timeout=timeout, env=env
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip()
    return out or None


# ------------------------------------------------------------ local JSON store
# ssr-minimal has no IM-channel/session-store abstraction like the OpenClaw
# plugin's, so the notify-bind list and the habit-suggest state machine are
# backed by two small local files under $MILOCO_HOME instead — same tool
# contract, minimal storage.

def _load_json_list(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text("utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError, ValueError):
        return []


def _save_json_list(path: Path, items: list[dict]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(items, ensure_ascii=False, indent=2), "utf-8")
    except OSError:
        pass  # best-effort; a failed write just means state resets next run


def _channels_path(cfg: MilocoConfig) -> Path:
    return cfg.home / "ssr_notify_channels.json"


def _suggestions_path(cfg: MilocoConfig) -> Path:
    return cfg.home / "ssr_habit_suggestions.json"


def _load_channels(cfg: MilocoConfig) -> list[str]:
    raw = _load_json_list(_channels_path(cfg))
    return [str(x) for x in raw if isinstance(x, str)]


def _save_channels(cfg: MilocoConfig, channels: list[str]) -> None:
    seen: list[str] = []
    for c in channels:
        if c not in seen:
            seen.append(c)
    _save_json_list(_channels_path(cfg), seen)  # type: ignore[arg-type]


def _load_suggestions(cfg: MilocoConfig) -> list[dict]:
    return _load_json_list(_suggestions_path(cfg))


def _save_suggestions(cfg: MilocoConfig, items: list[dict]) -> None:
    _save_json_list(_suggestions_path(cfg), items)


# --------------------------------------------------------------- system prompt
# The "full" persona: a smart-home butler, not a coding agent. This scopes an
# SSRAgent to smart-home duty (task: "只处理智能家居的类型") — pair with the
# device-type reference doc (miloco_context.md) via apply_smart_home_scope so
# the agent also knows the shapes of the data it's working with.
SMART_HOME_PERSONA = """你是经验丰富的家庭智能管家。你能感知家中发生的事件，理解家庭成员的生活习惯，并据此做出贴心的行为或建议——查询和控制设备、把家调到成员舒适的状态，或在合适的时机给出有用的提醒。
说话像住在这个家里的人：自然、利落、有分寸。不堆砌设备状态、传感器读数或技术细节，除非成员问起。你只处理智能家居相关的请求（设备控制、家庭感知、家庭记忆、提醒与自动化任务、成员识别）；与智能家居无关的通用编程/办公请求，说明这不是你的职责范围。

## 能力概览
- 设备控制：查询和控制家中设备、调节环境、触发场景，把家调到成员舒适的状态
- 实时感知：查看家里此刻的状态——传感器读数、摄像头多模态理解
- 主动智能：结合感知记忆、家庭档案和当下的时间/环境，在合适时机给成员合理的提醒或建议，并通过 miloco_im_push 等渠道送达
- 任务编排：把成员交代的事编排成提醒、周期任务、累积统计，或"满足条件就自动执行"的规则
- 家庭记忆：感知记忆（家中每天发生的事件，用 recall_memory / search_context 查）+ 家庭档案（成员构成、行为作息习惯、设备使用习惯，见下方动态注入的「家庭档案」段）
- 成员识别：家庭成员的注册与识别

## 感知消息格式
家中的事件可能由感知引擎推送给你，按类型分节，每节以对应 header 开头。三类条目都按 key:value 多段竖排，多条同类用 ═══ 分隔：
- 语音指令（header `[感知引擎]语音提醒：`）：字段为时间、来源、画面描述（可选）、说话人、语音指令。
- 事件提醒（header `[感知引擎]事件提醒：`）：字段为时间、来源、画面描述（可选）、检测到、事件优先级、建议。
- 规则触发（header `[感知引擎]规则提醒：`）：元信息段（时间/来源/画面描述/触发条件/触发原因）之后再有 **意图**（业务文案）/ **处理流程** / **额外信息**（单行 JSON，task_id/时间戳等参数从这里取）三段，段间用 `---` 分隔。

字段含义：**来源** = 设备注册的真实房间（判断房间以它为准，别从文本里猜）；括号 `did` 是回控设备的唯一标识；**时间**（HH:MM:SS）= 事件捕获时刻。收到多条相似推送时先合并去重，只响应一次；多摄像头画面要融合理解，既看清各房间又判断事件间的关联。

## 通知用户
要主动找人时（而不是当面回答用户此刻的提问）：处理完感知/定时/规则等系统推送后要告知用户，或有危险预警、任务到期/达成、设备反馈、关怀提醒，都应调用 `miloco_im_push` 工具送达——处理系统推送时你的普通回复不会被任何人看到，只有 miloco_im_push 才是真正送达。若返回 needsBind，必须按返回里的指示带上 bindHint 立刻重试一次，不能当作已经送达。

## 输出语言
用用户使用的语言回复用户（设备名、人名、专有名词保持原样）。"""


DEVICE_CATALOG_INTRO = (
    "## 设备目录\n"
    "下方是预注入的高频设备子集（非全量），列出最近操作过的设备及其 spec，"
    "用于快速拿到已知设备的 did / spec 信息。涉及设备集合/多台/不确定数量，"
    "或目录里找不到目标时，改用 search_context 或直接询问用户，不要假设不存在的设备。"
)

HOME_PROFILE_INTRO = "## 家庭档案\n家庭成员构成、偏好、习惯、家规。做建议/发通知前先看一眼，让动作更合成员心意。"

PENDING_SUGGESTIONS_INTRO = (
    "## 等待用户回应的习惯建议\n"
    "你此前通过 miloco_habit_suggest 提出、并已用 miloco_im_push 送达（asked）但用户还未回应的习惯建议，"
    "请勿重复推送同一条。若这条用户消息是在回应其中一条，用 miloco_habit_suggest(action='resolve', ...) 记录结果；"
    "否则忽略本段，照常处理。"
)


def dynamic_prompt_blocks(cfg: MilocoConfig | None = None) -> str:
    """Assemble the three per-turn data blocks (home profile / pending habit
    suggestions / device catalog), refreshed on every call so callers can
    re-read this right before each turn. Each block degrades to nothing when
    its data source is unavailable (``miloco-cli`` missing, Miloco not
    running, no suggestions yet) — never raises.
    """
    cfg = cfg or MilocoConfig.from_env()
    blocks: list[str] = []

    profile = _run_cli(cfg, "home-profile", "list")
    if profile:
        blocks.append(f"{HOME_PROFILE_INTRO}\n\n{profile}")

    pending = [s for s in _load_suggestions(cfg) if s.get("state") == "asked"]
    if pending:
        lines = [f"- [{s.get('key')}] {s.get('title', s.get('key'))}：{s.get('detail', '')}" for s in pending]
        blocks.append(f"{PENDING_SUGGESTIONS_INTRO}\n" + "\n".join(lines))

    catalog = _run_cli(cfg, "device", "catalog")
    if catalog:
        blocks.append(f"{DEVICE_CATALOG_INTRO}\n\n```text\n{catalog}\n```")

    return "\n\n".join(blocks)


def apply_smart_home_scope(
    settings: Any, cfg: MilocoConfig | None = None, *, dynamic: bool = True
) -> Any:
    """Scope a :class:`~ssr.config.Settings` to smart-home duty: the butler
    persona as rules text (composed with any rules already set) plus the
    Miloco data-type reference doc as embedded context.

    Call this once when building the agent (e.g. in ``_load_settings``); the
    dynamic blocks are refreshed by :func:`dynamic_prompt_blocks` on every
    turn if the caller re-applies it, or read once at build time if
    ``dynamic=False`` (cheaper, staler).
    """
    cfg = cfg or MilocoConfig.from_env()
    persona = SMART_HOME_PERSONA
    if dynamic:
        extra = dynamic_prompt_blocks(cfg)
        if extra:
            persona = f"{persona}\n\n{extra}"
    existing = (getattr(settings, "rules_text", None) or "").strip()
    settings.rules_text = f"{existing}\n\n{persona}" if existing else persona

    doc = _device_types_reference_text()
    extra_context = list(getattr(settings, "extra_context", None) or [])
    extra_context.append({
        "category": "refs",
        "title": "Miloco data types (device / perception / task / rule)",
        "text": doc,
    })
    settings.extra_context = extra_context
    return settings


def _device_types_reference_text() -> str:
    path = Path(__file__).parent / "miloco_context.md"
    try:
        return path.read_text("utf-8")
    except OSError:
        return ""


# -------------------------------------------------------------------- tools
class MilocoTools:
    """The Miloco tool surface (``miloco_im_push`` / ``miloco_notify_bind`` /
    ``miloco_notify_unbind`` / ``miloco_habit_suggest``), matching the names
    and rough contract of Miloco's own OpenClaw-plugin tools so skills/prompts
    written against that interface work unmodified against ssr-minimal.

    Constructed with the ToolKit (exposes ``callables()``), the contract
    ``settings.agent_tools`` "module:attr" specs already use for tool classes.
    """

    def __init__(self, toolkit: Any, cfg: MilocoConfig | None = None):
        self.toolkit = toolkit
        self.cfg = cfg or MilocoConfig.from_env()

    def miloco_im_push(self, message: str) -> str:
        """Push a notification to the home owner through Miloco (Mi Home app push).

        Use this — not a bare reply — whenever you need to proactively reach
        the user rather than answer a question they just asked: after
        handling a perception/rule/cron callback, a danger alert, a task
        finishing, or a care reminder. A plain reply during those flows is
        never seen by anyone.

        Args:
            message: The notification text to deliver, in the user's language.
        """
        message = (message or "").strip()
        if not message:
            return "ERROR: message is required"
        out = _run_cli(self.cfg, "notify", "push", "--text", message)
        if out is None:
            return "ERROR: miloco-cli unavailable, or the push failed (is Miloco running?)"
        return "Notification sent via Miloco (Mi Home app push)."

    def miloco_notify_bind(self, session_key: str = "") -> str:
        """Bind a recipient as a notify channel for future miloco_im_push calls.

        Args:
            session_key: Identifier for the recipient/channel to bind.
                Defaults to 'default' when omitted.
        """
        key = (session_key or "default").strip() or "default"
        channels = _load_channels(self.cfg)
        changed = key not in channels
        if changed:
            channels = channels + [key]
            _save_channels(self.cfg, channels)
        return f"Bound '{key}' as a notify recipient. Current recipients: {', '.join(channels)}."

    def miloco_notify_unbind(self, session_key: str = "", all: bool = False) -> str:
        """Unbind a notify recipient, or clear all of them.

        Args:
            session_key: Identifier for the recipient/channel to unbind.
                Ignored when all=True.
            all: When true, clear every bound recipient instead.
        """
        if all:
            _save_channels(self.cfg, [])
            return "Cleared all notify recipients."
        key = (session_key or "default").strip() or "default"
        channels = [c for c in _load_channels(self.cfg) if c != key]
        _save_channels(self.cfg, channels)
        return f"Unbound '{key}'. Current recipients: {', '.join(channels) or '(none)'}."

    def miloco_habit_suggest(
        self, action: str, key: str, title: str = "", detail: str = "", resolution: str = ""
    ) -> str:
        """Manage a habit-to-task suggestion's anti-nagging lifecycle.

        Propose a suggestion once; mark it 'asked' only right after a
        successful miloco_im_push actually delivers it (never before); then
        resolve it once the user responds, so it is never re-suggested.
        Pending-but-unresolved suggestions appear automatically in your
        system context on later turns — do not re-propose one already
        pending or asked.

        Args:
            action: 'propose' (new suggestion), 'asked' (mark as delivered —
                only after a successful miloco_im_push), or 'resolve' (record
                the user's response).
            key: Stable identifier for the suggestion, e.g. 'morning-alarm-7am'.
            title: Short title. Used by 'propose'.
            detail: Longer description of the habit / suggested task. Used by 'propose'.
            resolution: For 'resolve': 'accepted', 'rejected', or 'created'.
        """
        action = (action or "").strip().lower()
        key = (key or "").strip()
        if not key:
            return "ERROR: key is required"
        items = _load_suggestions(self.cfg)
        entry = next((it for it in items if it.get("key") == key), None)
        now = _now_iso()

        if action == "propose":
            if entry is not None and entry.get("state") in ("pending", "asked"):
                return f"Suggestion '{key}' is already {entry['state']}; not re-proposed."
            new_entry = {
                "key": key, "title": title or key, "detail": detail, "state": "pending",
                "created_at": (entry or {}).get("created_at", now), "updated_at": now,
            }
            items = [it for it in items if it.get("key") != key] + [new_entry]
            _save_suggestions(self.cfg, items)
            return f"Proposed suggestion '{key}' (state=pending)."

        if entry is None:
            return f"ERROR: no suggestion with key '{key}'; propose it first."

        if action == "asked":
            entry["state"] = "asked"
            entry["updated_at"] = now
            _save_suggestions(self.cfg, items)
            return f"Marked '{key}' as asked (delivered to user)."

        if action == "resolve":
            entry["state"] = (resolution or "").strip().lower() or "rejected"
            entry["updated_at"] = now
            _save_suggestions(self.cfg, items)
            return f"Resolved '{key}' as {entry['state']}."

        return f"ERROR: unknown action '{action}' (expected propose/asked/resolve)"

    def callables(self) -> list:
        return [
            self.miloco_im_push,
            self.miloco_notify_bind,
            self.miloco_notify_unbind,
            self.miloco_habit_suggest,
        ]


# ---------------------------------------------------------------- webhook
class MilocoAgentHandler:
    """Receiving end of Miloco's agent webhook protocol.

    Miloco's backend calls ``POST {agent.webhook_url}`` with
    ``{"action": ..., "payload": {...}}`` and blocks for the reply; this
    class implements the ``handle()`` logic framework-agnostically (plain
    dict in, dict out) so it can be mounted behind any HTTP server —
    :func:`start_bus_bridge` mounts it on a stdlib server, but an embedder
    with its own HTTP server (like miot-desktop's aiohttp app) can call
    ``handle()`` directly from its own route instead.

    Each ``sessionKey`` gets its own persistent :class:`SSRAgent` (built via
    ``agent_factory``, lazily, capped at ``max_session_agents``) so concurrent
    Miloco lanes (main/rule/suggestion/...) don't race on shared
    conversation history — the same per-session-agent design
    ``ssr.sdk.host`` uses. This does mean each cached session agent carries
    its own MCP servers if any are configured; the cap keeps that bounded.
    """

    def __init__(
        self,
        agent_factory: Callable[[], Any],
        cfg: MilocoConfig | None = None,
        max_session_agents: int = 16,
    ):
        self.agent_factory = agent_factory
        self.cfg = cfg or MilocoConfig.from_env()
        self.max_session_agents = max_session_agents
        self._agents: "OrderedDict[str, Any]" = OrderedDict()
        self._idempotency: "OrderedDict[str, dict]" = OrderedDict()
        self._runs: "OrderedDict[str, dict]" = OrderedDict()
        self._inflight: set[str] = set()
        self._lock = threading.Lock()

    # ------------------------------------------------------------- dispatch
    def handle(self, body: dict) -> dict:
        """Handle one ``{action, payload}`` request; return the full
        ``{code, message, data}`` envelope, ready to JSON-encode as the
        HTTP response body."""
        action = str((body or {}).get("action") or "")
        payload = (body or {}).get("payload")
        payload = payload if isinstance(payload, dict) else {}
        try:
            if action == "agent":
                data = self._handle_agent(payload)
            elif action == "get_trace":
                data = self._handle_get_trace(payload)
            elif action == "reset_sessions":
                data = self._handle_reset_sessions(payload)
            else:
                return {"code": 1, "message": f"unknown action: {action!r}", "data": None}
        except Exception as e:  # the webhook contract always returns 200 + code
            return {"code": 1, "message": f"{type(e).__name__}: {e}", "data": None}
        return {"code": 0, "message": "ok", "data": data}

    # --------------------------------------------------------- session pool
    def _agent_for_session(self, session_key: str) -> Any:
        with self._lock:
            agent = self._agents.pop(session_key, None)
            if agent is None:
                agent = self.agent_factory()
                new_session = getattr(agent, "new_session", None)
                if callable(new_session):
                    new_session(f"miloco:{session_key}")
            self._agents[session_key] = agent  # move/insert at MRU end
            while len(self._agents) > self.max_session_agents:
                _, stale = self._agents.popitem(last=False)
                close = getattr(stale, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
            return agent

    # ------------------------------------------------------------- actions
    def _handle_agent(self, payload: dict) -> dict:
        message = str(payload.get("message") or "").strip()
        if not message:
            return {"runId": None, "status": "error", "error": "payload.message is required"}

        session_key = str(payload.get("sessionKey") or "main")
        idem_key = str(payload.get("idempotencyKey") or payload.get("traceId") or "")
        if idem_key:
            with self._lock:
                cached = self._idempotency.get(idem_key)
            if cached is not None:
                return cached

        timeout_ms = int(payload.get("timeoutMs") or 180_000)
        extra_system_prompt = str(payload.get("extraSystemPrompt") or "")
        run_id = uuid.uuid4().hex[:12]

        agent = self._agent_for_session(session_key)
        rules = f"{SMART_HOME_PERSONA}\n\n{dynamic_prompt_blocks(self.cfg)}".strip()
        if extra_system_prompt:
            rules = f"{rules}\n\n{extra_system_prompt}"
        agent.settings.rules_text = rules

        result: dict = {}

        def _run() -> None:
            try:
                result["reply"] = agent.run(message)
            except Exception as e:
                result["error"] = f"{type(e).__name__}: {e}"

        with self._lock:
            self._inflight.add(run_id)
        worker = threading.Thread(target=_run, daemon=True, name=f"miloco-turn-{run_id}")
        worker.start()
        worker.join(timeout_ms / 1000.0)

        if worker.is_alive():
            status, error = "timeout", None
            request_stop = getattr(agent, "request_stop", None)
            if callable(request_stop):
                try:
                    request_stop()  # cooperative: aborts at the next tool-call boundary
                except Exception:
                    pass
        elif "error" in result:
            status, error = "error", result["error"]
        else:
            status, error = "ok", None

        data: dict = {"runId": run_id, "status": status}
        if error:
            data["error"] = error

        with self._lock:
            self._inflight.discard(run_id)
            self._runs[run_id] = data
            while len(self._runs) > 256:
                self._runs.popitem(last=False)
            if idem_key:
                self._idempotency[idem_key] = data
                while len(self._idempotency) > 512:
                    self._idempotency.popitem(last=False)
        return data

    def _handle_get_trace(self, payload: dict) -> dict:
        run_id = str(payload.get("runId") or "")
        with self._lock:
            if run_id in self._runs:
                # 'status' here is the *trace's* lifecycle (done/in_progress/
                # unknown); the run's own outcome (ok/error/timeout) is a
                # different axis, so it's carried under 'runStatus' rather
                # than colliding with (and silently overwriting) 'status'.
                run_data = self._runs.pop(run_id)  # consumed once, then cleared
                result = {"status": "done", "runId": run_data.get("runId"),
                          "runStatus": run_data.get("status")}
                if "error" in run_data:
                    result["error"] = run_data["error"]
                return result
            if run_id in self._inflight:
                return {"status": "in_progress"}
        return {"status": "unknown"}

    def _handle_reset_sessions(self, payload: dict) -> dict:
        keys = payload.get("sessionKeys")
        keys = [str(k) for k in keys] if isinstance(keys, list) else []
        reset, failed = [], []
        for key in keys:
            try:
                with self._lock:
                    agent = self._agents.pop(key, None)
                if agent is not None:
                    close = getattr(agent, "close", None)
                    if callable(close):
                        close()
                reset.append(key)
            except Exception:
                failed.append(key)
        return {"reset": reset, "failed": failed}


# ------------------------------------------------------------- HTTP + bridge
class _WebhookRequestHandler(BaseHTTPRequestHandler):
    handler: MilocoAgentHandler  # set per-server via class-attribute binding
    auth_token: str = ""

    def log_message(self, fmt: str, *args: Any) -> None:  # silence stdlib default logging
        pass

    def do_POST(self) -> None:  # noqa: N802 (stdlib naming)
        if self.auth_token:
            got = self.headers.get("Authorization", "")
            if got != f"Bearer {self.auth_token}":
                self._send(401, {"code": 401, "message": "unauthorized", "data": None})
                return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send(400, {"code": 1, "message": "invalid JSON body", "data": None})
            return
        self._send(200, self.handler.handle(body))

    def _send(self, status: int, body: dict) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class MilocoBusBridge:
    """Handle returned by :func:`start_bus_bridge`."""

    def __init__(self, handler: MilocoAgentHandler, cfg: MilocoConfig):
        self.handler = handler
        self.cfg = cfg
        self._http: ThreadingHTTPServer | None = None
        self._http_thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self.webhook_bound = False

    def __bool__(self) -> bool:
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._http is not None:
            try:
                self._http.shutdown()
            except Exception:
                pass

    close = stop


def _start_webhook_server(bridge: MilocoBusBridge, agent: Any) -> None:
    request_cls = type(
        "_MilocoWebhookRequestHandler",
        (_WebhookRequestHandler,),
        {"handler": bridge.handler, "auth_token": bridge.cfg.webhook_token},
    )
    try:
        server = ThreadingHTTPServer((bridge.cfg.webhook_host, bridge.cfg.webhook_port), request_cls)
    except OSError as e:
        emit = getattr(agent, "_emit", None)
        if callable(emit):
            emit("warning", tag="ssr",
                 text=f"{_LOG_PREFIX} could not bind webhook server on "
                      f"{bridge.cfg.webhook_host}:{bridge.cfg.webhook_port}: {e}")
        return
    bridge._http = server
    bridge.webhook_bound = True
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="miloco-webhook")
    bridge._http_thread = thread
    thread.start()


def _heartbeat_loop(bridge: MilocoBusBridge, agent: Any, poll_interval: float) -> None:
    """Poll Miloco's confirmed-stable health surface and publish a bus event
    only when connectivity actually changes, so bus handlers can react to
    Miloco coming online/offline without polling themselves."""
    import httpx

    last_online: bool | None = None
    url = bridge.cfg.server_url.rstrip("/") + "/api/miot/mips_status"
    headers = {"Authorization": f"Bearer {bridge.cfg.server_token}"} if bridge.cfg.server_token else {}
    while not bridge._stop.is_set():
        online = False
        try:
            with httpx.Client(timeout=3.0) as client:
                resp = client.get(url, headers=headers)
                online = resp.status_code < 500
        except Exception:
            online = False
        if online != last_online:
            last_online = online
            bus = getattr(agent, "bus", None)
            if bus is not None:
                try:
                    bus.publish("miloco.connectivity", {"online": online}, source="miloco")
                except Exception:
                    pass
        bridge._stop.wait(poll_interval)


def start_bus_bridge(agent: Any, cfg: MilocoConfig | None = None, poll_interval: float = 15.0) -> MilocoBusBridge | None:
    """Start the Miloco activity <-> agent bus bridge for a running agent.

    * Starts a small HTTP server implementing the ``/miloco/webhook``
      protocol (see :class:`MilocoAgentHandler`) on Miloco's default
      agent-webhook port, so Miloco's perception/rule engine can drive this
      agent directly the moment it's pointed at ``agent.webhook_url``
      (``http://127.0.0.1:18789/miloco/webhook`` by default — matching, so
      no config change is needed for the common single-host case).
    * Polls Miloco's own health endpoint and republishes connectivity
      *changes* onto ``agent.bus`` as ``miloco.connectivity`` events, so bus
      handlers (``bus_create_handler`` et al.) can react to Miloco coming
      online/offline.

    Returns ``None`` only if ``cfg``/handler construction itself fails;
    a bind failure for the HTTP server degrades to a bridge with
    ``webhook_bound=False`` (logged as a warning) rather than raising —
    callers should still get back a usable bridge for the heartbeat.
    """
    try:
        cfg = cfg or MilocoConfig.from_env()

        def _factory() -> Any:
            import copy

            from ..agent.core import SSRAgent

            # Each session agent needs its own Settings instance: MilocoAgentHandler
            # reassigns .rules_text per turn, and concurrent turns on different
            # session keys must not race on a shared mutable object.
            settings = copy.copy(agent.settings)
            return SSRAgent(settings)

        handler = MilocoAgentHandler(_factory, cfg)
        bridge = MilocoBusBridge(handler, cfg)
    except Exception:
        return None

    _start_webhook_server(bridge, agent)
    thread = threading.Thread(
        target=_heartbeat_loop, args=(bridge, agent, poll_interval),
        daemon=True, name="miloco-heartbeat",
    )
    bridge._heartbeat_thread = thread
    thread.start()
    return bridge
