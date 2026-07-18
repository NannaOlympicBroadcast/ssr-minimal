# Miloco data types

Reference for the JSON/text shapes Miloco (https://github.com/XiaoMi/xiaomi-miloco)
uses across its CLI, HTTP API and agent webhook. Sourced from Miloco's public
CLI/HTTP interface, not vendored source — treat field names/enums as the
contract to match when building tool calls or `miloco-cli` invocations, not
as literal code to import.

## Device catalog (`miloco-cli device catalog` / `device list`)

Plain-text TSV, one device per line, injected as the "设备目录" context block.
Row format: `did|device_name|room|category|online` (`|` inside a field is
escaped). Each device may also carry one or more **spec lines** — its
controllable surface — with columns:

| column | meaning |
| --- | --- |
| `type_name` | short spec/service type name, use as the `spec_name` argument to `device control` |
| `service_description` / `service_type_name` | human name / URN-ish type of the MIoT service the property/action belongs to |
| `in_params` | for actions: expected input parameter list |
| `value_range` | `{min,max,step}` for numeric properties |
| `value_list` | `[{value, description}]` for enum properties |
| `unit`, `format` | property unit and primitive type (`bool`/`uint8`/`int32`/`float`/`string`/…) |
| `writeable`, `readable` | whether `device control` / `device props` apply |
| `description` | human label |

Devices not in the injected subset (non-exhaustive, most-recently-used only):
use `device list` for the full set before assuming something doesn't exist.

## Perception

`PerceptionDevice`: `{did, name, device_type: "camera"|"speaker", online, room_name}`.

`DeviceSnapshot` (one device's data for a perception time window):
`{device: PerceptionDevice, start_timestamp, end_timestamp, video?, audio?}`
(timestamps in ms). Downstream perception messages delivered to the agent
(voice / event / rule callbacks) are rendered as the structured key:value
text blocks described in the system prompt's "感知消息格式" section — this
entry covers the underlying typed data, not the rendered text.

## Task

A task is the persistent unit of "remember to do X" — it composes a `rule`
(perception-triggered condition), a `cron` (time-triggered) and/or a
`record` (behavioural tally); at least one is attached after creation.

- `TaskCreateRequest` — `POST /api/tasks` body: `{task_id: "[a-z0-9_]{1,32}",
  description: "<=200 chars"}`. Creates a placeholder; attach a rule/cron/record
  with a follow-up call.
- `TaskFullView` — `GET /api/tasks/{id}`: `{task_id, description,
  status: "active"|"paused", paused_at?, created_at, rule_briefs: [RuleBrief],
  cron_refs: [CronRef]}`.
- `RuleBrief`: `{rule_id, query, actions_desc: [str]}`.
- `CronRef`: `{ref, dispatch_owner: "internal"|"external"}`.
- Delete: `DELETE /api/tasks/{id}` cascades to its rule/cron/record.

## Rule (V3)

- `RuleMode`: `"event"` (single on-enter trigger) | `"state"` (paired
  on-enter/on-exit with exit debounce).
- `RuleLifecycle`: `"permanent"` (until deleted) | `"temporary"` (agent
  evaluates `terminate_when` and self-deletes).
- `RuleEvent` (fired by the rule runner): `"ENTERED"` | `"EXITED"` |
  `"STILL_IN"` | `"STILL_OUT"` | `"TARGET_FIRED"` (duration/record target hit).
- `RuleAction` — one of two shapes, distinguished by the `iid` prefix and
  which payload field is set:
  - **Device control** (idempotent): `{did, iid: "prop.<siid>.<piid>", value,
    idempotent: true}`.
  - **Notify/TTS** (non-idempotent, must declare a cooldown):
    `{did, iid: "action.<siid>.<aiid>", params: [...], idempotent: false,
    cooldown_minutes: <int>}`.

Rules with `action_descriptions` (natural-language, agent-executed) instead
of `actions` (direct device control) fire a **DYNAMIC callback**: Miloco
calls the agent webhook with the rule's intent instead of executing it
itself — this is the `[感知引擎]规则提醒：` message the system prompt describes.

## Notify

- `miloco-cli notify push --text "<message>"` → `POST /api/miot/send_notify`
  `{"notify": "<message>"}` — Mi Home app push to the bound admin phone
  (Miloco's "v1" channel; what `miloco_im_push` uses under the hood here).
- Tool contracts (see `ssr.integrations.miloco.MilocoTools` docstrings for
  the exact ssr-minimal argument shapes): `miloco_im_push(message)`,
  `miloco_notify_bind(session_key)`, `miloco_notify_unbind(session_key, all)`,
  `miloco_habit_suggest(action, key, title, detail, resolution)` with
  `action` state machine `propose -> asked -> resolve(accepted|rejected|created)`.

## Agent webhook envelope

`POST {agent.webhook_url}` (default `http://127.0.0.1:18789/miloco/webhook`),
`Authorization: Bearer <agent.auth_bearer>` if configured. Request body
`{"action": "agent"|"get_trace"|"reset_sessions", "payload": {...}}`.
Response is always `{"code": 0|<error>, "message": str, "data": {...}|null}`;
callers treat `code == 0` as success and use `data`.

- `action="agent"` payload: `{message, sessionKey?, lane?, traceId?,
  idempotencyKey?, timeoutMs?, deliver?, resolveTarget?, extraSystemPrompt?}`.
  `data`: `{runId, status: "ok"|"error"|"timeout"|"no-channel", error?}`.
- `action="get_trace"` payload: `{runId}`. `data.status`:
  `"done"|"in_progress"|"unknown"` (done is consumed once, then cleared).
  When done, `data.runStatus` carries the underlying turn's own outcome
  (`"ok"|"error"|"timeout"`, distinct from the trace's `status`) plus
  `data.error` if it failed.
- `action="reset_sessions"` payload: `{sessionKeys: [str], deleteTranscript?}`.
  `data`: `{reset: [str], failed: [str]}`.
