"""Agent Trace Viewer — dashboard backend (read-only).

Mounted by the web server at ``/api/plugins/agent-trace-viewer/``.

Purpose: restore DeepSeek-Harness-style agent traces from Hermes' canonical
session store (``state.db``). Three endpoints:

- ``GET /sessions``                    — session list (searchable, paged)
- ``GET /sessions/{id}/messages``      — host-projected display transcript
- ``GET /sessions/{id}/export``        — Chat Completions replay or raw row archive

Safety contract:
- Every connection opens ``state.db`` as a real read-only SQLite connection
  (``file:`` URI + ``mode=ro``, no ``immutable=`` — WAL-safe) — this backend
  can NEVER write to the session store.
- ``/export`` carries its own auth check: the dashboard session token via a
  REQUEST HEADER only (``X-Hermes-Session-Token`` / ``X-Hermes-Token`` /
  ``Authorization: Bearer``) — never ``?token=``: every compliant client
  (Electron ``pluginRest`` via the main-process IPC bridge, the dashboard SPA's
  ``fetchJSON``, the web dashboard's ``authedFetch``) authenticates with the
  header, and the host's own query-token allowlist covers only
  ``/api/files/download``. A URL token would leak into proxies and access
  logs. OR a principal the host seams already authenticated
  (``token_authenticated`` / native / OAuth session). There is NO loopback
  pass: any local process can dial 127.0.0.1, so a token-less export is
  refused with 403 regardless of peer address (matches README). List/message
  endpoints use the host's ``/api/*`` auth.
- Replay exports a validated OpenAI message list, not an exact request or a
  raw transcript. The authenticated archive retains the original SQL cells.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import sqlite3
from base64 import b64encode
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request

log = logging.getLogger(__name__)

router = APIRouter()


# ---------------------------------------------------------------------------
# Export auth (F24)
# ---------------------------------------------------------------------------
# 导出 = 全库会话转录（system prompt / reasoning / 工具入参）。核心的
# auth_middleware 已经在 /api/* 上验 X-Hermes-Session-Token，但本端点不依赖
# 挂载层：自己再验一遍，同口径（web_server._SESSION_TOKEN，SPA 注入为
# window.__HERMES_SESSION_TOKEN__）。核心 header 名实查 web_server.py 为
# X-Hermes-Session-Token；X-Hermes-Token 作为兼容别名一并接受。
_TOKEN_HEADERS = ("X-Hermes-Session-Token", "X-Hermes-Token")
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def _core_session_token() -> str:
    """核心进程的会话令牌；核心模块不可用时返回 ""（届时须走外层已认证主体）。"""
    try:
        from hermes_cli import web_server

        return str(getattr(web_server, "_SESSION_TOKEN", "") or "")
    except Exception:  # noqa: BLE001 — 独立加载/单测环境没有核心模块
        return ""


def _has_session_token(request: Request) -> bool:
    """只接受请求头凭据；URL 不携带本端点的鉴权凭据。"""
    expected = _core_session_token()
    if not expected:
        return False
    candidates: list[str] = []
    for name in _TOKEN_HEADERS:
        value = request.headers.get(name, "")
        if value:
            candidates.append(value)
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        candidates.append(auth[7:].strip())
    return any(hmac.compare_digest(c.encode(), expected.encode()) for c in candidates)


def _is_loopback(request: Request) -> bool:
    client = getattr(request, "client", None)
    host = str(getattr(client, "host", "") or "").strip().lower()
    if host.startswith("::ffff:"):  # IPv4-mapped IPv6
        host = host[len("::ffff:"):]
    return host in _LOOPBACK_HOSTS


def _require_export_token(request: Request) -> None:
    """导出端点的独立鉴权：令牌/核心已认证主体 → 其余 403（loopback 不豁免）。"""
    if (getattr(request.state, "token_authenticated", False)
            or getattr(request.state, "native_http_principal", None)
            or getattr(request.state, "hosted_http_authenticated", None) is True):
        return  # 与核心 _require_token 同口径：外层 seam 已认证的主体不再重复验令牌
    if (getattr(request.app.state, "auth_required", False)
            and getattr(request.state, "session", None) is not None):
        return  # OAuth 门开启时 cookie 会话是权威（核心此时不注入静态令牌）
    if _has_session_token(request):
        return
    if _is_loopback(request):
        # 本机任何进程都能开 127.0.0.1，来源不是身份 —— 只记日志，不放行
        peer = getattr(getattr(request, "client", None), "host", "?")
        log.warning("agent-trace-viewer: /export 无会话令牌，来源 loopback(%s)，拒绝", peer)
    raise HTTPException(status_code=403, detail="export requires the dashboard session token")


# ---------------------------------------------------------------------------
# state.db resolution
# ---------------------------------------------------------------------------

def _state_db_path() -> Path:
    """Use the host's request-scoped profile; never fall back to another profile."""
    from hermes_constants import get_hermes_home

    db = get_hermes_home() / "state.db"
    if db.is_file():
        return db
    raise HTTPException(status_code=503, detail="state.db not found")


def _connect() -> sqlite3.Connection:
    # 真只读连接：file: URI + mode=ro（sqlite 层直接拒写，不再依赖 PRAGMA）。
    # 不加 immutable=1 —— state.db 常为 WAL 且宿主进程随时在写，immutable 会
    # 绕过 WAL/shm 读到过期快照甚至报错；mode=ro 对 WAL 库可正常跟随写入方。
    db = _state_db_path()
    con = sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _ts(value: Any) -> Optional[str]:
    """Normalize timestamps to ISO-8601 regardless of stored shape."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
        except (ValueError, OSError, OverflowError):
            return None
    return str(value)


# ---------------------------------------------------------------------------
# Session list
# ---------------------------------------------------------------------------

@router.get("/health")
async def health() -> dict:
    return await asyncio.to_thread(_health)


def _health() -> dict:
    try:
        with closing(_connect()) as con:
            n = con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        return {"ok": True, "db": str(_state_db_path()), "sessions": n}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"state.db unreadable: {exc}")


@router.get("/sessions")
async def list_sessions(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    q: str = Query("", max_length=200),
) -> dict:
    return await asyncio.to_thread(_list_sessions, limit, offset, q)


def _list_sessions(limit: int, offset: int, q: str) -> dict:
    where = ""
    params: list[Any] = []
    if q:
        where = "WHERE (COALESCE(title,'') LIKE ? OR COALESCE(display_name,'') LIKE ? OR id LIKE ?)"
        like = f"%{q}%"
        params = [like, like, like]

    with closing(_connect()) as con:
        rows = con.execute(
            f"""
            SELECT id, display_name, title, model, source, profile_name,
                   message_count, tool_call_count, started_at,
                   last_activity_at, archived
            FROM sessions
            {where}
            ORDER BY COALESCE(last_activity_at, started_at) DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()

    return {
        "sessions": [
            {
                "id": r["id"],
                "title": r["title"] or r["display_name"] or r["id"],
                "display_name": r["display_name"],
                "model": r["model"],
                "source": r["source"],
                "profile": r["profile_name"],
                "message_count": r["message_count"],
                "tool_call_count": r["tool_call_count"],
                "started_at": _ts(r["started_at"]),
                "last_activity_at": _ts(r["last_activity_at"]),
                "archived": bool(r["archived"]),
            }
            for r in rows
        ]
    }


# ---------------------------------------------------------------------------
# Trace rows
# ---------------------------------------------------------------------------

@router.get("/sessions/{session_id}/messages")
async def session_messages(
    session_id: str,
    limit: int = Query(300, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    order: str = Query("latest", pattern="^(latest|oldest)$"),
) -> dict:
    """Page the host's logical display transcript in chronological order."""
    try:
        out = await asyncio.to_thread(_display_messages, session_id)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — persistence refusals must 503, not 500
        raise HTTPException(status_code=503, detail="host display transcript unavailable") from exc
    if order == "latest":
        begin = max(0, len(out) - offset - limit)
        end = max(0, len(out) - offset)
        out = out[begin:end]
    else:
        out = out[offset:offset + limit]
    return {"session_id": session_id, "order": order, "count": len(out), "messages": out}


def _display_messages(session_id: str) -> list[dict]:
    from persistence.conversation.messages import TranscriptRead, TranscriptView
    from persistence_assembly import open_persistence_reader
    from session_rules.turns import project_compaction_message_for_display

    db = _state_db_path()
    with closing(_connect()) as con:
        if not con.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone():
            raise HTTPException(status_code=404, detail="session not found")
    # The host owns visibility, compression lineage and copy identity. Never
    # fall back to all SQL rows: that can re-expose rewound or model-only text.
    with open_persistence_reader(db) as store:
        rows = store.messages.read_transcript(session_id, TranscriptRead(
            view=TranscriptView.DISPLAY, include_lineage=True))
    out = []
    for row in rows:
        msg = project_compaction_message_for_display(row.as_wire_row())
        if (msg is None or msg.get("display_kind") == "hidden"
                or msg.get("role") not in ("user", "assistant", "tool", "system")):
            continue
        out.append({
            "row_id": msg["id"], "role": msg["role"], "content": msg.get("content"),
            "tool_call_id": msg.get("tool_call_id"), "tool_calls": msg.get("tool_calls"),
            "tool_name": msg.get("tool_name"), "timestamp": _ts(msg.get("timestamp")),
            "reasoning": msg.get("reasoning") or msg.get("reasoning_content"),
            "compacted": bool(msg.get("compacted")), "active": bool(msg.get("active")),
        })
    return out


# ---------------------------------------------------------------------------
# Export — single selected segment; raw SQL cells and replay are separate
# ---------------------------------------------------------------------------

def _reject_constant(value: str) -> Any:
    raise ValueError("non-JSON constant")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _parse_json(value: str) -> Any:
    return json.loads(value, parse_constant=_reject_constant, object_pairs_hook=_unique_object)


def _content(value: Any, role: str) -> Any:
    from persistence.conversation.messages import CONTENT_JSON_PREFIX

    if isinstance(value, str) and value.startswith(CONTENT_JSON_PREFIX):
        value = _parse_json(value[len(CONTENT_JSON_PREFIX):])
    if isinstance(value, str) or (value is None and role == "assistant"):
        return value
    # The portable subset: text blocks for all roles, Chat Completions image
    # blocks for users, and refusal blocks for assistants. No coercion of
    # dictionaries, provider-native blocks or unsupported media into text.
    if not isinstance(value, list) or not value:
        raise ValueError("invalid message content")
    for part in value:
        if not isinstance(part, dict):
            raise ValueError("invalid content part")
        kind = part.get("type")
        if kind == "text" and set(part) == {"type", "text"} and isinstance(part["text"], str):
            continue
        if (kind == "refusal" and role == "assistant" and set(part) == {"type", "refusal"}
                and isinstance(part["refusal"], str)):
            continue
        if kind == "image_url" and role == "user" and set(part) == {"type", "image_url"}:
            image = part["image_url"]
            if (isinstance(image, dict) and set(image) <= {"url", "detail"}
                    and _identifier(image.get("url")) and image.get("detail", "auto") in ("auto", "low", "high")):
                continue
        raise ValueError("unsupported or malformed content part")
    return value


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _openai_calls(raw: Any) -> tuple[list[dict], dict[str, str]]:
    calls = []
    aliases: dict[str, str] = {}
    if raw is None:
        return calls, aliases
    parsed = _parse_json(raw)
    if not isinstance(parsed, list):
        raise ValueError("tool_calls must be an array")
    for call in parsed:
        if not isinstance(call, dict) or call.get("type", "function") != "function":
            raise ValueError("unsupported or malformed tool call")
        ids = [call[k] for k in ("id", "call_id") if k in call]
        if not ids or not all(_identifier(key) for key in ids) or any(key in aliases for key in ids):
            raise ValueError("missing, invalid or ambiguous tool call id")
        fn = call.get("function")
        if not isinstance(fn, dict) or not _identifier(fn.get("name")):
            raise ValueError("invalid tool function")
        arguments = fn.get("arguments")
        if not isinstance(arguments, str) or not isinstance(_parse_json(arguments), dict):
            raise ValueError("tool arguments must be a JSON object string")
        calls.append({"id": ids[0], "type": "function", "function": {"name": fn["name"], "arguments": arguments}})
        aliases.update(dict.fromkeys(ids, ids[0]))
    return calls, aliases


def _replay_messages(rows, system_prompt: Any) -> tuple[list[dict], int]:
    """(replay messages, skipped internal rows). An assistant row with no
    visible content and no calls carries only reasoning sidecars: no chat
    schema can express it, so it is skipped and COUNTED, never faked."""
    messages = []
    skipped = 0
    if system_prompt is not None:
        messages.append({"role": "system", "content": _content(system_prompt, "system")})
    pending: set[str] = set()
    aliases: dict[str, str] = {}
    for row in rows:
        role = row["role"]
        if (role == "assistant" and row["tool_calls"] is None
                and row["content"] in (None, "")):
            skipped += 1
            continue
        if role == "session_meta" or (row.get("display_kind") not in (None, "", "steer", "hidden")):
            continue  # UI-only notices; model-only hidden working context is intentionally retained
        try:
            if role not in ("user", "assistant", "tool", "system", "developer"):
                raise ValueError("unsupported role")
            if pending and role != "tool":
                raise ValueError("tool results must follow their assistant call group")
            msg = {"role": role, "content": _content(row["content"], role)}
            if role == "assistant":
                calls, aliases = _openai_calls(row["tool_calls"])
                if calls:
                    msg["tool_calls"] = calls
                    pending = {call["id"] for call in calls}
                elif msg["content"] is None:
                    raise ValueError("assistant message has neither content nor calls")
            elif role == "tool":
                stored_id = row["tool_call_id"]
                call_id = aliases.get(stored_id) if _identifier(stored_id) else None
                if call_id is None or call_id not in pending:
                    raise ValueError("tool result has no pending matching call")
                msg["tool_call_id"] = call_id
                pending.remove(call_id)
            messages.append(msg)
        except (ValueError, TypeError, RecursionError) as exc:
            # Do not echo malformed cells (they can contain credentials).
            raise ValueError(f"invalid replay message at row {row['id']}") from exc
    if pending:
        raise ValueError("replay ends with incomplete tool results")
    return messages, skipped


def _archive_row(row: dict) -> dict:
    # SQLite BLOBs (e.g. display_identity) are not JSON. Keep their bytes
    # explicitly typed rather than trying an encoding or dropping the column.
    return {key: {"encoding": "base64", "data": b64encode(value).decode("ascii")}
            if isinstance(value, bytes) else value for key, value in row.items()}


@router.get("/sessions/{session_id}/export")
async def export_messages(session_id: str, request: Request, format: Literal["openai", "archive"] = "openai") -> dict:
    """Export validated OpenAI messages or the selected segment's raw rows."""
    _require_export_token(request)
    return await asyncio.to_thread(_export_session, session_id, format)


def _export_session(session_id: str, format: str) -> dict:
    try:
        with closing(_connect()) as con:
            # One snapshot for the prompt and rows; prevents a concurrent edit
            # from mixing session metadata with a different message generation.
            con.execute("BEGIN")
            sess = con.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if not sess:
                raise HTTPException(status_code=404, detail="session not found")
            session = dict(sess)
            system_prompt = session.get("system_prompt")
            if session.get("system_prompt_hash"):
                pinned = con.execute("SELECT prompt FROM system_prompts WHERE hash = ?",
                                     (session["system_prompt_hash"],)).fetchone()
                if pinned is not None:
                    system_prompt = pinned["prompt"]
            active = " AND active = 1" if format == "openai" else ""
            rows = [dict(row) for row in con.execute(
                "SELECT * FROM messages WHERE session_id = ?" + active + " ORDER BY id", (session_id,))]
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="state.db unreadable") from exc

    meta = {
        "generator": "hermes-agent-trace-viewer/1.0",
        "session_id": session_id,
        "title": session["title"] or session["display_name"],
        "model": session["model"],
        "started_at": _ts(session["started_at"]),
        "exported_at": datetime.now(tz=timezone.utc).isoformat(),
    }
    if format == "archive":
        meta.update(schema="hermes-state-db-rows", row_count=len(rows))
        return {"meta": meta, "system_prompt": _archive_row({"value": system_prompt})["value"],
                "session": _archive_row(session), "rows": [_archive_row(row) for row in rows]}
    try:
        messages, skipped = _replay_messages(rows, system_prompt)
    except (ValueError, TypeError, RecursionError) as exc:
        raise HTTPException(status_code=422, detail="Session cannot be exported as OpenAI replay: "
                            f"{exc if type(exc) is ValueError else 'invalid message content'}. Use the raw archive.") from exc
    meta.update(schema="openai-chat-completions-messages", message_count=len(messages),
                skipped_reasoning_only_rows=skipped)
    return {"meta": meta, "messages": messages}
