# SSR minimal runtime — project guide

SSR minimal runtime is a **code-driven** coding agent built on **Google ADK**
with **Gemini** (`gemini-3.1-flash-lite` by default). There is no CLI/TUI, no
IM channels, no plugins and no cloud pairing: the agent is created, extended
and run **exclusively through the Python SDK** (`ssr.sdk`). This file is loaded
into the `configurations` context category at startup (it is
`claude.md`-compatible).

## Architecture

- `ssr/config.py` — `~/.ssr` home, `.env` loading, `Settings`. In the minimal
  runtime `Settings` also carries the SDK-provided configuration (extra tools /
  MCP servers / skills / context / hooks / rules / bus handlers /
  `disabled_tools` / `auto_approve`), consumed by the same loaders that read
  the on-disk files.
- `ssr/context_pool/` — the core. Five categories (tools / configurations /
  skills / memory / **refs**), model2vec embedding index in `~/.ssr/indexes`,
  and the unified `Retriever` (classic grep + embedding search). The `refs`
  category is backed by `REFS.md` (a markdown table of reference materials:
  name / location / content) in the project root and/or `~/.ssr`. SDK code adds
  inline skills (`extra_skills`), extra skill directories (`extra_skill_dirs`)
  and arbitrary pool items (`extra_context`).
- `ssr/agent/` — `SSRAgent` (ADK agent + genai fallback), `ToolKit`
  (filesystem, run_command + background terminals, memory, planning
  (`update_plan`/`get_plan`), web_search, search_context, sub-agents
  (`spawn_sub_agent`), bus tools), `MemoryStore` (`memory.md` +
  `past_chats.jsonl`), `SessionStore` (append-only conversation transcripts in
  `~/.ssr/sessions/<id>.jsonl`). Built-in tools are grouped
  (`ssr.agent.tools.TOOL_GROUPS`: filesystem / shell / plan / memory / context
  / web / subagent / bus) so any group or single tool can be withheld from the
  model via `disabled_tools`. Extra Python tools arrive as `"module:attr"`
  import specs (`Settings.agent_tools`): a plain typed function, or a class
  constructed with the ToolKit exposing `callables()`.
- `ssr/bus/` — the **event bus**: asynchronous, structured (JSON-RPC 2.0)
  pub/sub. `core.MessageBus` is the in-process bus every running `SSRAgent`
  owns (topic wildcards `*`/`**`, listeners, `wait_for`, de-dup by event id).
  `server.BusServer` brokers events between peers over WebSocket;
  `client.BusClient` is the synchronous programmatic client, and
  `client.RemoteBusBridge` bridges an agent's built-in bus to a remote server.
  Agent tools: `bus_publish`, `bus_create_handler` (register a *handler agent*
  that fires a fresh turn on every matching event), `bus_create_mcp_handler`,
  `bus_create_shell_handler`, `bus_create_python_handler`,
  `bus_remove_handler`, `bus_listeners`, `bus_history`. A handler runs one of
  **4 action kinds**: `subagent`, `mcp_tool`, `shell` (event in
  `SSR_EVENT_TOPIC`/`SSR_EVENT_SOURCE`/`SSR_EVENT_PAYLOAD`) and `python`
  (snippet with `event`/`payload`/`agent`/`bus` + `mcp()`/`shell()` helpers).
  SDK code declares the same handlers via `AgentSpec.handlers` /
  `SessionSpec.handlers` (`Settings.bus_handlers`, registered at agent
  startup).
- `ssr/srdb/` — the **agent debug server** and the **agent registry**. Every
  agent process opens one `SrdbServer` (newline-delimited JSON-RPC 2.0 over
  TCP, key-authenticated, loopback-only); each live `SSRAgent` self-registers
  (`ssr/srdb/registry.py`) and advertises a `tcp://host:port?key=…&agent=<id>`
  link on **stderr**. Inspect agents/sub-agents/sessions/bus, **edit**
  sessions and handlers, `srdb.watch` to stream real-time events
  (`turn_start`/`thinking`/`tool_call`/`tool_result`/`reply`/`sub_agent`/
  `bus_event`), and `srdb.eval` arbitrary Python in the live runtime. Disable
  with `SSR_SRDB=0`.
- `ssr/integrations/mcp_client.py` — the MCP client (stdio + SSE transports).
  `MCPManager.from_settings` merges `~/.ssr/mcp.json` with SDK-supplied
  servers (`Settings.mcp_servers`, same config shape; `mcp.json` wins a name
  clash). Tools are exposed to the model as `mcp__<server>__<tool>`.
- `ssr/integrations/miloco.py` — smart-home scoping and the
  [Miloco](https://github.com/XiaoMi/xiaomi-miloco) agent-webhook integration.
  `apply_smart_home_scope(settings)` sets the butler persona + embeds
  Miloco's device/perception/task/rule data types (`miloco_context.md`) as
  context. `MilocoTools` provides `miloco_im_push` / `miloco_notify_bind` /
  `miloco_notify_unbind` / `miloco_habit_suggest`. `start_bus_bridge(agent)`
  starts a stdlib HTTP server implementing `POST /miloco/webhook`
  (`{action, payload} -> {code, message, data}`, one persistent `SSRAgent`
  per Miloco `sessionKey` via `MilocoAgentHandler`) on Miloco's default
  agent-webhook port, plus a connectivity heartbeat onto the agent's bus.
- `ssr/models.py` + `ssr/providers/` — multi-model config (`~/.ssr/models.json`)
  with gemini / anthropic / openai providers, retry + fallback chain.
- `ssr/hooks.py` / `ssr/rules.py` / `ssr/permissions.py` / `ssr/approval.py` —
  Claude-Code-style hooks (`hooks.json` + `Settings.extra_hooks`), rules
  (`rules.md` files + `Settings.rules_text`), command allow-list, and the
  approval handlers (`AutoApprovalHandler` default; `RemoteApprovalHandler`
  routes approvals over the session event stream when `auto_approve=False`).
- `ssr/sdk/` — **the only way to run the agent**:
  - `spec.py` — `AgentSpec` / `SessionSpec` / `BusSpec` (JSON-serialisable),
    `skill_text` / `skill_dir` helpers, `encode_parts`/`decode_parts` (the
    multimodal wire format: text, base64 image/audio, files by path or inline
    content).
  - `host.py` — `python -m ssr.sdk.host`, the **background process** that runs
    the agent(s), their sub-agents and (when `BusSpec.url` is unset) the bus
    server. Reads the `AgentSpec` JSON on stdin, prints an `SSR_RT_READY`
    line, then serves the control plane over the bus:
    `ssr.rt.<rid>.control` (`create_session` / `close_session` / `ping` /
    `shutdown`), `ssr.session.<sid>.in` (`task` — FIFO queue; `btw` —
    concurrent side question via `answer_side_question`; `stop`; `approval`),
    `ssr.session.<sid>.event` (every agent event + `task_queued` /
    `task_started` / `task_done` / `btw_done` / `approval_request` /
    `session_closed` / `error`).
  - `client.py` — `AgentRuntime.start(spec)` (spawn) / `attach(bus_url, rid)`
    (join a running one), `rt.create_session(SessionSpec(...))`,
    `session.add_task(text, images=…, audio=…, files=…)` →
    `TaskHandle.result()`, `session.add_btw(q)`, `session.events()` /
    `on_event(cb)` streaming, `session.stop()`, `session.approve()`.

## SDK quick reference

```python
from ssr.sdk import AgentRuntime, AgentSpec, BusSpec, SessionSpec, skill_text

spec = AgentSpec(
    tools=["mypkg.tools:weather"],                 # python tools (import specs)
    mcp_servers={"echo": {"command": "python", "args": ["srv.py"]}},
    skills=[skill_text("deploy", "# Deploy\n..."), "/path/to/skills"],
    context=[{"category": "refs", "title": "api", "text": "…"}],
    handlers=[{"event": "ci.failed", "kind": "shell", "command": "notify.sh"}],
    hooks={"Stop": [{"command": "echo done"}]},
    rules="Always answer in English.",
    disabled_tools=["web"],                        # switch off tool groups
    auto_approve=False,                            # approvals over the stream
    bus=BusSpec(port=8765),                        # or BusSpec(url="ws://…")
)

with AgentRuntime.start(spec) as rt:               # background host process
    s = rt.create_session(SessionSpec(cwd="/repo", rules="…",
                                      skills=[…], mcp_servers={…}))
    task = s.add_task("fix the failing test", files=["/tmp/log.txt"])
    s.add_btw("what model are you using?")         # runs alongside the task
    for ev in s.events(timeout=60):
        print(ev["type"], ev)
        if ev["type"] == "task_done":
            break
    print(task.result())
```

## Conventions
- Keep tools as plain typed functions with docstrings (ADK auto-wraps them).
- Degrade gracefully when optional deps / network are missing.
- Persist durable facts via the `remember` tool → `memory.md`.
- No mocks / fake fallbacks in product code: failures are reported, not
  papered over (see the RULES block in `SSRAgent.system_instruction`).

## Debugging agents with srdb (do this first)
When a bug involves a **running** agent — a stuck turn, a sub-agent / bus
handler misbehaving, wrong model/proxy — use **srdb** to inspect the *live*
process instead of guessing from code or restarting.

1. **Get the link.** Every agent prints `[srdb] debug this agent:
   tcp://127.0.0.1:<port>?key=…&agent=<id>` to **stderr** at startup (the SDK
   host inherits stderr, and `Session.srdb_link` carries it).
2. **See what's live:** `SrdbClient(link).connect()`, then `.agents()`,
   `.call("srdb.sessions")`, `.call("srdb.bus")`, `.stream()` (real-time
   events).
3. **Poke the runtime:** `.eval('agent.models_config.get_primary().id')`, or
   drive a turn directly: `.eval('agent.run("ping")')`.
4. **Edit/inject to reproduce:** `srdb.session.edit` rewrites a transcript,
   `srdb.bus.emit` injects an event to fire a handler.

srdb binds to loopback and needs the key; `srdb.eval` is full in-process
Python, so it's debug-only.

## Useful commands
- `python -m pytest` — run tests
- `python -m ssr.sdk.host` — the background host process (normally spawned by
  `AgentRuntime.start`; reads an `AgentSpec` JSON line on stdin)
