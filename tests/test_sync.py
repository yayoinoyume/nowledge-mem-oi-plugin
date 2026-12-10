"""Unit & integration tests for hooks/nmem_oi_sync.py."""

from __future__ import annotations

import http.server
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "hooks"))

import nmem_oi_sync as sync  # noqa: E402


def create_oi_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE sessions (
          id TEXT PRIMARY KEY,
          created_ns INTEGER NOT NULL,
          head TEXT,
          cwd TEXT NOT NULL,
          title TEXT NOT NULL DEFAULT '',
          parent_session TEXT,
          spawn_event TEXT,
          agent TEXT
        );
        CREATE TABLE events (
          id TEXT PRIMARY KEY,
          parent_id TEXT REFERENCES events(id),
          session_id TEXT NOT NULL,
          ts_ns INTEGER NOT NULL,
          kind TEXT NOT NULL,
          plugin_id TEXT,
          tokens_in INTEGER DEFAULT 0,
          tokens_out INTEGER DEFAULT 0,
          tainted INTEGER DEFAULT 0,
          payload BLOB NOT NULL
        );
        """
    )
    conn.commit()
    return conn


def insert_event(
    conn: sqlite3.Connection,
    *,
    ev_id: str,
    parent_id: str | None,
    session_id: str,
    ts_ns: int,
    kind: str,
    payload: dict[str, Any],
) -> None:
    conn.execute(
        "INSERT INTO events(id, parent_id, session_id, ts_ns, kind, payload) VALUES (?, ?, ?, ?, ?, ?)",
        (ev_id, parent_id, session_id, ts_ns, kind, json.dumps(payload).encode("utf-8")),
    )


class MockMemState:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.threads: dict[str, list[dict[str, Any]]] = {}
        self.spaces: list[dict[str, Any]] = [
            {"id": "sp_work_01", "key": "work", "name": "Work Space", "aliases": ["Work"]},
            {"id": "sp_personal_02", "key": "personal", "name": "Personal"},
        ]
        self.next_response_override: tuple[int, dict[str, Any], dict[str, str]] | None = None
        self.fail_checkpoint_once = False
        self.omit_ack_once = False
        self.omit_checkpoint_mode_once = False
        self.return_not_found_once = False


def start_mock_mem_server(state: MockMemState) -> tuple[http.server.ThreadingHTTPServer, str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def _send(self, code: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            state.requests.append(
                {"method": "GET", "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}}
            )
            if state.next_response_override is not None:
                code, body, hdrs = state.next_response_override
                state.next_response_override = None
                self._send(code, body, hdrs)
                return
            if self.path == "/spaces":
                self._send(200, {"spaces": state.spaces})
                return
            if self.path == "/health":
                self._send(200, {"status": "ok"})
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            body = json.loads(raw)
            state.requests.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
            )

            if state.next_response_override is not None:
                code, resp_body, hdrs = state.next_response_override
                state.next_response_override = None
                self._send(code, resp_body, hdrs)
                return

            if self.path == "/threads":
                tid = body["thread_id"]
                if tid in state.threads:
                    self._send(409, {"detail": "thread already exists"})
                    return
                msgs = list(body.get("messages", []))
                state.threads[tid] = msgs
                if state.omit_ack_once:
                    state.omit_ack_once = False
                    self._send(200, {"ok": True})
                    return
                self._send(200, {"thread": {"thread_id": tid, "message_count": len(msgs)}})
                return

            if self.path.startswith("/threads/") and self.path.endswith("/append"):
                tid = self.path[len("/threads/") : -len("/append")]
                if state.return_not_found_once:
                    state.return_not_found_once = False
                    state.threads.pop(tid, None)
                    self._send(400, {"detail": "Thread not found"})
                    return
                if tid not in state.threads:
                    self._send(404, {"error_code": "thread_not_found"})
                    return
                expected = body.get("expected_message_count")
                if expected is not None and state.fail_checkpoint_once:
                    state.fail_checkpoint_once = False
                    self._send(409, {"error_code": "checkpoint_conflict"})
                    return
                existing = state.threads[tid]
                existing_ids = {m.get("metadata", {}).get("external_id") for m in existing}
                added = 0
                for m in body.get("messages", []):
                    ext = m.get("metadata", {}).get("external_id")
                    if ext not in existing_ids:
                        existing.append(m)
                        existing_ids.add(ext)
                        added += 1
                resp: dict[str, Any] = {
                    "success": True,
                    "messages_added": added,
                    "total_messages": len(existing),
                }
                if expected is not None and not state.omit_checkpoint_mode_once:
                    resp["append_mode"] = "checkpointed"
                if state.omit_checkpoint_mode_once:
                    state.omit_checkpoint_mode_once = False
                self._send(200, resp)
                return

            self._send(404, {"error": "unknown endpoint"})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


class TestOiSync(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "oi.db"
        self.state_file = self.root / "sync_state.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_branch_walk_fallback_stripping_and_self_tool_suppression(self) -> None:
        conn = create_oi_db(self.db_path)
        conn.execute(
            "INSERT INTO sessions(id, created_ns, head, cwd, title) VALUES (?, ?, ?, ?, ?)",
            ("s_01", 1_700_000_000_000_000_000, "e_5", "/repo", "Fix bug"),
        )
        insert_event(conn, ev_id="e_1", parent_id=None, session_id="s_01", ts_ns=1_700_000_001_000_000_000, kind="context", payload={"text": "injected WM"})
        insert_event(conn, ev_id="e_2", parent_id="e_1", session_id="s_01", ts_ns=1_700_000_002_000_000_000, kind="user", payload={"text": "Check status"})
        insert_event(conn, ev_id="e_dead", parent_id="e_2", session_id="s_01", ts_ns=1_700_000_002_500_000_000, kind="assistant", payload={"content": [{"type": "text", "text": "abandoned"}]})
        insert_event(
            conn,
            ev_id="e_3",
            parent_id="e_2",
            session_id="s_01",
            ts_ns=1_700_000_003_000_000_000,
            kind="assistant",
            payload={
                "model": "claude-sonnet",
                "stop_reason": "tool_use",
                "content": [
                    {"type": "text", "text": "discarded pre-fallback attempt"},
                    {"type": "fallback", "reason": "rate_limit"},
                    {"type": "text", "text": "Running tools"},
                    {"type": "tool_use", "id": "tu_1", "name": "bash", "input": {"command": "git status"}},
                    {"type": "tool_use", "id": "tu_2", "name": "nowledge_mem_search", "input": {"query": "secret"}},
                ],
            },
        )
        insert_event(conn, ev_id="e_4", parent_id="e_3", session_id="s_01", ts_ns=1_700_000_004_000_000_000, kind="tool_result", payload={"tool_use_id": "tu_1", "name": "bash", "content": "clean tree", "is_error": False})
        # Deliberately omit `name` on tool_result for tu_2 to verify matched tool_use name suppresses output
        insert_event(conn, ev_id="e_4b", parent_id="e_4", session_id="s_01", ts_ns=1_700_000_004_500_000_000, kind="tool_result", payload={"tool_use_id": "tu_2", "content": "private memory", "is_error": False})
        insert_event(conn, ev_id="e_refusal", parent_id="e_4b", session_id="s_01", ts_ns=1_700_000_004_800_000_000, kind="assistant", payload={"stop_reason": "refusal", "content": [{"type": "text", "text": "refused"}]})
        insert_event(conn, ev_id="e_5", parent_id="e_refusal", session_id="s_01", ts_ns=1_700_000_005_000_000_000, kind="steer", payload={"text": "Also run tests"})
        conn.commit()
        conn.close()

        ro = sync._open_oi_db_readonly(self.db_path)
        try:
            sess = sync.load_oi_session(ro, "s_01")
            assert sess is not None
            branch = sync.walk_active_branch(ro, sess)
            msgs = sync.convert_events_to_thread_messages(branch)
        finally:
            ro.close()

        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual(msgs[1]["content"], "Running tools")
        self.assertNotIn("discarded pre-fallback", msgs[1]["content"])
        activities = msgs[1]["metadata"]["tool_activities"]
        self.assertEqual(len(activities), 2)
        self.assertEqual(activities[0]["output"], "clean tree")
        self.assertNotIn("input", activities[1])
        self.assertNotIn("output", activities[1])

    def test_cross_session_fork_and_cycle_guard(self) -> None:
        conn = create_oi_db(self.db_path)
        conn.execute("INSERT INTO sessions(id, created_ns, head, cwd, title) VALUES (?, ?, ?, ?, ?)", ("s_parent", 1, "e_1", "/repo", "Parent"))
        conn.execute("INSERT INTO sessions(id, created_ns, head, cwd, title) VALUES (?, ?, ?, ?, ?)", ("s_fork", 2, "e_2", "/repo", "Fork"))
        insert_event(conn, ev_id="e_1", parent_id=None, session_id="s_parent", ts_ns=1_700_000_001_000_000_000, kind="user", payload={"text": "From parent"})
        insert_event(conn, ev_id="e_2", parent_id="e_1", session_id="s_fork", ts_ns=1_700_000_002_000_000_000, kind="assistant", payload={"content": [{"type": "text", "text": "Fork reply"}]})
        # Cyclic session should terminate cleanly
        conn.execute("INSERT INTO sessions(id, created_ns, head, cwd, title) VALUES (?, ?, ?, ?, ?)", ("s_cycle", 3, "c_2", "/repo", "Cycle"))
        insert_event(conn, ev_id="c_1", parent_id=None, session_id="s_cycle", ts_ns=1_700_000_001_000_000_000, kind="user", payload={"text": "Loop"})
        insert_event(conn, ev_id="c_2", parent_id="c_1", session_id="s_cycle", ts_ns=1_700_000_002_000_000_000, kind="assistant", payload={"content": [{"type": "text", "text": "Loop2"}]})
        conn.execute("UPDATE events SET parent_id = 'c_2' WHERE id = 'c_1'")
        conn.commit()

        fork_sess = sync.load_oi_session(conn, "s_fork")
        assert fork_sess is not None
        fork_branch = sync.walk_active_branch(conn, fork_sess)
        self.assertEqual([e["id"] for e in fork_branch], ["e_1", "e_2"])

        cyc_sess = sync.load_oi_session(conn, "s_cycle")
        assert cyc_sess is not None
        cyc_branch = sync.walk_active_branch(conn, cyc_sess)
        self.assertEqual(len(cyc_branch), 2)
        conn.close()

    def test_create_checkpointed_append_reconcile_recreate_and_ack_guards(self) -> None:
        state = MockMemState()
        server, base_url = start_mock_mem_server(state)
        try:
            conn = create_oi_db(self.db_path)
            conn.execute("INSERT INTO sessions(id, created_ns, head, cwd, title) VALUES (?, ?, ?, ?, ?)", ("s_ABC", 1_700_000_000_000_000_000, "e_2", "/proj", "Auth"))
            insert_event(conn, ev_id="e_1", parent_id=None, session_id="s_ABC", ts_ns=1_700_000_001_000_000_000, kind="user", payload={"text": "Hi"})
            insert_event(conn, ev_id="e_2", parent_id="e_1", session_id="s_ABC", ts_ns=1_700_000_002_000_000_000, kind="assistant", payload={"content": [{"type": "text", "text": "Hello"}]})
            conn.commit()

            cfg = sync.ResolvedMemConfig(api_url=base_url, api_key="secret_tok", space="Work", agent_id=None, host_agent_id=None, timeout_ms=10_000)
            client = sync.MemHttpClient(cfg)

            # 0. Missing persistence ack on create must fail and NOT save cursor
            state.omit_ack_once = True
            res0 = sync.sync_session(conn=conn, client=client, session_id="s_ABC", state_file=self.state_file)
            self.assertFalse(res0["success"])
            self.assertFalse(self.state_file.exists())
            state.threads.clear()

            # 1. Create thread with exact-v1 space resolution
            res1 = sync.sync_session(conn=conn, client=client, session_id="s_ABC", state_file=self.state_file)
            self.assertTrue(res1["success"])
            self.assertEqual(res1["action"], "created")
            self.assertEqual(res1["thread_id"], "oi-s_abc")
            post_req = [r for r in state.requests if r["method"] == "POST"][-1]
            self.assertEqual(post_req["body"]["space_id"], "sp_work_01")
            self.assertEqual(post_req["headers"]["x-nmem-space-protocol"], "exact-v1")
            self.assertNotIn("secret_tok", self.state_file.read_text(encoding="utf-8"))

            # 2. Unchanged -> skipped
            res2 = sync.sync_session(conn=conn, client=client, session_id="s_ABC", state_file=self.state_file)
            self.assertTrue(res2["skipped"])
            self.assertEqual(res2["reason"], "already_synced")

            # 3. Missing append_mode == "checkpointed" must fail and preserve cursor
            state.omit_checkpoint_mode_once = True
            insert_event(conn, ev_id="e_3", parent_id="e_2", session_id="s_ABC", ts_ns=1_700_000_003_000_000_000, kind="user", payload={"text": "Next"})
            insert_event(conn, ev_id="e_4", parent_id="e_3", session_id="s_ABC", ts_ns=1_700_000_004_000_000_000, kind="assistant", payload={"content": [{"type": "text", "text": "Done"}]})
            conn.execute("UPDATE sessions SET head = 'e_4' WHERE id = 's_ABC'")
            conn.commit()
            before_state = self.state_file.read_text(encoding="utf-8")
            res3_bad = sync.sync_session(conn=conn, client=client, session_id="s_ABC", state_file=self.state_file)
            self.assertFalse(res3_bad["success"])
            self.assertEqual(self.state_file.read_text(encoding="utf-8"), before_state)

            # 3b. Valid checkpointed append succeeds
            res3 = sync.sync_session(conn=conn, client=client, session_id="s_ABC", state_file=self.state_file)
            self.assertTrue(res3["success"])
            self.assertEqual(res3["action"], "appended")
            self.assertEqual(res3["remote_count"], 4)

            # 4. Checkpoint conflict -> full reconcile
            state.fail_checkpoint_once = True
            insert_event(conn, ev_id="e_5", parent_id="e_4", session_id="s_ABC", ts_ns=1_700_000_005_000_000_000, kind="user", payload={"text": "More"})
            conn.execute("UPDATE sessions SET head = 'e_5' WHERE id = 's_ABC'")
            conn.commit()
            res4 = sync.sync_session(conn=conn, client=client, session_id="s_ABC", state_file=self.state_file)
            self.assertTrue(res4["success"])
            self.assertEqual(res4["action"], "reconciled")

            # 5. Missing thread (400 "Thread not found") -> recreate
            state.return_not_found_once = True
            insert_event(conn, ev_id="e_6", parent_id="e_5", session_id="s_ABC", ts_ns=1_700_000_006_000_000_000, kind="assistant", payload={"content": [{"type": "text", "text": "Recovered"}]})
            conn.execute("UPDATE sessions SET head = 'e_6' WHERE id = 's_ABC'")
            conn.commit()
            res5 = sync.sync_session(conn=conn, client=client, session_id="s_ABC", state_file=self.state_file)
            self.assertTrue(res5["success"])
            self.assertEqual(res5["action"], "created")
            self.assertEqual(res5["remote_count"], 6)

            # 6. Branch rewind -> delta.reset == True & full replay
            insert_event(conn, ev_id="e_rewind", parent_id="e_2", session_id="s_ABC", ts_ns=1_700_000_008_000_000_000, kind="user", payload={"text": "Rewound branch"})
            conn.execute("UPDATE sessions SET head = 'e_rewind' WHERE id = 's_ABC'")
            conn.commit()
            res_rw = sync.sync_session(conn=conn, client=client, session_id="s_ABC", state_file=self.state_file)
            self.assertTrue(res_rw["success"])
            self.assertTrue(res_rw["checkpoint_reset"])

            # 7. Redirect refused & cursor preserved
            state.next_response_override = (302, {}, {"Location": f"{base_url}/other"})
            insert_event(conn, ev_id="e_7", parent_id="e_rewind", session_id="s_ABC", ts_ns=1_700_000_009_000_000_000, kind="assistant", payload={"content": [{"type": "text", "text": "Redir"}]})
            conn.execute("UPDATE sessions SET head = 'e_7' WHERE id = 's_ABC'")
            conn.commit()
            before_redir = self.state_file.read_text(encoding="utf-8")
            res6 = sync.sync_session(conn=conn, client=client, session_id="s_ABC", state_file=self.state_file)
            self.assertFalse(res6["success"])
            self.assertEqual(self.state_file.read_text(encoding="utf-8"), before_redir)

            conn.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_space_matching_nfkc_ambiguous_missing_and_invalid_scheme(self) -> None:
        roster = {
            "spaces": [
                {"id": "sp_1", "name": "Ｗｏｒｋ"},  # full-width NFKC -> "work"
                {"id": "sp_2", "name": "Dup"},
                {"id": "sp_3", "name": "dup"},
            ]
        }
        self.assertEqual(sync.match_space_from_roster(roster, "work"), "sp_1")
        with self.assertRaises(RuntimeError):
            sync.match_space_from_roster(roster, "Dup")
        with self.assertRaises(RuntimeError):
            sync.match_space_from_roster(roster, "missing")

        # Bool-as-int guard in select_acknowledged_delta
        msgs = [{"role": "user", "content": "hi", "metadata": {"external_id": "e1"}}]
        d = sync.select_acknowledged_delta(msgs, {"count": True, "prefix_fingerprint": "x", "last_external_id": "e1"})
        self.assertTrue(d.reset)

        # Invalid URL scheme rejected without opening file://
        bad_cfg = sync.ResolvedMemConfig(api_url="file:///etc/passwd", api_key=None, space=None, agent_id=None, host_agent_id=None, timeout_ms=2000)
        res = sync.MemHttpClient(bad_cfg).raw_request("GET", "")
        self.assertFalse(res.ok)
        self.assertEqual(res.status, 0)

        # 409 with unrelated error_code must NOT be treated as thread_already_exists
        self.assertFalse(sync.is_thread_already_exists(409, {"error_code": "checkpoint_conflict"}))
        self.assertTrue(sync.is_thread_already_exists(409, {"detail": "already exists"}))

    def test_project_config_layering_and_backfill_cli(self) -> None:
        oi_home = self.root / "oi-home"
        oi_home.mkdir()
        proj_dir = self.root / "my-proj"
        (proj_dir / ".oi").mkdir(parents=True)
        (oi_home / "config.json").write_text(
            json.dumps({"plugins": {"nowledge-mem": {"options": {"space": "GlobalSpace"}}}}),
            encoding="utf-8",
        )
        (oi_home / "projects.json").write_text(
            json.dumps({str(proj_dir): {"plugins": {"nowledge-mem": {"options": {"space": "ProjectsJsonSpace"}}}}}),
            encoding="utf-8",
        )
        cfg1 = sync.resolve_mem_config(oi_config_home=oi_home, plugin_state_dir=self.root / "st", session_cwd=str(proj_dir))
        self.assertEqual(cfg1.space, "ProjectsJsonSpace")

        # .oi/config.json overrides projects.json
        (proj_dir / ".oi" / "config.json").write_text(
            json.dumps({"plugins": {"nowledge-mem": {"options": {"space": "Work"}}}}),
            encoding="utf-8",
        )
        cfg2 = sync.resolve_mem_config(oi_config_home=oi_home, plugin_state_dir=self.root / "st", session_cwd=str(proj_dir))
        self.assertEqual(cfg2.space, "Work")

        # Backfill preview + apply + --session --force CLI
        state = MockMemState()
        server, base_url = start_mock_mem_server(state)
        try:
            conn = create_oi_db(self.db_path)
            conn.execute("INSERT INTO sessions(id, created_ns, head, cwd, title) VALUES (?, ?, ?, ?, ?)", ("s_bf", 10, "e_2", str(proj_dir), "Backfill Test"))
            insert_event(conn, ev_id="e_1", parent_id=None, session_id="s_bf", ts_ns=1_700_000_001_000_000_000, kind="user", payload={"text": "Hello"})
            insert_event(conn, ev_id="e_2", parent_id="e_1", session_id="s_bf", ts_ns=1_700_000_002_000_000_000, kind="assistant", payload={"content": [{"type": "text", "text": "World"}]})
            conn.commit()
            conn.close()

            prev = subprocess.run(
                [sys.executable, str(REPO_ROOT / "hooks" / "nmem_oi_sync.py"), "--backfill", "--db", str(self.db_path), "--oi-config-dir", str(oi_home), "--state-dir", str(self.root / "st"), "--api-url", base_url],
                text=True,
                capture_output=True,
                check=True,
            )
            prev_data = json.loads(prev.stdout)
            self.assertEqual(prev_data["mode"], "preview")
            self.assertEqual(len(prev_data["sessions"]), 1)
            self.assertEqual(len(state.threads), 0)

            applied = subprocess.run(
                [sys.executable, str(REPO_ROOT / "hooks" / "nmem_oi_sync.py"), "--backfill", "--apply", "--db", str(self.db_path), "--oi-config-dir", str(oi_home), "--state-dir", str(self.root / "st"), "--api-url", base_url],
                text=True,
                capture_output=True,
                check=True,
            )
            app_data = json.loads(applied.stdout)
            self.assertEqual(app_data["mode"], "apply")
            self.assertTrue(app_data["sessions"][0]["success"])
            # Verified per-project Space "Work" resolved to sp_work_01
            self.assertEqual([r for r in state.requests if r["method"] == "POST"][-1]["body"]["space_id"], "sp_work_01")

            forced = subprocess.run(
                [sys.executable, str(REPO_ROOT / "hooks" / "nmem_oi_sync.py"), "--session", "s_bf", "--force", "--db", str(self.db_path), "--oi-config-dir", str(oi_home), "--state-dir", str(self.root / "st"), "--api-url", base_url],
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertTrue(json.loads(forced.stdout)["success"])
        finally:
            server.shutdown()
            server.server_close()

    def test_hook_mode_fail_open_subagent_skip_and_unwritable_state(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "hooks" / "nmem_oi_sync.py"), "--hook", "--db", str(self.root / "missing.db")],
            input=json.dumps({"event": "stop", "session_id": "s_missing", "agent": ""}),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")

        # Unwritable state path (a file used as parent dir) returns False cleanly without crashing
        blocker = self.root / "not_a_dir"
        blocker.write_text("x", encoding="utf-8")
        self.assertFalse(sync.update_sync_lane_atomically(blocker / "sync_state.json", "k", {"created": True}))

        # Sub-agent session skipped
        conn = create_oi_db(self.db_path)
        conn.execute(
            "INSERT INTO sessions(id, created_ns, head, cwd, title, parent_session, agent) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("s_child", 1_700_000_000_000_000_000, "e_1", "/proj", "Child", "s_parent", "explore"),
        )
        insert_event(conn, ev_id="e_1", parent_id=None, session_id="s_child", ts_ns=1_700_000_001_000_000_000, kind="user", payload={"text": "Explore"})
        conn.commit()
        cfg = sync.ResolvedMemConfig(api_url="http://127.0.0.1:1", api_key=None, space=None, agent_id=None, host_agent_id=None, timeout_ms=1000)
        res = sync.sync_session(conn=conn, client=sync.MemHttpClient(cfg), session_id="s_child", state_file=self.state_file)
        conn.close()
        self.assertTrue(res["skipped"])
        self.assertEqual(res["reason"], "subagent_session")


if __name__ == "__main__":
    unittest.main()
