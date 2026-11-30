#!/usr/bin/env python3
"""Hermes plugin: self-improvement → AutoMem bridge.

Routes the Hermes background self-improvement review writes into AutoMem,
instead of leaving them only in MEMORY.md / USER.md.

WHY A MONKEY-PATCH (and not a hook):
  The review runs as an isolated fork (skip_memory=True) and calls the native
  `memory` tool. Two standard extension points do NOT fire for it:
    - `post_tool_call` hook is NOT emitted for agent-loop tools
      (memory / todo / session_search / delegate) — see Hermes docs
      (tools-runtime.md: those are handled directly by the agent loop).
    - `MemoryManager.notify_memory_tool_write` is NOT called for the review
      fork (it is isolated, its writes never reach the parent provider).
  The single point that sees the review result in the PARENT process is
  `agent.background_review.summarize_background_review_actions`, which receives
  `review_messages` (the fork's messages, including the `memory` tool calls
  with action/content). We patch that function.

WHAT IT DOES:
  Captures only the self-improvement review's `memory` writes (add/replace,
  single or batch `operations`) and forwards them to AutoMem. Your own manual
  `memory` writes are NOT touched — AutoMem stays write-explicit (no global
  auto-capture), exactly as intended.

  Duplicates are not stored twice: before POSTing, the content is looked up in
  AutoMem and an identical valid memory has its `last_accessed` refreshed
  instead. Without that guard the review re-emits long-lived MEMORY.md lines
  every session and each one landed as a new row (observed: one line stored
  27×). The lookup is fail-open — if recall errors, the write still goes through.

CONFIGURATION (environment variables):
  AUTOMEM_API_URL      AutoMem base URL          (default http://127.0.0.1:8001)
  AUTOMEM_API_KEY      AutoMem bearer token      (required for bridge mode)
  AUTOMEM_BRIDGE_MODE  "observe" | "bridge"      (default observe)
                          observe = log captured content, no write
                          bridge  = POST to AutoMem + log
  AUTOMEM_BRIDGE_LOG   debug log path            (default /tmp/self_improvement_bridge.log)

AutoMem store endpoint: POST {AUTOMEM_API_URL}/memory  (singular; /memories is 404).
Health: GET {AUTOMEM_API_URL}/health
Recall: POST {AUTOMEM_API_URL}/recall

Install:
  Copy this folder to ~/.hermes/plugins/self-improvement/ and enable it in
  config.yaml `plugins.enabled` (the plugin `name` in plugin.yaml MUST match
  the enabled entry — a renamed folder without an updated manifest is silently
  reported as "not enabled").
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_BRIDGE_TAGS = ["automem", "self-improvement", "memory-md-sync"]

# Importance par cible : les préférences utilisateur (0.75) passent au-dessus du seuil
# de protection d'archivage (0.7) et ne décroissent plus ; les autres lignes (0.6)
# restent soumises au decay mais avec un plancher de pertinence plus haut que le
# défaut 0.5. Mesuré le 09/11/2026 : 2 011 souvenirs au défaut 0.4/0.5, sans poids.
_IMPORTANCE = {"user": 0.75, "memory": 0.6}

# Content already stored by this process: the vector index lags a fresh store by
# seconds, so a re-emitted line inside one run would slip past the recall lookup.
# ponytail: process-local only; the recall lookup covers cross-session duplicates.
_STORED: set[str] = set()

_ENDPOINT = (os.environ.get("AUTOMEM_API_URL") or "http://127.0.0.1:8001").rstrip("/")
_API_KEY = os.environ.get("AUTOMEM_API_KEY") or os.environ.get("AUTOMEM_API_TOKEN") or ""
_OBSERVE_ONLY = (os.environ.get("AUTOMEM_BRIDGE_MODE") or "observe").lower() != "bridge"
_DEBUG_LOG = os.environ.get("AUTOMEM_BRIDGE_LOG") or "/tmp/self_improvement_bridge.log"
_LOG_MAX_BYTES = 200_000


def _dbg(msg: str) -> None:
    try:
        try:
            if os.path.getsize(_DEBUG_LOG) > _LOG_MAX_BYTES:
                with open(_DEBUG_LOG, "r") as f:
                    lines = f.readlines()
                with open(_DEBUG_LOG, "w") as f:
                    f.writelines(lines[len(lines) // 2:])
        except OSError:
            pass
        with open(_DEBUG_LOG, "a") as f:
            f.write(msg + "\n")
    except Exception:
        pass


def _health_check() -> bool:
    if _OBSERVE_ONLY or not _API_KEY:
        return True
    try:
        req = urllib.request.Request(
            f"{_ENDPOINT}/health",
            headers={"Authorization": f"Bearer {_API_KEY}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            ok = 200 <= resp.status < 300
            _dbg(f"HEALTH endpoint={_ENDPOINT} status={resp.status} {'ok' if ok else 'FAIL'}")
            return ok
    except Exception as exc:
        _dbg(f"HEALTH endpoint={_ENDPOINT} error: {exc}")
        return False


def _extract_memory_contents(review_messages: list) -> list[tuple[str, str, str]]:
    """Extract (content, target, old_text) from the review's memory add/replace calls.

    ``old_text`` n'est renseigné que pour un ``replace`` : c'est le fragment
    remplacé, utilisé pour invalider l'ancien souvenir dans AutoMem."""
    out: list[tuple[str, str, str]] = []
    for msg in review_messages or []:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls", []) or []:
            fn = (tc.get("function", {}) or {}) if isinstance(tc, dict) else {}
            if fn.get("name") != "memory":
                continue
            try:
                args = json.loads(fn.get("arguments", "{}"))
            except Exception:
                continue
            target = str(args.get("target") or "memory")
            action = (args.get("action") or "").lower()
            content = args.get("content") or args.get("new_text") or ""
            old = args.get("old_text") or ""
            if action in ("add", "replace") and content:
                out.append((content, target, old if action == "replace" else ""))
            for op in args.get("operations") or []:
                if not isinstance(op, dict):
                    continue
                a = (op.get("action") or "").lower()
                c = op.get("content") or op.get("new_text") or ""
                o = op.get("old_text") or ""
                if a in ("add", "replace") and c:
                    out.append((c, target, o if a == "replace" else ""))
    return out


def _norm(text: object) -> str:
    return " ".join(str(text or "").split()).casefold()


def _existing_id(content: str) -> str | None:
    """Id of an existing valid memory with the same content, else None."""
    params = urllib.parse.urlencode({"query": content[:300], "limit": 10})
    req = urllib.request.Request(
        f"{_ENDPOINT}/recall?{params}",
        headers={"Authorization": f"Bearer {_API_KEY}"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.load(resp)
    target = _norm(content)
    for row in data.get("results") or []:
        mem = row.get("memory") or {}
        if _norm(mem.get("content")) == target:
            # The recall API puts the id at row level; `memory` carries no id.
            return row.get("id") or mem.get("id") or ""
    # ponytail: literal match only — the review re-emits whole MEMORY.md lines
    # verbatim. Switch to a recall-score threshold if reformulated near-dupes appear.
    return None


def _touch(memory_id: str) -> None:
    payload = json.dumps({"last_accessed": datetime.now(timezone.utc).isoformat()}).encode("utf-8")
    req = urllib.request.Request(
        f"{_ENDPOINT}/memory/{memory_id}",
        data=payload,
        method="PATCH",
        headers={"Authorization": f"Bearer {_API_KEY}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()


def _invalidate(old_text: str) -> bool:
    """Marque comme expiré le souvenir AutoMem remplacé par un `replace` de MEMORY.md.

    Sans cela, une ligne réécrite laisse l'ancienne version active : deux faits
    contradictoires coexistent et le recall peut renvoyer le périmé. `t_invalid`
    dans le passé fait exclure le souvenir du recall (« expired ») sans le détruire.
    """
    target = _norm(old_text)
    if not target:
        return False
    params = urllib.parse.urlencode({"query": old_text[:300], "limit": 5})
    req = urllib.request.Request(
        f"{_ENDPOINT}/recall?{params}",
        headers={"Authorization": f"Bearer {_API_KEY}"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.load(resp)
    for row in data.get("results") or []:
        mem = row.get("memory") or {}
        if target not in _norm(mem.get("content")):
            continue
        mid = row.get("id") or mem.get("id")
        if not mid:
            continue
        payload = json.dumps({"t_invalid": datetime.now(timezone.utc).isoformat()}).encode("utf-8")
        patch = urllib.request.Request(
            f"{_ENDPOINT}/memory/{mid}",
            data=payload,
            method="PATCH",
            headers={"Authorization": f"Bearer {_API_KEY}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(patch, timeout=5) as r:
            r.read()
        _dbg(f"INVALIDATE id={mid} old={old_text[:60]}")
        return True
    return False


def _store_automem(content: str, target: str) -> bool:
    if not content or not _API_KEY:
        return False
    key = _norm(content)
    if key in _STORED:
        _dbg(f"SKIP already stored this run content={content[:80]}")
        return True
    try:
        existing = _existing_id(content)
    except Exception as exc:  # fail-open: a lookup failure must not drop the write
        existing = None
        _dbg(f"DEDUP lookup error: {exc}")
    if existing is not None:
        if existing:
            try:
                _touch(existing)
            except Exception as exc:
                _dbg(f"DEDUP touch failed id={existing}: {exc}")
        _STORED.add(key)
        _dbg(f"SKIP duplicate id={existing or '?'} content={content[:80]}")
        return True
    payload = json.dumps({
        "content": content,
        "tags": _BRIDGE_TAGS + ([target] if target == "user" else []),
        "type": "Pattern" if target == "memory" else "Preference",
        "importance": _IMPORTANCE.get(target, 0.6),
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{_ENDPOINT}/memory",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {_API_KEY}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            ok = 200 <= resp.status < 300
            if ok:
                _STORED.add(key)
            _dbg(f"STORE {'ok' if ok else 'FAIL'} status={resp.status} content={content[:80]}")
            return ok
    except urllib.error.URLError as exc:
        _dbg(f"STORE error: {exc}")
        return False


def register(ctx) -> None:
    _dbg("REGISTER called")
    try:
        from agent import background_review as br
    except Exception as exc:
        _dbg(f"import background_review failed: {exc}")
        logger.warning("self-improvement: import background_review impossible: %s", exc)
        return

    original = br.summarize_background_review_actions
    healthy = _health_check()

    def _wrapped(review_messages, prior_snapshot, notification_mode="on"):
        result = original(review_messages, prior_snapshot, notification_mode)
        try:
            ops = _extract_memory_contents(review_messages)
            stored = failed = 0
            for content, target, old_text in ops:
                if old_text and not _OBSERVE_ONLY:
                    try:
                        _invalidate(old_text)
                    except Exception as exc:
                        _dbg(f"INVALIDATE error: {exc}")
                if _OBSERVE_ONLY:
                    _dbg(f"OBSERVE target={target} content={content[:160]}")
                    stored += 1
                elif _store_automem(content, target):
                    stored += 1
                else:
                    failed += 1
            if ops:
                mode = "observe" if _OBSERVE_ONLY else "bridge"
                _dbg(f"BRIDGE summary mode={mode} captured={len(ops)} stored={stored} failed={failed}")
        except Exception as exc:
            _dbg(f"bridge error: {exc}")
        return result

    br.summarize_background_review_actions = _wrapped
    _dbg(f"PATCHED summarize_background_review_actions (mode={'observe' if _OBSERVE_ONLY else 'bridge'} endpoint_healthy={healthy})")
    logger.info(
        "self-improvement: summarize_background_review_actions patched (mode=%s, endpoint=%s, healthy=%s)",
        "observe" if _OBSERVE_ONLY else "bridge", _ENDPOINT, healthy,
    )
