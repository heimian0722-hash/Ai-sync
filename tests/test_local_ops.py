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


if __name__ == "__main__":
    unittest.main()
