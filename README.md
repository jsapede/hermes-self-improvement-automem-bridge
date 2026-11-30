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

---

## Installation

### 1. Get the plugin

```bash
# Clone into your Hermes plugins directory
git clone https://github.com/jsapede/hermes-self-improvement-automem-bridge.git \
  ~/.hermes/plugins/self-improvement
```

> The folder name **must be `self-improvement`** — it is what Hermes looks up.
> (You can also just download `__init__.py` + `plugin.yaml` + `README.md` into
> `~/.hermes/plugins/self-improvement/`.)

### 2. About the plugin name (important gotcha)

Hermes identifies a plugin by the **`name:` field in `plugin.yaml`**, NOT by the
folder name. This plugin's manifest says:

```yaml
name: self-improvement
```

So in `config.yaml` you enable it as `"self-improvement"`:

```yaml
plugins:
  enabled:
    - automem
    - # ... your other plugins
    - self-improvement      # <- MUST match plugin.yaml `name`, not the folder
```

⚠️ If you rename the folder (e.g. `self-improvement-bridge`) but forget to update
`plugin.yaml`, Hermes silently reports it as **"not enabled"** and the plugin
never loads. Keep `name: self-improvement` and the folder
`~/.hermes/plugins/self-improvement` in sync, or the loader won't find it.

### 3. Environment variables

The plugin is **100% environment-driven** (no hardcoded paths). Set these
wherever the Hermes gateway's process environment is sourced — typically
**`~/.hermes/.env`** (Hermes loads `.env` at startup, see `auth.py`):

```bash
# ~/.hermes/.env
AUTOMEM_API_URL=http://192.168.0.52:18001     # AutoMem base URL
AUTOMEM_API_KEY=your_token_here               # AutoMem bearer token (required for bridge mode)
AUTOMEM_BRIDGE_MODE=bridge                     # "observe" (log only) | "bridge" (write to AutoMem)
# AUTOMEM_BRIDGE_LOG=/tmp/self_improvement_bridge.log   # optional debug log path
```

| Variable | Required | Purpose | Default |
|---|---|---|---|
| `AUTOMEM_API_URL` | no | AutoMem base URL | `http://127.0.0.1:8001` |
| `AUTOMEM_API_KEY` | **yes** (bridge mode) | AutoMem bearer token | — |
| `AUTOMEM_BRIDGE_MODE` | no | `observe` (log only) \| `bridge` (write) | `observe` |
| `AUTOMEM_BRIDGE_LOG` | no | debug log path | `/tmp/self_improvement_bridge.log` |

**Can these go in `~/.hermes/.env`?** Yes. Hermes reads `.env` into the process
environment at startup, and the plugin reads `os.environ` when it loads — so
`AUTOMEM_API_URL` / `AUTOMEM_API_KEY` there work directly. Two notes:

- `AUTOMEM_API_KEY` is a secret → `.env` is exactly the right place for it.
- `AUTOMEM_BRIDGE_MODE` is a behavioral flag (not a secret). It also works from
  `.env`, but if you prefer to keep behavior in `config.yaml`, you can instead
  set it under the plugin entry (Hermes merges `plugins.entries.<name>` into the
  plugin's `ctx` — see the plugin's `register()` if you want that path). For
  most users, putting all three in `.env` is the simplest and works.

If you run the gateway as a systemd service, make sure `.env` is loaded (or
export the vars in the service `Environment=` / `EnvironmentFile=`).

### 4. Enable and restart

```bash
# Enable the plugin (name must match plugin.yaml)
hermes config set plugins.enabled '["automem", "self-improvement"]'

# Restart the gateway (Telegram / TUI / service — whatever you run)
```

After restart, check the debug log:

```bash
cat /tmp/self_improvement_bridge.log
# Expected (bridge mode):
#   REGISTER called
#   HEALTH endpoint=http://192.168.0.52:18001 status=200 ok
#   PATCHED summarize_background_review_actions (mode=bridge endpoint_healthy=True)
```

### 5. Start in observe mode (recommended first)

Set `AUTOMEM_BRIDGE_MODE=observe` for the first run. The plugin logs captured
content but writes nothing to AutoMem. Once you confirm the captures look right
(`OBSERVE target=memory content=...` after a review), switch to `bridge`.

---

## Verification

In `bridge` mode, after a review fires (every `memory.nudge_interval` turns, default 10), the log shows:

```
HEALTH endpoint=http://192.168.0.52:18001 status=200 ok
PATCHED summarize_background_review_actions (mode=bridge endpoint_healthy=True)
STORE ok status=201 content=...
BRIDGE summary mode=bridge captured=N stored=M failed=K
```

Confirm with a recall:

```bash
curl -s "http://192.168.0.52:18001/recall?limit=3&query=self-improvement" \
  -H "Authorization: Bearer $AUTOMEM_API_KEY"
```

## Notes

- The review fires every `memory.nudge_interval` turns (config.yaml, default 10). Lower it to 1 to test faster.
- Consolidation: AutoMem's own `/consolidate` endpoint (e.g. via a daily cron running `memory-consolidate.py`) processes all memories including these — no extra step needed.
- Fail-open: if AutoMem is unreachable, the review result is returned unchanged and the error is logged. The plugin never breaks the review.
- AutoMem store endpoint is `POST /memory` (singular — `/memories` returns 404).

## License

MIT
