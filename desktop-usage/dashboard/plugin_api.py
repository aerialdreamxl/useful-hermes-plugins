"""desktop-usage — dashboard backend (read-only).

Mounted by the web server at ``/api/plugins/desktop-usage/``.

Purpose: serve the raw grouped rows the DSH-style usage board folds client-side
(PROMPT.md §4: bucketing lives in plugin.js, this router stays thin).

Endpoint:
- ``GET /report``  — three row sets covering ALL history:
    usageRows    [date, model, task, input, output, cache_read, cache_write,
                  reasoning, calls, providerName, routeId]
                                          ← grouped by day, model, task and endpoint
    sessionRows  [date, sessions]          ← sessions GROUP BY day-of-started_at
    messageRows  [date, hour, count]       ← messages JOIN sessions, grouped by
                  (session-start day, message-local hour)

Attribution contracts (PROMPT.md §3 / §7):
- session/message counts attribute to the session's START day (D3 + §6 baseline
  counts messages by s.started_at window); tokens attribute to the usage row's
  first_seen day (§3 table).
- Hours/dates use the Beijing offset ('+8 hours'), per §2.1.
- Main-chat rows carry task='' (P5: NOT 'chat').

Safety: every connection opens state.db with PRAGMA query_only = ON via a
mode=ro URI — this backend can never write the session store.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Lock
from typing import Any

from fastapi import APIRouter, HTTPException

router = APIRouter()
logger = logging.getLogger(__name__)

_TZ = "+8 hours"  # PROMPT.md §2.1: Beijing calendar days


# ---------------------------------------------------------------------------
# state.db resolution (same recipe as agent-trace-viewer)
# ---------------------------------------------------------------------------

def _state_db_path() -> Path:
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        home = os.environ.get("HERMES_HOME")
        if not home:
            raise HTTPException(status_code=503, detail="Hermes home not found")
        db_path = Path(home) / "state.db"
    else:
        db_path = get_hermes_home() / "state.db"
    if not db_path.is_file():
        raise HTTPException(status_code=503, detail="state.db not found")
    return db_path


def _connect(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    con.execute("PRAGMA query_only = ON")
    return con


def _normalize_url(value: Any) -> str:
    return value.strip().rstrip("/") if isinstance(value, str) else ""


def _provider_names(config_path: Path) -> dict[str, str]:
    """Index only configured labels and URLs, keeping configuration read-only."""
    try:
        from hermes_cli.config_backend import read_config_doc_readonly
        from hermes_cli.config import _expand_env_vars

        config = read_config_doc_readonly(config_path)
    except Exception:
        return {}  # Missing/unreadable config cannot prove a provider name.
    if not isinstance(config, dict):
        return {}

    names_by_url: dict[str, set[str]] = {}

    def remember(name: Any, base_url: Any) -> None:
        url = _normalize_url(_expand_env_vars(base_url)) if isinstance(base_url, str) else ""
        if url and isinstance(name, str) and name.strip():
            names_by_url.setdefault(url, set()).add(name.strip())

    legacy = config.get("custom_providers")
    if isinstance(legacy, list):
        for entry in legacy:
            if isinstance(entry, dict):
                remember(entry.get("name"), entry.get("base_url"))

    # Hermes v12 migrated custom_providers to the user-defined providers map.
    providers = config.get("providers")
    if isinstance(providers, dict):
        for key, entry in providers.items():
            if isinstance(entry, dict):
                remember(entry.get("name") or key, entry.get("api") or entry.get("base_url"))

    return {url: next(iter(names)) for url, names in names_by_url.items() if len(names) == 1}


def _usage_rows(con: sqlite3.Connection, names: dict[str, str]) -> list[list[Any]]:
    columns = {row[1] for row in con.execute("PRAGMA table_info(session_model_usage)")}
    required = {"first_seen", "model", "task", "input_tokens", "output_tokens",
                "cache_read_tokens", "cache_write_tokens", "reasoning_tokens", "api_call_count"}
    if not required <= columns:
        raise HTTPException(status_code=503, detail="state.db usage schema unavailable")
    endpoint = "billing_base_url" if "billing_base_url" in columns else "NULL"
    raw = con.execute(
        f"""
        SELECT date(first_seen, 'unixepoch', '{_TZ}') AS day, model,
               COALESCE(task, '') AS task, {endpoint} AS route_url,
               COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0),
               COALESCE(SUM(cache_read_tokens), 0), COALESCE(SUM(cache_write_tokens), 0),
               COALESCE(SUM(reasoning_tokens), 0), COALESCE(SUM(api_call_count), 0)
        FROM session_model_usage
        WHERE date(first_seen, 'unixepoch', '{_TZ}') IS NOT NULL
        GROUP BY day, model, task, route_url
        """
    )
    buckets: dict[tuple[Any, str, str, str], list[int]] = {}
    route_ids: dict[str, str] = {}
    for day, model, task, route_url, *counts in raw:
        url = _normalize_url(route_url)
        key = (day, model, task, url)
        if key not in buckets:
            buckets[key] = counts
        else:
            buckets[key] = [a + b for a, b in zip(buckets[key], counts)]
        if url not in route_ids:
            route_ids[url] = str(len(route_ids))  # Opaque ID, scoped to this report.
    return [[day, model, task, *counts, names.get(url), route_ids[url]]
            for (day, model, task, url), counts in buckets.items()]


# ---------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------

@router.get("/report")
def get_report() -> dict[str, Any]:
    """All-history grouped rows; the desktop half folds windows/peaks/ramps.

    Rows use arrays to keep the JSON small. The desktop controls when to
    refresh; the frontend date range does not change the query.
    """
    db_path = _state_db_path()
    try:
        con = _connect(db_path)
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail="state.db unreadable") from exc

    try:
        with closing(con):
            names = _provider_names(db_path.with_name("config.yaml"))
            con.execute("BEGIN")  # All three reads share one snapshot.
            return _report_rows(con, names)
    except sqlite3.Error as exc:
        logger.warning("desktop-usage could not read report: %s", type(exc).__name__)
        detail = "state.db report unavailable"
        if str(exc).startswith(("no such table:", "no such column:")):
            detail = "state.db usage schema unavailable"
        raise HTTPException(status_code=503, detail=detail) from exc


def _report_rows(con: sqlite3.Connection, names: dict[str, str]) -> dict[str, Any]:
    usage_rows = _usage_rows(con, names)

    session_rows = con.execute(
        f"""
        SELECT date(started_at, 'unixepoch', '{_TZ}') AS day,
               COUNT(*)
        FROM sessions
        WHERE date(started_at, 'unixepoch', '{_TZ}') IS NOT NULL
        GROUP BY day
        """
    ).fetchall()

    # Attribute to the session start day; use the message's own local hour.
    # 口径：只数模型可见的对话行（user/assistant/tool 且 active=1），排除宿主内部
    # 通知行（session_meta/model_switch/steer/failed_turn 等 display_kind）与
    # compacted/rewound 存储行——否则热力图随宿主新增通知类型漂移（约 0.4%+ 虚高）。
    # 旧 schema 缺 role/active 列时退回全量计数（不炸报告）。
    msg_cols = {r[1] for r in con.execute("PRAGMA table_info(messages)")}
    vis = []
    if "role" in msg_cols:
        vis.append("m.role IN ('user', 'assistant', 'tool')")
    if "active" in msg_cols:
        vis.append("COALESCE(m.active, 1) = 1")
    vis_sql = (" AND " + " AND ".join(vis)) if vis else ""
    message_rows = con.execute(
        f"""
        SELECT date(s.started_at, 'unixepoch', '{_TZ}') AS day,
               CAST(strftime('%H', m.timestamp, 'unixepoch', '{_TZ}') AS INTEGER) AS hour,
               COUNT(*)
        FROM messages m
        JOIN sessions s ON s.id = m.session_id
        WHERE date(s.started_at, 'unixepoch', '{_TZ}') IS NOT NULL
          AND strftime('%H', m.timestamp, 'unixepoch', '{_TZ}') IS NOT NULL
          {vis_sql}
        GROUP BY day, hour
        """
    ).fetchall()

    return {
        "tz": _TZ,
        "usageRows": usage_rows,
        "sessionRows": [list(r) for r in session_rows],
        "messageRows": [list(r) for r in message_rows],
    }


# ---------------------------------------------------------------------------
# v0.5 leaderboards (docs/LEADERBOARDS-CONTRACT.md). Separate from /report:
# fetch/merge/cache live in the sibling self-contained module leaderboards.py.
# ---------------------------------------------------------------------------

_leaderboards_module = None
_leaderboards_load_lock = Lock()


def _load_leaderboards_module():
    """Load the self-contained sibling on demand; cache only a successful import."""
    global _leaderboards_module
    with _leaderboards_load_lock:
        if _leaderboards_module is None:
            path = Path(__file__).resolve().parent / "leaderboards.py"
            spec = importlib.util.spec_from_file_location("desktop_usage_leaderboards", path)
            if spec is None or spec.loader is None:
                raise ImportError("leaderboards.py not loadable")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _leaderboards_module = module
        return _leaderboards_module


def _local_models_for_leaderboards(lb) -> list[dict[str, Any]]:
    """All-history per-model aggregation; degrade to [] when state.db is absent
    (the board must still render; local overlays are best-effort)."""
    try:
        db_path = _state_db_path()
    except HTTPException:
        return []
    try:
        con = _connect(db_path)
    except sqlite3.Error:
        return []
    try:
        with closing(con):
            names = _provider_names(db_path.with_name("config.yaml"))
            return lb.aggregate_local_models(con, names, _normalize_url)
    except (sqlite3.Error, ValueError) as exc:
        logger.warning("desktop-usage leaderboards local join skipped: %s", type(exc).__name__)
        return []


def _configured_models_for_leaderboards(lb) -> list[dict[str, Any]]:
    """v0.5.1: model ids configured in this profile's providers (read-only).

    Unreadable/missing config degrades to an empty list (no highlight), never
    blocks the chart; state.db absence likewise yields no configured models.
    """
    try:
        db_path = _state_db_path()
        from hermes_cli.config_backend import read_config_doc_readonly
        config = read_config_doc_readonly(db_path.with_name("config.yaml"))
    except Exception:
        return []
    return lb.collect_configured_models(config)


@router.get("/leaderboards")
def get_leaderboards(refresh: int = 0) -> dict[str, Any]:
    """Cost x leaderboard-score point cloud data (contract-frozen shape).

    Cached raw boards (24h) + always-recomputed local join. ``refresh=1`` skips
    the freshness window but stays inside the fetch budget; a failed refresh
    returns the stale cache with ``stale:true`` instead of erroring.
    """
    try:
        lb = _load_leaderboards_module()
    except Exception as exc:
        logger.warning("desktop-usage leaderboards import failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="leaderboard data unavailable") from exc
    local_models = _local_models_for_leaderboards(lb)
    configured_models = _configured_models_for_leaderboards(lb)
    try:
        return lb.build_response(local_models, refresh=bool(refresh),
                                 configured_models=configured_models)
    except lb.LeaderboardsUnavailable as exc:
        raise HTTPException(status_code=503, detail="leaderboard data unavailable") from exc
