# hermes-self-improvement-automem-bridge

Hermes plugin that routes the **background self-improvement review** memory writes into **AutoMem**, so the review's durable facts are persisted in your long-term memory graph instead of staying only in `MEMORY.md` / `USER.md`.

## Why this exists

Hermes runs a background self-improvement review (agent/background_review.py) after N turns. It calls the native `memory` tool and writes to `MEMORY.md`. AutoMem is the memory provider for *recall*, but the review does **not** write to it — AutoMem write-capture is off by design (`AUTOMEM_HERMES_AUTO_CAPTURE=false`) to avoid noise.

This plugin adds a **single, targeted** write path: only the self-improvement review is forwarded to AutoMem. Your manual `memory` writes and the global auto-capture stay untouched.

## Why a monkey-patch (not a hook)

The review runs as an **isolated fork** (`skip_memory=True`) and calls the native `memory` tool. Two standard extension points do **not** fire for it:

- The `post_tool_call` hook is **not emitted** for agent-loop tools (`memory`, `todo`, `session_search`, `delegate`) — they are handled directly by the agent loop (see Hermes `tools-runtime.md`).
- `MemoryManager.notify_memory_tool_write` is **not called** for the review fork (it is isolated; its writes never reach the parent provider).

The single point that sees the review result in the **parent** process is `agent.background_review.summarize_background_review_actions`, which receives `review_messages` (the fork's messages, including the `memory` tool calls with `action`/`content`). We patch that function.

## What it captures

Only the review's `memory` writes:
- `action=add` / `action=replace`
- single-op shape (`content`) and batch shape (`operations: [...]`)
- `target=memory` → AutoMem type `Pattern`, `target=user` → `Preference`

Your manual `memory` writes are **not** captured (the fork isolation means the patch only ever sees review-originated messages).

## Configuration

Environment variables (no hardcoded paths — portable):

| Variable | Purpose | Default |
|---|---|---|
| `AUTOMEM_API_URL` | AutoMem base URL | `http://127.0.0.1:8001` |
| `AUTOMEM_API_KEY` | AutoMem bearer token (required for `bridge`) | — |
| `AUTOMEM_BRIDGE_MODE` | `observe` (log only) \| `bridge` (write) | `observe` |
| `AUTOMEM_BRIDGE_LOG` | debug log path | `/tmp/self_improvement_bridge.log` |

AutoMem endpoints used:
- Store: `POST {AUTOMEM_API_URL}/memory` (singular — `/memories` returns 404)
- Health: `GET {AUTOMEM_API_URL}/health`
- Recall: `POST {AUTOMEM_API_URL}/recall`

## Install

```bash
# Copy the plugin folder
cp -r self-improvement ~/.hermes/plugins/

# Enable it (the plugin.yaml `name` MUST match the enabled entry)
hermes config set plugins.enabled '["...", "self-improvement"]'

# Set env vars (systemd service or shell profile of the gateway user)
export AUTOMEM_API_URL=http://192.168.0.55:8001
export AUTOMEM_API_KEY=your_token
export AUTOMEM_BRIDGE_MODE=bridge   # or "observe" to test first

# Restart the gateway
```

## Verification

In `bridge` mode, after a review fires (every `memory.nudge_interval` turns, default 10), the log shows:

```
HEALTH endpoint=http://192.168.0.55:8001 status=200 ok
PATCHED summarize_background_review_actions (mode=bridge endpoint_healthy=True)
STORE ok status=201 content=...
BRIDGE summary mode=bridge captured=N stored=M failed=K
```

Confirm with a recall:

```bash
curl -s "http://192.168.0.55:8001/recall?limit=3&query=self-improvement" \
  -H "Authorization: Bearer $AUTOMEM_API_KEY"
```

## Notes

- The review fires every `memory.nudge_interval` turns (config.yaml, default 10). Lower it to 1 to test faster.
- Consolidation: AutoMem's own `/consolidate` endpoint (e.g. via a daily cron running `memory-consolidate.py`) processes all memories including these — no extra step needed.
- Fail-open: if AutoMem is unreachable, the review result is returned unchanged and the error is logged. The plugin never breaks the review.

## License

MIT
