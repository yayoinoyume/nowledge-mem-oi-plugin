#!/usr/bin/env python3
"""Nowledge Mem real thread-capture hook and backfill CLI for egoist/oi.

Reads oi's event-sourced SQLite database (`oi.db`) read-only, walks the active
branch from `sessions.head` back to root (preserving `/rewind` branches and
retaining pre-compaction history), converts messages to Nowledge Mem's
ThreadMessage schema, and persists them via create-then-checkpointed-append
with `X-Nmem-Space-Protocol: exact-v1`.

Zero third-party dependencies (Python 3 standard library only).
In `--hook` mode, always exits 0 (fail-open) so a Mem outage never disrupts oi.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import http.client
import json
import os
import sqlite3
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

SOURCE_APP = "oi"
DEFAULT_API_URL = "http://127.0.0.1:14242"
SPACE_PROTOCOL_HEADER = "exact-v1"
DEFAULT_TIMEOUT_MS = 120_000
MIN_TIMEOUT_MS = 1_000
MAX_TIMEOUT_MS = 1_800_000
MAX_TOOL_SNIPPET_CHARS = 500
SELF_TOOL_PREFIX = "nowledge_mem_"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


# ---------------------------------------------------------------------------
# Path & Config Resolution
# ---------------------------------------------------------------------------


def resolve_oi_config_home(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "oi"
    return Path.home() / ".config" / "oi"


def resolve_oi_db_path(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    env_db = os.environ.get("OI_DB", "").strip()
    if env_db:
        return Path(env_db).expanduser()
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        return Path(xdg_data).expanduser() / "oi" / "oi.db"
    return Path.home() / ".local" / "share" / "oi" / "oi.db"


def resolve_plugin_state_dir(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser()
    return Path.home() / ".nowledge-mem" / "plugins" / "oi"


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _extract_oi_plugin_options(cfg: dict[str, Any]) -> dict[str, Any]:
    plugins_cfg = cfg.get("plugins") if isinstance(cfg.get("plugins"), dict) else {}
    oi_plugin_cfg = plugins_cfg.get("nowledge-mem") if isinstance(plugins_cfg.get("nowledge-mem"), dict) else {}
    opts = oi_plugin_cfg.get("options")
    return opts if isinstance(opts, dict) else {}


def _load_project_oi_options(oi_home: Path, session_cwd: str | None) -> dict[str, Any]:
    """Load per-project `plugins["nowledge-mem"].options` matching oi's layering."""
    if not session_cwd or not session_cwd.strip():
        return {}
    merged: dict[str, Any] = {}
    cwd_path = Path(session_cwd).expanduser()
    try:
        resolved_cwd = str(cwd_path.resolve())
    except OSError:
        resolved_cwd = str(cwd_path)

    # 1. <oi_config_home>/projects.json (keyed by project path)
    projects_doc = _read_json_file(oi_home / "projects.json")
    for key in (session_cwd, resolved_cwd):
        entry = projects_doc.get(key)
        if isinstance(entry, dict):
            merged.update(_extract_oi_plugin_options(entry))

    # 2. <cwd>/.oi/config.json (highest precedence among oi config layers)
    local_oi_cfg = _read_json_file(cwd_path / ".oi" / "config.json")
    merged.update(_extract_oi_plugin_options(local_oi_cfg))
    return merged


def _first_non_empty(*values: Any) -> str | None:
    for v in values:
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def resolve_timeout_ms(override_ms: int | None = None) -> int:
    raw = override_ms
    if raw is None:
        env_val = os.environ.get("NMEM_SYNC_TIMEOUT_MS", "").strip()
        if env_val:
            try:
                raw = int(env_val)
            except ValueError:
                raw = DEFAULT_TIMEOUT_MS
        else:
            raw = DEFAULT_TIMEOUT_MS
    return max(MIN_TIMEOUT_MS, min(MAX_TIMEOUT_MS, raw))


@dataclass(frozen=True)
class ResolvedMemConfig:
    api_url: str
    api_key: str | None
    space: str | None
    agent_id: str | None
    host_agent_id: str | None
    timeout_ms: int


def resolve_mem_config(
    *,
    oi_config_home: Path | None = None,
    plugin_state_dir: Path | None = None,
    global_nmem_config_path: Path | None = None,
    session_cwd: str | None = None,
    space_override: str | None = None,
    api_url_override: str | None = None,
    timeout_ms_override: int | None = None,
) -> ResolvedMemConfig:
    oi_home = oi_config_home or resolve_oi_config_home()
    oi_cfg = _read_json_file(oi_home / "config.json")
    oi_opts = _extract_oi_plugin_options(oi_cfg)
    project_opts = _load_project_oi_options(oi_home, session_cwd)
    # Per-project oi options override global oi options
    effective_oi_opts = {**oi_opts, **project_opts}

    plugin_cfg = _read_json_file((plugin_state_dir or resolve_plugin_state_dir()) / "config.json")
    global_cfg = _read_json_file(global_nmem_config_path or (Path.home() / ".nowledge-mem" / "config.json"))

    api_url = (
        _first_non_empty(
            api_url_override,
            os.environ.get("NMEM_API_URL"),
            project_opts.get("apiUrl"),
            plugin_cfg.get("apiUrl"),
            plugin_cfg.get("api_url"),
            effective_oi_opts.get("apiUrl"),
            global_cfg.get("apiUrl"),
            global_cfg.get("api_url"),
            DEFAULT_API_URL,
        )
        or DEFAULT_API_URL
    ).rstrip("/")

    api_key = _first_non_empty(
        os.environ.get("NMEM_API_KEY"),
        plugin_cfg.get("apiKey"),
        plugin_cfg.get("api_key"),
        global_cfg.get("apiKey"),
        global_cfg.get("api_key"),
    )

    space = _first_non_empty(
        space_override,
        project_opts.get("space"),
        plugin_cfg.get("space"),
        plugin_cfg.get("spaceId"),
        plugin_cfg.get("space_id"),
        effective_oi_opts.get("space"),
        os.environ.get("NMEM_SPACE"),
        os.environ.get("NMEM_SPACE_ID"),
        global_cfg.get("space"),
        global_cfg.get("spaceId"),
        global_cfg.get("space_id"),
    )

    agent_id = _first_non_empty(
        os.environ.get("NMEM_AGENT_ID"),
        project_opts.get("agentId"),
        plugin_cfg.get("agentId"),
        plugin_cfg.get("agent_id"),
        effective_oi_opts.get("agentId"),
        global_cfg.get("agentId"),
        global_cfg.get("agent_id"),
    )

    host_agent_id = _first_non_empty(
        os.environ.get("NMEM_HOST_AGENT_ID"),
        project_opts.get("hostAgentId"),
        plugin_cfg.get("hostAgentId"),
        plugin_cfg.get("host_agent_id"),
        effective_oi_opts.get("hostAgentId"),
        global_cfg.get("hostAgentId"),
        global_cfg.get("host_agent_id"),
    )

    return ResolvedMemConfig(
        api_url=api_url,
        api_key=api_key,
        space=space,
        agent_id=agent_id,
        host_agent_id=host_agent_id,
        timeout_ms=resolve_timeout_ms(timeout_ms_override),
    )


# ---------------------------------------------------------------------------
# SQLite Read-Only Session & Event-Tree Loader
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OiSession:
    id: str
    created_ns: int
    head: str | None
    cwd: str
    title: str
    parent_session: str | None
    agent: str | None


def _has_non_empty_wal(db_path: Path) -> bool:
    wal = Path(f"{db_path}-wal")
    try:
        return wal.exists() and wal.stat().st_size > 0
    except OSError:
        return False


def _open_oi_db_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise FileNotFoundError(f"oi database not found: {db_path}")
    resolved = db_path.resolve()
    uri_base = resolved.as_uri()
    last_err: sqlite3.OperationalError | None = None

    # Retry transient WAL lock/busy errors rather than falling back to immutable=1
    # (immutable=1 ignores -wal and would silently drop uncheckpointed turns).
    for attempt in range(3):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"{uri_base}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT 1 FROM sessions LIMIT 1").fetchone()
            return conn
        except sqlite3.OperationalError as exc:
            last_err = exc
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt < 2:
                time.sleep(0.1 * (attempt + 1))
                continue
            # Only fall back to immutable=1 for readonly-dir errors when no uncheckpointed WAL exists.
            is_readonly_dir_err = "readonly" in msg or "unable to open" in msg
            if is_readonly_dir_err and not _has_non_empty_wal(resolved):
                imm_conn = sqlite3.connect(f"{uri_base}?mode=ro&immutable=1", uri=True, timeout=5.0)
                imm_conn.row_factory = sqlite3.Row
                return imm_conn
            raise

    assert last_err is not None
    raise last_err


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(r["name"]) for r in rows}


def _row_to_session(row: sqlite3.Row, cols: set[str]) -> OiSession:
    return OiSession(
        id=str(row["id"]),
        created_ns=int(row["created_ns"] or 0),
        head=str(row["head"]) if row["head"] else None,
        cwd=str(row["cwd"] or ""),
        title=str(row["title"] or ""),
        parent_session=str(row["parent_session"]) if "parent_session" in cols and row["parent_session"] else None,
        agent=str(row["agent"]) if "agent" in cols and row["agent"] else None,
    )


def load_oi_session(conn: sqlite3.Connection, session_id: str) -> OiSession | None:
    cols = _table_columns(conn, "sessions")
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        return None
    return _row_to_session(row, cols)


def list_recent_root_sessions(conn: sqlite3.Connection, limit: int) -> list[OiSession]:
    cols = _table_columns(conn, "sessions")
    if "parent_session" in cols:
        rows = conn.execute(
            "SELECT * FROM sessions WHERE parent_session IS NULL ORDER BY created_ns DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM sessions ORDER BY created_ns DESC, id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_row_to_session(r, cols) for r in rows]


def _decode_payload(raw_payload: Any) -> dict[str, Any]:
    if isinstance(raw_payload, (bytes, bytearray, memoryview)):
        text = bytes(raw_payload).decode("utf-8", errors="replace")
    elif isinstance(raw_payload, str):
        text = raw_payload
    else:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def walk_active_branch(conn: sqlite3.Connection, session: OiSession) -> list[dict[str, Any]]:
    if not session.head:
        return []
    rows = conn.execute(
        "SELECT id, parent_id, session_id, ts_ns, kind, payload FROM events WHERE session_id = ?",
        (session.id,),
    ).fetchall()
    by_id: dict[str, sqlite3.Row] = {str(r["id"]): r for r in rows}

    branch: list[dict[str, Any]] = []
    seen: set[str] = set()
    curr: str | None = session.head
    while curr and curr not in seen:
        seen.add(curr)
        row = by_id.get(curr)
        if row is None:
            # Handle forked sessions whose parent event lives in another session row
            row = conn.execute(
                "SELECT id, parent_id, session_id, ts_ns, kind, payload FROM events WHERE id = ?",
                (curr,),
            ).fetchone()
            if row is None:
                break
        branch.append(
            {
                "id": str(row["id"]),
                "parent_id": str(row["parent_id"]) if row["parent_id"] else None,
                "ts_ns": int(row["ts_ns"] or 0),
                "kind": str(row["kind"]),
                "payload": _decode_payload(row["payload"]),
            }
        )
        curr = str(row["parent_id"]) if row["parent_id"] else None

    branch.reverse()
    return branch


# ---------------------------------------------------------------------------
# Event -> Nowledge Mem ThreadMessage Conversion
# ---------------------------------------------------------------------------


def _ns_to_iso(ts_ns: int) -> str:
    if ts_ns <= 0:
        return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    sec = ts_ns / 1_000_000_000.0
    return dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _clip(value: Any, limit: int = MAX_TOOL_SNIPPET_CHARS) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except TypeError:
            text = str(value)
    if len(text) <= limit:
        return text
    return text[:limit] + "...(truncated)"


def _extract_user_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    text = payload.get("text")
    if isinstance(text, str) and text.strip():
        parts.append(text.strip())
    blocks = payload.get("blocks")
    if isinstance(blocks, list):
        for blk in blocks:
            if isinstance(blk, dict) and blk.get("type") == "text":
                btext = blk.get("text")
                if isinstance(btext, str) and btext.strip() and btext.strip() not in parts:
                    parts.append(btext.strip())
    return "\n\n".join(parts)


def _strip_pre_fallback_blocks(blocks: list[Any]) -> list[Any]:
    """Mirror oi/src/agent.zig: keep only content blocks after the last `fallback` marker."""
    last_fb = -1
    for idx, blk in enumerate(blocks):
        if isinstance(blk, dict) and blk.get("type") == "fallback":
            last_fb = idx
    return blocks[last_fb + 1 :] if last_fb >= 0 else blocks


def convert_events_to_thread_messages(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    # Map tool_use_id -> (message_index, activity_index) so tool_result folds into assistant metadata.
    pending_tools: dict[str, tuple[int, int]] = {}

    for ev in events:
        kind = ev["kind"]
        payload = ev["payload"]
        ev_id = ev["id"]
        ts_iso = _ns_to_iso(ev["ts_ns"])

        if kind in ("user", "steer"):
            content = _extract_user_text(payload)
            if not content:
                continue
            messages.append(
                {
                    "role": "user",
                    "content": content,
                    "timestamp": ts_iso,
                    "metadata": {
                        "external_id": f"oi-msg-{ev_id}",
                        "source_app": SOURCE_APP,
                    },
                }
            )
            continue

        if kind == "assistant":
            if payload.get("stop_reason") == "refusal":
                continue
            raw_blocks = payload.get("content")
            blocks = _strip_pre_fallback_blocks(raw_blocks) if isinstance(raw_blocks, list) else []
            text_parts: list[str] = []
            tool_activities: list[dict[str, Any]] = []
            for blk in blocks:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text":
                    btext = blk.get("text")
                    if isinstance(btext, str) and btext.strip():
                        text_parts.append(btext.strip())
                elif btype == "tool_use":
                    tool_name = str(blk.get("name") or "tool")
                    tool_id = str(blk.get("id") or "")
                    is_self = tool_name.startswith(SELF_TOOL_PREFIX)
                    activity: dict[str, Any] = {
                        "id": tool_id,
                        "name": tool_name,
                        "status": "called",
                    }
                    if not is_self and "input" in blk:
                        activity["input"] = _clip(blk.get("input"))
                    tool_activities.append(activity)
            content = "\n\n".join(text_parts).strip()
            if not content and tool_activities:
                content = "\n".join(f"[Tool: {a['name']}]" for a in tool_activities)
            if not content:
                continue

            metadata: dict[str, Any] = {
                "external_id": f"oi-msg-{ev_id}",
                "source_app": SOURCE_APP,
            }
            model = payload.get("model")
            if isinstance(model, str) and model.strip():
                metadata["model"] = model.strip()
            if tool_activities:
                metadata["tool_activities"] = tool_activities

            msg_idx = len(messages)
            messages.append(
                {
                    "role": "assistant",
                    "content": content,
                    "timestamp": ts_iso,
                    "metadata": metadata,
                }
            )
            for act_idx, act in enumerate(tool_activities):
                if act.get("id"):
                    pending_tools[act["id"]] = (msg_idx, act_idx)
            continue

        if kind == "tool_result":
            tool_use_id = str(payload.get("tool_use_id") or "")
            tool_name = str(payload.get("name") or "")
            is_error = bool(payload.get("is_error"))
            target = pending_tools.get(tool_use_id)
            if target is not None:
                msg_idx, act_idx = target
                act = messages[msg_idx]["metadata"]["tool_activities"][act_idx]
                matched_name = str(act.get("name") or "")
                is_self = tool_name.startswith(SELF_TOOL_PREFIX) or matched_name.startswith(SELF_TOOL_PREFIX)
                act["status"] = "error" if is_error else "done"
                act["success"] = not is_error
                if not is_self:
                    raw_out = _clip(payload.get("content"))
                    if is_error:
                        act["error"] = raw_out
                    elif raw_out:
                        act["output"] = raw_out
            continue

        # Explicitly ignore `context`, `compaction`, `tool_activation`, etc.

    return messages


def has_user_and_assistant(messages: list[dict[str, Any]]) -> bool:
    has_user = any(m.get("role") == "user" for m in messages)
    has_asst = any(m.get("role") == "assistant" for m in messages)
    return has_user and has_asst


def derive_thread_title(session: OiSession, messages: list[dict[str, Any]]) -> str:
    if session.title.strip():
        return session.title.strip()[:120]
    for m in messages:
        if m.get("role") == "user":
            lines = str(m.get("content", "")).strip().splitlines()
            if lines and lines[0].strip():
                return lines[0].strip()[:120]
    return f"oi session {session.id}"


def stable_thread_id(session_id: str) -> str:
    return f"{SOURCE_APP}-{session_id}".lower()


# ---------------------------------------------------------------------------
# Fingerprinting, Delta Selection & Lane Isolation
# ---------------------------------------------------------------------------


def message_fingerprint(msg: dict[str, Any]) -> str:
    """Stable hash of a message excluding volatile timestamps."""
    meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
    canonical = json.dumps(
        {
            "role": msg.get("role"),
            "content": msg.get("content"),
            "external_id": meta.get("external_id"),
            "tool_activities": meta.get("tool_activities"),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def prefix_fingerprint(messages: list[dict[str, Any]]) -> str:
    h = hashlib.sha256()
    for msg in messages:
        fp = message_fingerprint(msg)
        encoded = fp.encode("utf-8")
        h.update(f"{len(encoded)}:".encode("ascii"))
        h.update(encoded)
    return h.hexdigest()


def session_sync_lane_key(config: ResolvedMemConfig, session_id: str) -> str:
    """Hash destination credentials/lane so plaintext api_key is never stored."""
    lane_raw = json.dumps(
        [
            config.api_url,
            config.api_key,
            config.space,
            config.agent_id,
            config.host_agent_id,
            session_id,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(lane_raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DeltaSelection:
    messages: list[dict[str, Any]]
    start: int
    end: int
    reset: bool
    next_count: int
    next_last_external_id: str | None
    next_prefix_fingerprint: str


def _full_reset_delta(
    messages: list[dict[str, Any]],
    last_ext: str | None,
    full_fp: str,
) -> DeltaSelection:
    return DeltaSelection(
        messages=list(messages),
        start=0,
        end=len(messages),
        reset=True,
        next_count=len(messages),
        next_last_external_id=last_ext,
        next_prefix_fingerprint=full_fp,
    )


def select_acknowledged_delta(
    messages: list[dict[str, Any]],
    ack: dict[str, Any] | None,
) -> DeltaSelection:
    full_fp = prefix_fingerprint(messages)
    last_ext = messages[-1]["metadata"]["external_id"] if messages else None

    if not ack or not isinstance(ack, dict):
        return _full_reset_delta(messages, last_ext, full_fp)

    prev_count = ack.get("count")
    prev_fp = ack.get("prefix_fingerprint")
    prev_last_ext = ack.get("last_external_id")

    if _is_non_neg_int(prev_count) and 0 < prev_count <= len(messages):
        prefix = messages[:prev_count]
        prefix_last_ext = prefix[-1]["metadata"]["external_id"]
        if prefix_fingerprint(prefix) == prev_fp and prefix_last_ext == prev_last_ext:
            delta_msgs = messages[prev_count:]
            return DeltaSelection(
                messages=delta_msgs,
                start=prev_count,
                end=len(messages),
                reset=False,
                next_count=len(messages),
                next_last_external_id=last_ext,
                next_prefix_fingerprint=full_fp,
            )

    # Branch rewound or prefix diverged -> reset and replay full active branch
    return _full_reset_delta(messages, last_ext, full_fp)


# ---------------------------------------------------------------------------
# Strict Non-Redirecting HTTP Client & Mem Protocol Helpers
# ---------------------------------------------------------------------------


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


@dataclass(frozen=True)
class HttpResponse:
    ok: bool
    status: int
    data: Any


class MemHttpClient:
    def __init__(self, config: ResolvedMemConfig) -> None:
        self.config = config
        parsed = urllib.parse.urlparse(config.api_url)
        self._scheme_valid = parsed.scheme in ("http", "https") and bool(parsed.hostname)
        host = (parsed.hostname or "").strip().lower()
        handlers: list[Any] = [_NoRedirectHandler()]
        if host in LOOPBACK_HOSTS:
            # Never route local 127.0.0.1 / localhost traffic through corporate HTTP_PROXY.
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)
        self._resolved_space_id: str | None = None
        self._space_resolved = False

    def _headers(self, include_content_type: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "X-Nmem-Space-Protocol": SPACE_PROTOCOL_HEADER,
        }
        if include_content_type:
            headers["Content-Type"] = "application/json"
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
            headers["X-NMEM-API-Key"] = self.config.api_key
        headers.setdefault("User-Agent", "nmem/0.10.118")
        return headers

    def raw_request(self, method: str, path: str, body: dict[str, Any] | None = None) -> HttpResponse:
        if not self._scheme_valid:
            return HttpResponse(ok=False, status=0, data={"error": f"Invalid api_url scheme: {self.config.api_url!r}"})
        url = f"{self.config.api_url}{path}"
        data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data_bytes,
            headers=self._headers(body is not None),
            method=method,
        )
        timeout_sec = self.config.timeout_ms / 1000.0
        try:
            with self._opener.open(req, timeout=timeout_sec) as resp:
                status = int(resp.getcode() or 200)
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = _safe_json_loads(raw)
                if 300 <= status < 400:
                    return HttpResponse(ok=False, status=status, data={"error": f"Redirect refused ({status})"})
                return HttpResponse(ok=200 <= status < 300, status=status, data=parsed)
        except urllib.error.HTTPError as exc:
            raw = ""
            try:
                raw = exc.read().decode("utf-8", errors="replace")
            except OSError:
                pass
            return HttpResponse(ok=False, status=int(exc.code), data=_safe_json_loads(raw))
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
            return HttpResponse(ok=False, status=0, data={"error": str(exc)})

    def resolve_space_id(self) -> str | None:
        if not self.config.space:
            return None
        if self._space_resolved:
            return self._resolved_space_id
        res = self.raw_request("GET", "/spaces")
        if not res.ok:
            raise RuntimeError(f"Failed to fetch /spaces roster (HTTP {res.status})")
        resolved = match_space_from_roster(res.data, self.config.space)
        self._resolved_space_id = resolved
        self._space_resolved = True
        return resolved

    def post_json(self, path: str, body: dict[str, Any]) -> HttpResponse:
        payload = dict(body)
        if "space_id" not in payload and self.config.space:
            try:
                resolved = self.resolve_space_id()
            except RuntimeError as exc:
                return HttpResponse(ok=False, status=0, data={"error": str(exc)})
            if resolved:
                payload["space_id"] = resolved
        return self.raw_request("POST", path, payload)


def _safe_json_loads(raw: str) -> Any:
    if not raw or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return {"raw": raw[:500]}


def _norm_space(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return unicodedata.normalize("NFKC", value).strip().lower()


def match_space_from_roster(roster: Any, reference: str) -> str:
    spaces = roster if isinstance(roster, list) else (roster.get("spaces") if isinstance(roster, dict) else [])
    if not isinstance(spaces, list):
        spaces = []

    exact = [
        s["id"]
        for s in spaces
        if isinstance(s, dict)
        and isinstance(s.get("id"), str)
        and s["id"] != ""
        and (s["id"] == reference or s.get("key") == reference)
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise RuntimeError(f"Ambiguous space reference '{reference}' matched {len(exact)} spaces by id/key")

    target = _norm_space(reference)
    by_name: list[str] = []
    for s in spaces:
        if not isinstance(s, dict) or not isinstance(s.get("id"), str) or s["id"] == "":
            continue
        candidates = [s.get("name")]
        if isinstance(s.get("aliases"), list):
            candidates.extend(s["aliases"])
        if any(_norm_space(c) == target for c in candidates):
            by_name.append(s["id"])
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        raise RuntimeError(f"Ambiguous space name '{reference}' matched {len(by_name)} spaces")
    raise RuntimeError(f"Space '{reference}' not found in /spaces roster")


# ---------------------------------------------------------------------------
# Persistence Acknowledgement & Error Classification
# ---------------------------------------------------------------------------


def _is_non_neg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def create_acknowledged_remote_count(data: Any, expected_thread_id: str) -> int | None:
    if not isinstance(data, dict):
        return None
    thread = data.get("thread")
    if not isinstance(thread, dict) or thread.get("thread_id") != expected_thread_id:
        return None
    if _is_non_neg_int(thread.get("message_count")):
        return int(thread["message_count"])
    if isinstance(data.get("messages"), list):
        return len(data["messages"])
    return None


def append_acknowledged_remote_count(data: Any) -> int | None:
    if not isinstance(data, dict):
        return None
    if data.get("success") is not True:
        return None
    if not _is_non_neg_int(data.get("messages_added")):
        return None
    if not _is_non_neg_int(data.get("total_messages")):
        return None
    return int(data["total_messages"])


def is_checkpointed_append_ack(data: Any) -> bool:
    return append_acknowledged_remote_count(data) is not None and isinstance(data, dict) and data.get("append_mode") == "checkpointed"


def _body_lower(data: Any) -> str:
    if data is None:
        return ""
    try:
        return json.dumps(data, ensure_ascii=False).lower()
    except TypeError:
        return str(data).lower()


def is_thread_already_exists(status: int, data: Any) -> bool:
    if isinstance(data, dict):
        err_code = data.get("error_code")
        if isinstance(err_code, str) and err_code.strip():
            return err_code.strip().lower() in ("thread_already_exists", "already_exists")
    if status == 409:
        return True
    low = _body_lower(data)
    return any(
        phrase in low
        for phrase in ("thread already exists", "already exists in space", "already exists", "thread exists")
    )


def is_checkpoint_conflict(data: Any) -> bool:
    return isinstance(data, dict) and data.get("error_code") == "checkpoint_conflict"


def is_thread_not_found(status: int, data: Any) -> bool:
    if isinstance(data, dict) and data.get("error_code") == "thread_not_found":
        return True
    if status == 404:
        return True
    return status == 400 and "thread not found" in _body_lower(data)


# ---------------------------------------------------------------------------
# Atomic, File-Locked Cursor Store (sandbox-resilient)
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _state_file_lock(state_file: Path) -> Iterator[None]:
    """Best-effort advisory file lock to prevent lost updates across concurrent sessions."""
    lock_path = state_file.with_suffix(state_file.suffix + ".lock")
    fh = None
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+", encoding="utf-8")
        if os.name == "nt":
            import msvcrt  # type: ignore[import-not-found]

            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    except OSError:
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
            fh = None
    try:
        yield
    finally:
        if fh is not None:
            try:
                if os.name == "nt":
                    import msvcrt  # type: ignore[import-not-found]

                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass


def load_sync_state(state_file: Path) -> dict[str, Any]:
    data = _read_json_file(state_file)
    lanes = data.get("lanes")
    return {"version": 1, "lanes": lanes if isinstance(lanes, dict) else {}}


def save_sync_state(state_file: Path, state: dict[str, Any]) -> bool:
    """Persist state atomically; return False cleanly if sandbox blocks writes."""
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".sync_state_", suffix=".tmp", dir=str(state_file.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, state_file)
        except OSError:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            return False
        return True
    except OSError:
        return False


def update_sync_lane_atomically(state_file: Path, lane_key: str, lane_entry: dict[str, Any]) -> bool:
    """Re-read sync_state.json under advisory lock, merge one lane, and write atomically."""
    with _state_file_lock(state_file):
        latest = load_sync_state(state_file)
        latest["lanes"][lane_key] = lane_entry
        return save_sync_state(state_file, latest)


# ---------------------------------------------------------------------------
# Core Session Sync Engine
# ---------------------------------------------------------------------------


def sync_session(
    *,
    conn: sqlite3.Connection,
    client: MemHttpClient,
    session_id: str,
    state_file: Path,
    force: bool = False,
    include_subagents: bool = False,
) -> dict[str, Any]:
    session = load_oi_session(conn, session_id)
    if session is None:
        return {"skipped": True, "reason": "session_not_found", "session_id": session_id}
    if not include_subagents and session.parent_session is not None:
        return {"skipped": True, "reason": "subagent_session", "session_id": session_id}

    events = walk_active_branch(conn, session)
    messages = convert_events_to_thread_messages(events)
    tid = stable_thread_id(session.id)
    if not has_user_and_assistant(messages):
        return {"skipped": True, "reason": "incomplete_turn", "thread_id": tid}

    title = derive_thread_title(session, messages)
    state_doc = load_sync_state(state_file)
    lane_key = session_sync_lane_key(client.config, session.id)
    lane = state_doc["lanes"].get(lane_key) if isinstance(state_doc["lanes"].get(lane_key), dict) else {}

    ack = None if force else lane.get("acknowledged")
    delta = select_acknowledged_delta(messages, ack)
    if not delta.messages:
        return {"skipped": True, "reason": "already_synced", "thread_id": tid, "messages_saved": 0}

    create_body: dict[str, Any] = {
        "thread_id": tid,
        "title": title,
        "messages": messages,
        "source": SOURCE_APP,
        "project": session.cwd,
        "workspace": session.cwd,
    }

    already_created = bool(lane.get("created"))
    if already_created:
        response = HttpResponse(ok=False, status=409, data={"detail": "thread already created locally"})
        action = "appended"
    else:
        response = client.post_json("/threads", create_body)
        action = "created"

    checkpointed = False
    persisted_count = len(delta.messages)
    append_path = f"/threads/{urllib.parse.quote(tid, safe='')}/append"

    if not response.ok and is_thread_already_exists(response.status, response.data):
        already_created = True
        append_body: dict[str, Any] = {
            "messages": delta.messages,
            "deduplicate": True,
            "idempotency_key": f"{SOURCE_APP}:live:{tid}:{delta.start}-{delta.end}:{delta.next_prefix_fingerprint}",
        }
        if ack and not delta.reset and _is_non_neg_int(ack.get("remote_count")):
            append_body["expected_message_count"] = ack["remote_count"]
            checkpointed = True
        response = client.post_json(append_path, append_body)
        action = "appended"

    if not response.ok and checkpointed and is_checkpoint_conflict(response.data):
        reconcile_body: dict[str, Any] = {
            "messages": messages,
            "deduplicate": True,
            "idempotency_key": f"{SOURCE_APP}:reconcile:{tid}:{delta.next_prefix_fingerprint}",
        }
        response = client.post_json(append_path, reconcile_body)
        checkpointed = False
        persisted_count = len(messages)
        action = "reconciled"

    if not response.ok and is_thread_not_found(response.status, response.data):
        already_created = False
        response = client.post_json("/threads", create_body)
        action = "created"
        checkpointed = False
        persisted_count = len(messages)

    if not response.ok:
        return {
            "success": False,
            "error": f"Thread save failed (HTTP {response.status})",
            "thread_id": tid,
            "messages_saved": 0,
        }

    remote_count = (
        create_acknowledged_remote_count(response.data, tid)
        if action == "created"
        else append_acknowledged_remote_count(response.data)
    )
    if remote_count is None:
        return {
            "success": False,
            "error": "Thread save lacked explicit persistence acknowledgement; cursor preserved",
            "thread_id": tid,
            "messages_saved": 0,
        }
    if checkpointed and not is_checkpointed_append_ack(response.data):
        return {
            "success": False,
            "error": "Thread append was not acknowledged as checkpointed; cursor preserved",
            "thread_id": tid,
            "messages_saved": 0,
        }

    lane_entry = {
        "created": True,
        "thread_id": tid,
        "acknowledged": {
            "count": delta.next_count,
            "remote_count": remote_count,
            "last_external_id": delta.next_last_external_id,
            "prefix_fingerprint": delta.next_prefix_fingerprint,
        },
    }
    state_saved = update_sync_lane_atomically(state_file, lane_key, lane_entry)

    return {
        "success": True,
        "action": action,
        "checkpoint_reset": delta.reset,
        "thread_id": tid,
        "messages_saved": persisted_count,
        "remote_count": remote_count,
        "state_saved": state_saved,
        "title": title,
    }


# ---------------------------------------------------------------------------
# CLI Entrypoints
# ---------------------------------------------------------------------------


def run_hook_mode(args: argparse.Namespace) -> int:
    try:
        raw_stdin = ""
        if not sys.stdin.isatty():
            raw_stdin = sys.stdin.read()
        payload = _safe_json_loads(raw_stdin)
        if not isinstance(payload, dict):
            payload = {}

        if payload.get("stop_hook_active") is True:
            return 0
        if isinstance(payload.get("agent"), str) and payload["agent"].strip():
            return 0

        session_id = _first_non_empty(payload.get("session_id"), os.environ.get("OI_SESSION_ID"))
        if not session_id:
            return 0

        db_path = resolve_oi_db_path(args.db)
        if not db_path.exists():
            return 0

        state_dir = resolve_plugin_state_dir(args.state_dir)
        oi_home = resolve_oi_config_home(args.oi_config_dir)
        conn = _open_oi_db_readonly(db_path)
        try:
            session = load_oi_session(conn, session_id)
            session_cwd = session.cwd if session else _first_non_empty(payload.get("cwd"))
            config = resolve_mem_config(
                oi_config_home=oi_home,
                plugin_state_dir=state_dir,
                session_cwd=session_cwd,
                space_override=args.space,
                api_url_override=args.api_url,
                timeout_ms_override=args.timeout_ms,
            )
            client = MemHttpClient(config)
            sync_session(
                conn=conn,
                client=client,
                session_id=session_id,
                state_file=state_dir / "sync_state.json",
                force=False,
            )
        finally:
            conn.close()
    except Exception:
        # Strict fail-open in hook mode: never exit 2 or emit noisy stdout/stderr.
        pass
    return 0


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Nowledge Mem thread sync for egoist/oi")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--hook", action="store_true", help="Run as oi stop shell hook (default; fail-open)")
    mode.add_argument("--session", help="Explicitly sync one oi session ID")
    mode.add_argument("--backfill", action="store_true", help="Preview or backfill recent root oi sessions")

    parser.add_argument("--apply", action="store_true", help="Actually upload during --backfill (default is preview)")
    parser.add_argument("--limit", type=int, default=20, help="Max sessions for --backfill (default 20)")
    parser.add_argument("--force", action="store_true", help="Force full replay ignoring local cursor")
    parser.add_argument("--db", help="Override path to oi.db")
    parser.add_argument("--oi-config-dir", help="Override oi config directory")
    parser.add_argument("--state-dir", help="Override plugin state directory")
    parser.add_argument("--api-url", help="Override Nowledge Mem API URL")
    parser.add_argument("--space", help="Override Nowledge Mem Space name or ID")
    parser.add_argument("--timeout-ms", type=int, help="Override HTTP timeout in milliseconds")
    args = parser.parse_args(argv)

    if not args.session and not args.backfill:
        return run_hook_mode(args)

    db_path = resolve_oi_db_path(args.db)
    state_dir = resolve_plugin_state_dir(args.state_dir)
    oi_home = resolve_oi_config_home(args.oi_config_dir)
    conn = _open_oi_db_readonly(db_path)
    try:
        state_file = state_dir / "sync_state.json"

        if args.session:
            session = load_oi_session(conn, args.session)
            config = resolve_mem_config(
                oi_config_home=oi_home,
                plugin_state_dir=state_dir,
                session_cwd=session.cwd if session else None,
                space_override=args.space,
                api_url_override=args.api_url,
                timeout_ms_override=args.timeout_ms,
            )
            client = MemHttpClient(config)
            result = sync_session(
                conn=conn,
                client=client,
                session_id=args.session,
                state_file=state_file,
                force=args.force,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("success") or result.get("skipped") else 1

        sessions = list_recent_root_sessions(conn, max(1, args.limit))
        results: list[dict[str, Any]] = []
        client_cache: dict[ResolvedMemConfig, MemHttpClient] = {}
        for s in sessions:
            events = walk_active_branch(conn, s)
            msgs = convert_events_to_thread_messages(events)
            if not args.apply:
                results.append(
                    {
                        "session_id": s.id,
                        "thread_id": stable_thread_id(s.id),
                        "title": derive_thread_title(s, msgs),
                        "cwd": s.cwd,
                        "message_count": len(msgs),
                        "eligible": has_user_and_assistant(msgs),
                    }
                )
            else:
                cfg = resolve_mem_config(
                    oi_config_home=oi_home,
                    plugin_state_dir=state_dir,
                    session_cwd=s.cwd,
                    space_override=args.space,
                    api_url_override=args.api_url,
                    timeout_ms_override=args.timeout_ms,
                )
                client = client_cache.get(cfg)
                if client is None:
                    client = MemHttpClient(cfg)
                    client_cache[cfg] = client
                res = sync_session(
                    conn=conn,
                    client=client,
                    session_id=s.id,
                    state_file=state_file,
                    force=args.force,
                )
                results.append({"session_id": s.id, **res})
        print(json.dumps({"mode": "apply" if args.apply else "preview", "sessions": results}, ensure_ascii=False, indent=2))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(run_cli())
