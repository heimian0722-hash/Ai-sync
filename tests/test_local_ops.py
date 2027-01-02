import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import local_ops  # noqa: E402
import sync_core as core  # noqa: E402


class LocalOpsTests(unittest.TestCase):
    def test_sync_skills_link_and_copy_with_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            src = home / ".agents" / "skills" / "demo-skill"
            src.mkdir(parents=True)
            (src / "SKILL.md").write_text("# Demo Skill\n", encoding="utf-8")

            # Pre-existing real dir in gemini target must be backed up before replacing
            old_dst = home / ".gemini" / "config" / "skills" / "demo-skill"
            old_dst.mkdir(parents=True)
            (old_dst / "SKILL.md").write_text("# Old Version\n", encoding="utf-8")

            with mock.patch.object(core, "BACKUP_ROOT", home / "backups"):
                st = local_ops.sync_skills_across_agents(
                    "agents", ["gemini", "codex"], mode="link" if os.name != "nt" else "copy", home=home
                )
            self.assertEqual(st["source_count"], 1)
            self.assertEqual(st["backed_up"], 1)
            self.assertTrue((home / ".gemini" / "config" / "skills" / "demo-skill" / "SKILL.md").exists())
            self.assertTrue((home / ".codex" / "skills" / "demo-skill" / "SKILL.md").exists())
            self.assertEqual(
                (home / ".gemini" / "config" / "skills" / "demo-skill" / "SKILL.md").read_text(encoding="utf-8"),
                "# Demo Skill\n",
            )
            self.assertTrue(Path(str(st["backup_dir"])).exists())

    def test_cleanup_t3_orphans_removes_deleted_threads_and_child_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t3_dir = root / ".t3"
            db_path = t3_dir / core.T3_DB_REL
            db_path.parent.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(db_path)) as con:
                con.execute(
                    "CREATE TABLE orchestration_v2_projection_threads "
                    "(thread_id TEXT PRIMARY KEY, title TEXT, updated_at TEXT, deleted_at TEXT)"
                )
                con.execute(
                    "CREATE TABLE orchestration_v2_projection_messages "
                    "(message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT, created_at TEXT, payload_json TEXT, search_text TEXT)"
                )
                con.execute(
                    "CREATE TABLE projection_projects (project_id TEXT PRIMARY KEY, title TEXT, deleted_at TEXT)"
                )
                con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t-live', 'Keep', '2026-12-30', NULL)")
                con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t-del', 'Gone', '2026-12-20', '2026-12-25')")
                con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('m1', 't-live', 'user', '2026-12-30', '{}', 'hi')")
                con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('m2', 't-del', 'user', '2026-12-20', '{}', 'bye')")
                con.execute("INSERT INTO projection_projects VALUES ('p-del', 'Old', '2026-12-25')")
                con.commit()

            scan = local_ops.find_t3_orphans(t3_dir)
            self.assertEqual(scan["deleted_threads"], 1)
            self.assertEqual(scan["deleted_projects"], 1)

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch.object(core, "is_t3_running", return_value=[]):
                res = local_ops.cleanup_t3_orphans(t3_dir)
            self.assertEqual(res["removed_threads"], 1)
            self.assertEqual(res["removed_rows"], 1)
            self.assertEqual(res["removed_projects"], 1)

            with contextlib.closing(sqlite3.connect(db_path)) as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM orchestration_v2_projection_threads").fetchone()[0], 1)
                self.assertEqual(con.execute("SELECT COUNT(*) FROM orchestration_v2_projection_messages").fetchone()[0], 1)
                self.assertEqual(con.execute("SELECT COUNT(*) FROM projection_projects").fetchone()[0], 0)

    def test_cleanup_opencode_orphans_and_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            oc_data = root / "opencode"
            (oc_data / "log").mkdir(parents=True)
            (oc_data / "log" / "a.log").write_text("log", encoding="utf-8")
            db_path = oc_data / core.OPENCODE_DB_NAME
            with contextlib.closing(sqlite3.connect(db_path)) as con:
                con.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, title TEXT, time_updated INTEGER)")
                con.execute("CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, data TEXT)")
                con.execute("CREATE TABLE blob (hash TEXT PRIMARY KEY, data BLOB)")
                con.execute("CREATE TABLE blob_ref (session_id TEXT, message_id TEXT, hash TEXT, seq INTEGER)")
                con.execute("INSERT INTO session_v2 VALUES ('s1', 'Keep', 100)")
                con.execute("INSERT INTO session_message VALUES ('m1', 's1', 'user', 1, 100, '{}')")
                con.execute("INSERT INTO session_message VALUES ('m2', 's-gone', 'user', 1, 50, '{}')")
                con.execute("INSERT INTO blob VALUES ('h-keep', X'01')")
                con.execute("INSERT INTO blob VALUES ('h-dead', X'02')")
                con.execute("INSERT INTO blob_ref VALUES ('s1', 'm1', 'h-keep', 0)")
                con.commit()

            scan = local_ops.find_opencode_orphans(oc_data)
            self.assertEqual(scan["orphan_messages"], 1)
            self.assertEqual(scan["orphan_blobs"], 1)
            self.assertEqual(scan["log_files"], 1)

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch.object(core, "is_opencode_running", return_value=[]):
                res = local_ops.cleanup_opencode_orphans(oc_data)
            self.assertEqual(res["removed_messages"], 1)
            self.assertEqual(res["removed_blobs"], 1)
            self.assertEqual(res["removed_logs"], 1)

    def test_export_sessions_handoff_agy_compact_md_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "11111111-1111-1111-1111-111111111111"
            agy = root / "agy"
            (agy / "conversations").mkdir(parents=True)
            (agy / "brain" / cid / ".system_generated" / "logs").mkdir(parents=True)
            (agy / "annotations").mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(agy / "conversations" / f"{cid}.db")) as con:
                con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
                con.commit()
            (agy / "annotations" / f"{cid}.pbtxt").write_text('title:"Test Handoff"\n', encoding="utf-8")
            tx = agy / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            tx.write_text(
                "\n".join([
                    json.dumps({"source": "user", "content": "请帮我评估方案", "created_at": "2026-12-30T10:00:00Z"}),
                    json.dumps({"source": "model", "tool_calls": [{"name": "huge_tool", "args": "x" * 5000}]}),
                    json.dumps({"source": "model", "content": "结论：建议先做 Skill 同步。", "created_at": "2026-12-30T10:01:00Z"}),
                ]),
                encoding="utf-8",
            )

            out_dir = root / "handoff"
            res_md = local_ops.export_sessions_handoff("agy", [cid], agy_dir=agy, mode="compact", fmt="md", out_dir=out_dir)
            self.assertEqual(len(res_md["files"]), 1)
            md_txt = Path(res_md["files"][0]).read_text(encoding="utf-8")
            self.assertIn("请帮我评估方案", md_txt)
            self.assertIn("结论：建议先做 Skill 同步。", md_txt)
            self.assertNotIn("huge_tool", md_txt)

            res_json = local_ops.export_sessions_handoff("agy", [cid], agy_dir=agy, mode="full", fmt="json", out_dir=out_dir)
            data = json.loads(Path(res_json["files"][0]).read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], "ai-sync-handoff-v1")
            self.assertEqual(len(data["turns"]), 3)

    def test_build_opencode_import_payload_preserves_title_and_roles(self) -> None:
        turns = [
            {"role": "user", "text": "你好", "created_at": "2026-12-30T10:00:00Z"},
            {"role": "assistant", "text": "你好！请问需要什么帮助？", "created_at": "2026-12-30T10:00:05Z"},
        ]
        payload = local_ops.build_opencode_import_payload(title="测试标题保留", turns=turns, directory="/tmp/proj")
        self.assertEqual(payload["info"]["title"], "测试标题保留")
        self.assertEqual(payload["info"]["location"]["directory"], "/tmp/proj")
        self.assertEqual(len(payload["messages"]), 2)
        self.assertEqual(payload["messages"][0]["type"], "user")
        self.assertEqual(payload["messages"][0]["text"], "你好")
        self.assertEqual(payload["messages"][1]["type"], "assistant")
        self.assertEqual(payload["messages"][1]["content"][0]["text"], "你好！请问需要什么帮助？")
        # Original timestamps must be preserved (2026-12-30), NOT overwritten with current wall clock
        self.assertEqual(payload["info"]["time"]["created"], local_ops._parse_ts_ms("2026-12-30T10:00:00Z", 0))
        self.assertEqual(payload["info"]["time"]["updated"], local_ops._parse_ts_ms("2026-12-30T10:00:05Z", 0))

    def test_preview_skill_diff_classifies_missing_conflict_and_linked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            s1 = home / ".agents" / "skills" / "alpha"
            s2 = home / ".agents" / "skills" / "beta"
            s1.mkdir(parents=True)
            s2.mkdir(parents=True)
            codex_beta = home / ".codex" / "skills" / "beta"
            codex_beta.mkdir(parents=True)

            diff = local_ops.preview_skill_diff("agents", ["codex"], home=home)
            self.assertEqual(diff["codex"]["missing"], ["alpha"])
            self.assertEqual(diff["codex"]["conflict_real"], ["beta"])
            self.assertEqual(diff["codex"]["already_linked"], [])

    def test_claude_codex_deepseek_detection_sessions_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # Claude CLI session + empty stub + debug log
            c_proj = home / ".claude" / "projects" / "demo"
            c_proj.mkdir(parents=True)
            (c_proj / "live.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "summary", "summary": "Claude Summary Title"}),
                    json.dumps({"message": {"role": "user", "content": "Hello Claude"}, "timestamp": "2026-12-30T10:00:00Z"}),
                    json.dumps({"message": {"role": "assistant", "content": [{"type": "text", "text": "Hi!"}]}, "timestamp": "2026-12-30T10:00:02Z"}),
                ]),
                encoding="utf-8",
            )
            (c_proj / "empty.jsonl").write_text("", encoding="utf-8")
            (home / ".claude" / "debug").mkdir(parents=True)
            (home / ".claude" / "debug" / "d.log").write_text("dbg", encoding="utf-8")

            # Codex CLI session
            x_sess = home / ".codex" / "sessions" / "2026"
            x_sess.mkdir(parents=True)
            (x_sess / "rollout-1.jsonl").write_text(
                "\n".join([
                    json.dumps({"type": "response_item", "timestamp": "2026-12-30T11:00:00Z", "payload": {"role": "user", "content": [{"type": "input_text", "text": "Codex Question"}]}}),
                    json.dumps({"type": "response_item", "timestamp": "2026-12-30T11:00:03Z", "payload": {"role": "assistant", "content": [{"type": "output_text", "text": "Codex Answer"}]}}),
                ]),
                encoding="utf-8",
            )

            # DeepSeek separate config/cli dir
            ds_dir = home / ".config" / "deepseek" / "chats"
            ds_dir.mkdir(parents=True)
            (ds_dir / "chat1.json").write_text(
                json.dumps({"messages": [{"role": "user", "content": "DeepSeek Hi"}, {"role": "assistant", "content": "DS Reply"}]}),
                encoding="utf-8",
            )

            self.assertTrue(len(local_ops.detect_agent_variant_dirs("claude", home=home)) >= 1)
            self.assertTrue(len(local_ops.detect_agent_variant_dirs("deepseek", home=home)) >= 1)

            c_list = local_ops._list_claude_sessions(home=home)
            self.assertEqual(len(c_list), 1)
            self.assertEqual(c_list[0]["title"], "Claude Summary Title")
            self.assertEqual(len(local_ops._extract_claude_turns(str(c_list[0]["id"]), "compact")), 2)

            x_list = local_ops._list_codex_sessions(home=home)
            self.assertEqual(len(x_list), 1)
            self.assertEqual(len(local_ops._extract_codex_turns(str(x_list[0]["id"]), "compact")), 2)

            ds_list = local_ops._list_deepseek_sessions(home=home)
            self.assertEqual(len(ds_list), 1)
            self.assertEqual(len(local_ops._extract_deepseek_turns(str(ds_list[0]["id"]), "compact")), 2)

            orph = local_ops.find_extra_agent_orphans("claude", home=home)
            self.assertEqual(orph["empty_sessions"], 1)
            self.assertEqual(orph["log_files"], 1)
            cleaned = local_ops.cleanup_extra_agent_orphans("claude", home=home)
            self.assertEqual(cleaned["removed_empty"], 1)
            self.assertEqual(cleaned["removed_logs"], 1)

    def test_import_sessions_to_claude_codex_deepseek(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            cid = "11111111-1111-1111-1111-111111111111"
            agy = root / "agy"
            (agy / "conversations").mkdir(parents=True)
            (agy / "brain" / cid / ".system_generated" / "logs").mkdir(parents=True)
            (agy / "annotations").mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(agy / "conversations" / f"{cid}.db")) as con:
                con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
                con.commit()
            (agy / "annotations" / f"{cid}.pbtxt").write_text('title:"Cross Target Title"\n', encoding="utf-8")
            (agy / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl").write_text(
                "\n".join([
                    json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "问题一"}),
                    json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "回答一"}),
                ]),
                encoding="utf-8",
            )

            for tgt in ("claude", "codex", "deepseek"):
                res = local_ops.import_sessions_to_target(
                    "agy", tgt, [cid], agy_dir=agy, mode="compact", directory="/tmp/demo", home=home
                )
                self.assertEqual(res["imported"], 1)
                self.assertEqual(res["mode"], "native-file")
                out_f = Path(res["files"][0])
                self.assertTrue(out_f.exists())
                self.assertIn("Cross Target Title", out_f.read_text(encoding="utf-8"))

    def test_cleanup_t3_auto_restart_stops_and_starts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t3_dir = root / ".t3"
            db_path = t3_dir / core.T3_DB_REL
            db_path.parent.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(db_path)) as con:
                con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, deleted_at TEXT)")
                con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t-del', '2026-12-25')")
                con.commit()
            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch.object(core, "is_t3_running", return_value=["t3"]), \
                 mock.patch.object(core, "stop_t3") as m_stop, \
                 mock.patch.object(core, "start_t3") as m_start:
                res = local_ops.cleanup_t3_orphans(t3_dir, auto_restart=True)
            self.assertEqual(res["removed_threads"], 1)
            m_stop.assert_called_once()
            m_start.assert_called_once()

    def test_import_same_title_replaces_only_when_newer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            cid = "22222222-2222-2222-2222-222222222222"
            agy = root / "agy"
            (agy / "conversations").mkdir(parents=True)
            (agy / "brain" / cid / ".system_generated" / "logs").mkdir(parents=True)
            (agy / "annotations").mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(agy / "conversations" / f"{cid}.db")) as con:
                con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
                con.commit()
            (agy / "annotations" / f"{cid}.pbtxt").write_text('title:"Same Title"\n', encoding="utf-8")
            with contextlib.closing(sqlite3.connect(agy / core.SUMMARIES_DB)) as con:
                con.execute(
                    "CREATE TABLE conversation_summaries "
                    "(conversation_id TEXT PRIMARY KEY, title TEXT, last_modified_time TEXT)"
                )
                con.execute("INSERT INTO conversation_summaries VALUES (?, 'Same Title', '2026-12-20T10:00:00Z')", (cid,))
                con.commit()
            (agy / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl").write_text(
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "源消息"}),
                encoding="utf-8",
            )

            # Create an existing NEWER Claude session with the same title
            old_dir = home / ".claude" / "projects" / "demo"
            old_dir.mkdir(parents=True)
            old_file = old_dir / "existing.jsonl"
            old_file.write_text(
                json.dumps({"type": "summary", "summary": "Same Title"}) + "\n"
                + json.dumps({"message": {"role": "user", "content": "目标最新消息"}}),
                encoding="utf-8",
            )
            import os as _os
            # Set mtime of existing target to 2026-12-30 (newer than 2026-12-20)
            newer_ts = 1798624800
            _os.utime(old_file, (newer_ts, newer_ts))

            res_skip = local_ops.import_sessions_to_target(
                "agy", "claude", [cid], agy_dir=agy, home=home, mode="compact"
            )
            self.assertEqual(res_skip["imported"], 0)
            self.assertEqual(res_skip["skipped"], ["Same Title"])
            self.assertTrue(old_file.exists())

            # Now set existing target to OLDER (2026-12-01) -> must replace
            older_ts = 1796119200
            _os.utime(old_file, (older_ts, older_ts))
            res_rep = local_ops.import_sessions_to_target(
                "agy", "claude", [cid], agy_dir=agy, home=home, mode="compact"
            )
            self.assertEqual(res_rep["imported"], 1)
            self.assertEqual(res_rep["replaced"], 1)
            self.assertFalse(old_file.exists())

    def test_aggregate_and_sync_all_agents_keeps_newest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            c_dir = home / ".claude" / "projects" / "demo"
            c_dir.mkdir(parents=True)
            cf = c_dir / "c1.jsonl"
            cf.write_text(
                json.dumps({"type": "summary", "summary": "Shared Topic"}) + "\n"
                + json.dumps({"message": {"role": "user", "content": "from claude"}}),
                encoding="utf-8",
            )
            import os as _os
            _os.utime(cf, (1798624800, 1798624800))  # 2026-12-30 (newer)

            ds_dir = home / ".deepseek" / "chats"
            ds_dir.mkdir(parents=True)
            df = ds_dir / "d1.json"
            df.write_text(json.dumps({"messages": [{"role": "user", "content": "old ds"}]}), encoding="utf-8")

            with mock.patch.object(local_ops, "HANDOFF_DIR", root / "handoff"):
                res = local_ops.aggregate_and_sync_all_agents(
                    agy_dir=root / "no_agy",
                    t3_dir=root / "no_t3",
                    oc_data_dir=root / "no_oc",
                    targets=["codex", "deepseek"],
                    home=home,
                )
            self.assertEqual(res["total_scanned"], 2)
            self.assertEqual(res["unique_titles"], 2)
            self.assertEqual(res["per_target"]["codex"]["imported"], 2)
            self.assertEqual(res["per_target"]["deepseek"]["imported"], 1)

    def test_import_sessions_to_t3_native_inserts_and_replaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t3_dir = root / ".t3"
            db_path = t3_dir / core.T3_DB_REL
            db_path.parent.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(db_path)) as con:
                con.execute(
                    "CREATE TABLE projection_projects "
                    "(project_id TEXT PRIMARY KEY, updated_at TEXT, deleted_at TEXT, default_model_selection_json TEXT)"
                )
                con.execute(
                    "CREATE TABLE orchestration_v2_projection_threads "
                    "(thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, default_provider TEXT, runtime_mode TEXT, "
                    "interaction_mode TEXT, active_provider_thread_id TEXT, created_at TEXT, updated_at TEXT, archived_at TEXT, "
                    "deleted_at TEXT, payload_json TEXT, provider_instance_id TEXT, fork_run_ids_json TEXT)"
                )
                con.execute(
                    "CREATE TABLE orchestration_v2_projection_runs "
                    "(run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, provider TEXT, provider_thread_id TEXT, "
                    "status TEXT, requested_at TEXT, completed_at TEXT, payload_json TEXT, provider_instance_id TEXT, model_anchor INTEGER)"
                )
                con.execute(
                    "CREATE TABLE orchestration_v2_projection_nodes "
                    "(node_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, parent_node_id TEXT, root_node_id TEXT, "
                    "kind TEXT, status TEXT, started_at TEXT, completed_at TEXT, payload_json TEXT)"
                )
                con.execute(
                    "CREATE TABLE orchestration_v2_projection_messages "
                    "(message_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, node_id TEXT, role TEXT, streaming INTEGER, "
                    "created_at TEXT, updated_at TEXT, payload_json TEXT, search_text TEXT, cjk_bigrams TEXT)"
                )
                con.execute(
                    "CREATE TABLE orchestration_v2_projection_turn_items "
                    "(turn_item_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, node_id TEXT, ordinal INTEGER, "
                    "type TEXT, status TEXT, updated_at TEXT, payload_json TEXT, inline_work_output INTEGER)"
                )
                con.execute(
                    "CREATE TABLE orchestration_v2_turn_item_positions (thread_id TEXT, turn_item_id TEXT, ordinal INTEGER)"
                )
                con.execute("INSERT INTO projection_projects VALUES ('proj-1', '2026-12-30', NULL, NULL)")
                con.execute(
                    "INSERT INTO orchestration_v2_projection_threads VALUES "
                    "('tid-old', 'proj-1', 'Existing Topic', 'codex', 'full-access', 'default', NULL, '2026-12-10', '2026-12-10T00:00:00Z', NULL, NULL, '{}', 'codex', NULL)"
                )
                con.commit()

            agy = root / "agy"
            c_new = "33333333-3333-3333-3333-333333333333"
            c_upd = "44444444-4444-4444-4444-444444444444"
            (agy / "conversations").mkdir(parents=True)
            (agy / "annotations").mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(agy / core.SUMMARIES_DB)) as con:
                con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, last_modified_time TEXT)")
                con.execute("INSERT INTO conversation_summaries VALUES (?, 'Brand New Topic', '2026-12-30T10:00:00Z')", (c_new,))
                con.execute("INSERT INTO conversation_summaries VALUES (?, 'Existing Topic', '2026-12-30T10:00:00Z')", (c_upd,))
                con.commit()
            for cid in (c_new, c_upd):
                with contextlib.closing(sqlite3.connect(agy / "conversations" / f"{cid}.db")) as con:
                    con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
                    con.commit()
                (agy / "brain" / cid / ".system_generated" / "logs").mkdir(parents=True)
                (agy / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl").write_text(
                    "\n".join([
                        json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "问题内容"}),
                        json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "回答内容"}),
                    ]),
                    encoding="utf-8",
                )

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch.object(core, "is_t3_running", return_value=[]):
                res = local_ops.import_sessions_to_t3_native("agy", [c_new, c_upd], agy_dir=agy, t3_dir=t3_dir)

            self.assertEqual(res["imported"], 2)
            self.assertEqual(res["replaced"], 1)
            with contextlib.closing(sqlite3.connect(db_path)) as con:
                titles = {r[0] for r in con.execute("SELECT title FROM orchestration_v2_projection_threads").fetchall()}
                msg_cnt = con.execute("SELECT COUNT(*) FROM orchestration_v2_projection_messages").fetchone()[0]
                ti_cnt = con.execute("SELECT COUNT(*) FROM orchestration_v2_projection_turn_items").fetchone()[0]
            self.assertEqual(titles, {"Brand New Topic", "Existing Topic"})
            self.assertEqual(msg_cnt, 4)
            self.assertEqual(ti_cnt, 4)

    def test_file_targets_preserve_original_mtime_and_deepseek_json_title_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            cid = "55555555-5555-5555-5555-555555555555"
            agy = root / "agy"
            (agy / "conversations").mkdir(parents=True)
            (agy / "annotations").mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(agy / "conversations" / f"{cid}.db")) as con:
                con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
                con.commit()
            with contextlib.closing(sqlite3.connect(agy / core.SUMMARIES_DB)) as con:
                con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, last_modified_time TEXT)")
                con.execute("INSERT INTO conversation_summaries VALUES (?, 'Exact Title', '2026-12-15T08:30:00Z')", (cid,))
                con.commit()
            (agy / "brain" / cid / ".system_generated" / "logs").mkdir(parents=True)
            (agy / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl").write_text(
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "hi", "created_at": "2026-12-15T08:30:00Z"}),
                encoding="utf-8",
            )
            expected_ep = local_ops._parse_ts_epoch("2026-12-15T08:30:00Z")

            for tgt in ("claude", "codex", "deepseek"):
                r1 = local_ops.import_sessions_to_target("agy", tgt, [cid], agy_dir=agy, home=home)
                self.assertEqual(r1["imported"], 1)
                out_f = Path(r1["files"][0])
                self.assertAlmostEqual(out_f.stat().st_mtime, expected_ep, delta=2.0)
                if tgt == "codex":
                    self.assertIn("2026/12/15", out_f.as_posix())
                # Second import with identical timestamp must be skipped (proves title & mtime dedup works)
                r2 = local_ops.import_sessions_to_target("agy", tgt, [cid], agy_dir=agy, home=home)
                self.assertEqual(r2["imported"], 0)
                self.assertEqual(r2["skipped"], ["Exact Title"])

    def test_actual_message_timestamp_overrides_file_mtime_and_t3_thread_meta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            # Claude file touched to 2027-01-02 (file mtime), but actual last message is 2026-12-01
            c_dir = home / ".claude" / "projects" / "demo"
            c_dir.mkdir(parents=True)
            cf = c_dir / "old_msg_new_mtime.jsonl"
            cf.write_text(
                json.dumps({"type": "summary", "summary": "Time Precedence"}) + "\n"
                + json.dumps({"message": {"role": "user", "content": "old"}, "timestamp": "2026-12-01T10:00:00Z"}) + "\n",
                encoding="utf-8",
            )
            future_mtime = local_ops._parse_ts_epoch("2027-01-02T12:00:00Z")
            os.utime(cf, (future_mtime, future_mtime))

            c_list = local_ops.list_agent_sessions("claude", home=home)
            self.assertEqual(c_list[0]["updated_at"], "2026-12-01T10:00:00Z")

            # T3 thread row has updated_at=2027-01-02 (from unsettle), but actual last message is 2026-12-05
            t3_dir = root / ".t3"
            db_path = t3_dir / core.T3_DB_REL
            db_path.parent.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(db_path)) as con:
                con.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, title TEXT, updated_at TEXT, deleted_at TEXT)")
                con.execute("CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT, created_at TEXT)")
                con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('t1', 'Time Precedence', '2027-01-02T12:00:00Z', NULL)")
                con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('m1', 't1', 'assistant', '2026-12-05T08:00:00Z')")
                con.commit()

            t3_list = local_ops.list_agent_sessions("t3", t3_dir=t3_dir)
            self.assertEqual(t3_list[0]["updated_at"], "2026-12-05T08:00:00Z")

    def test_sync_policy_overwrite_and_skip_modes(self) -> None:
        self.assertEqual(local_ops._decide_same_title_action("newer", 100.0, 200.0), "skip")
        self.assertEqual(local_ops._decide_same_title_action("newer", 300.0, 200.0), "replace")
        self.assertEqual(local_ops._decide_same_title_action("overwrite", 100.0, 200.0), "replace")
        self.assertEqual(local_ops._decide_same_title_action("skip", 300.0, 200.0), "skip")

    def test_detect_default_opencode_project_dir_and_installed_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "my_proj"
            proj.mkdir()
            oc_data = root / "oc"
            oc_data.mkdir()
            with contextlib.closing(sqlite3.connect(oc_data / core.OPENCODE_DB_NAME)) as con:
                con.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT, time_updated INTEGER)")
                con.execute("INSERT INTO session_v2 VALUES ('s1', ?, 200)", (str(proj),))
                con.commit()
            self.assertEqual(local_ops.detect_default_opencode_project_dir(oc_data), str(proj))

            home = root / "home"
            (home / ".codex").mkdir(parents=True)
            with mock.patch.object(local_ops, "_find_opencode_bin", return_value=""), \
                 mock.patch.object(local_ops, "_find_agy_bin", return_value=""):
                inst = local_ops.detect_installed_session_targets(
                    t3_dir=root / "no_t3", oc_data_dir=oc_data, home=home
                )
            self.assertTrue(inst["opencode"])
            self.assertTrue(inst["codex"])
            self.assertFalse(inst["t3"])
            self.assertFalse(inst["claude"])
            self.assertFalse(inst["deepseek"])

    def test_codex_list_filters_t3_scratch_and_system_fragments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            sdir = home / ".codex" / "sessions" / "2026"
            sdir.mkdir(parents=True)
            # 1. T3-managed rollout inside ~/.t3/scratch -> MUST be skipped
            (sdir / "rollout-t3.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"cwd": "/home/ubuntu/.t3/scratch/proj1"}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text": "内部碎片"}]}}) + "\n",
                encoding="utf-8",
            )
            # 2. System preamble title -> MUST be skipped
            (sdir / "rollout-sys.jsonl").write_text(
                json.dumps({"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text": "<environment_context>"}]}}) + "\n",
                encoding="utf-8",
            )
            # 3. Real standalone Codex session -> MUST be kept
            (sdir / "rollout-real.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"cwd": "/home/ubuntu/myproj", "title": "Real Codex Chat"}}) + "\n"
                + json.dumps({"type": "response_item", "payload": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]}}) + "\n",
                encoding="utf-8",
            )
            found = local_ops._list_codex_sessions(home=home)
            self.assertEqual([f["title"] for f in found], ["Real Codex Chat"])

    def test_import_sessions_to_agy_prefers_ls_api_and_fixes_cli_flag_order(self) -> None:
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agy_dir = root / "antigravity"
            agy_dir.mkdir()
            oc_data = root / "oc"
            oc_data.mkdir()
            with contextlib.closing(sqlite3.connect(oc_data / core.OPENCODE_DB_NAME)) as con:
                con.execute(
                    "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, title TEXT, directory TEXT, time_created INTEGER, time_updated INTEGER)"
                )
                con.execute(
                    "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, seq INTEGER, type TEXT, time_created INTEGER, data TEXT)"
                )
                con.execute(
                    "INSERT INTO session_v2 VALUES ('ses_1', 'OC Session One', '/tmp', 1700000000000, 1700000005000)"
                )
                con.execute(
                    "INSERT INTO session_message VALUES ('m1', 'ses_1', 1, 'user', 1700000001000, ?)",
                    (json.dumps({"role": "user", "content": [{"type": "text", "text": "hello"}]}),),
                )
                con.execute(
                    "INSERT INTO session_message VALUES ('m2', 'ses_1', 2, 'assistant', 1700000005000, ?)",
                    (json.dumps({"role": "assistant", "content": [{"type": "text", "text": "world"}]}),),
                )
                con.commit()

            calls: list[tuple[str, dict]] = []

            def fake_ls(addr, csrf, method, payload, timeout=15.0):
                calls.append((method, payload))
                if method == "ListConversations":
                    return {"conversations": []}
                return {"conversation": {"id": "new-conv-1"}}

            # Case 1: Live Language Server available -> uses ConversationService/CreateConversation with exact title
            with mock.patch.object(local_ops, "HANDOFF_DIR", root / "handoffs"), \
                 mock.patch.object(local_ops, "_discover_agy_ls", return_value=("127.0.0.1:34905", "tok")), \
                 mock.patch.object(local_ops, "_agy_ls_call", side_effect=fake_ls):
                res = local_ops.import_sessions_to_agy_cli("opencode", ["ses_1"], agy_dir=agy_dir, oc_data_dir=oc_data)
            self.assertEqual(res["imported"], 1)
            self.assertEqual(res["mode"], "native-ls-api")
            create_calls = [c for c in calls if c[0] == "CreateConversation"]
            self.assertEqual(len(create_calls), 1)
            self.assertEqual(create_calls[0][1]["title"], "OC Session One")

            # Case 2: No live LS -> fallback CLI has `--print-timeout 60s` BEFORE `-p <prompt>` and no `--model`
            seen_cmds: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                seen_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

            with mock.patch.object(local_ops, "HANDOFF_DIR", root / "handoffs"), \
                 mock.patch.object(local_ops, "_discover_agy_ls", return_value=None), \
                 mock.patch.object(local_ops, "_find_agy_bin", return_value="/usr/bin/agy"), \
                 mock.patch("subprocess.run", side_effect=fake_run):
                res2 = local_ops.import_sessions_to_agy_cli("opencode", ["ses_1"], agy_dir=agy_dir, oc_data_dir=oc_data)
            self.assertEqual(res2["imported"], 1)
            self.assertEqual(res2["mode"], "native-cli")
            self.assertEqual(seen_cmds[0][1:3], ["--print-timeout", "60s"])
            self.assertNotIn("--model", seen_cmds[0])
            self.assertEqual(seen_cmds[0][-2], "-p")


if __name__ == "__main__":
    unittest.main()
