import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sync_core as core  # noqa: E402


def _make_agy_dir(base: Path, cid: str = "11111111-1111-1111-1111-111111111111", title: str = "Demo Session") -> Path:
    (base / "conversations").mkdir(parents=True, exist_ok=True)
    (base / "annotations").mkdir(parents=True, exist_ok=True)
    (base / "brain" / cid).mkdir(parents=True, exist_ok=True)
    (base / "chapter_titles").mkdir(parents=True, exist_ok=True)
    (base / "media_cas").mkdir(parents=True, exist_ok=True)

    with contextlib.closing(sqlite3.connect(base / "conversations" / f"{cid}.db")) as con:
        con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, msg TEXT)")
        con.execute("INSERT INTO items (msg) VALUES ('hello world')")
        con.commit()

    (base / "annotations" / f"{cid}.pbtxt").write_text(f'title:"{title}"\n', encoding="utf-8")
    (base / "brain" / cid / "note.md").write_text("# brain note\n", encoding="utf-8")

    with contextlib.closing(sqlite3.connect(base / "conversation_summaries.db")) as con:
        con.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, title TEXT, last_modified_time TEXT, killed INTEGER, app_data_dir TEXT)"
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, 0, ?)",
            (cid, title, "2026-12-30T10:00:00Z", base.name),
        )
        con.commit()
    return base


def _make_t3_dir(base: Path, src_home: str = r"C:\Users\Demo") -> Path:
    userdata = base / "userdata"
    userdata.mkdir(parents=True, exist_ok=True)
    (base / "runtime" / "versions").mkdir(parents=True, exist_ok=True)
    (base / "runtime" / "versions" / "huge.bin").write_bytes(b"X" * 4096)
    (base / "tools" / "cloudflared").mkdir(parents=True, exist_ok=True)
    (base / "tools" / "cloudflared" / "cf.bin").write_bytes(b"Y" * 4096)
    (userdata / "logs").mkdir(parents=True, exist_ok=True)
    (userdata / "logs" / "app.log").write_text("log line\n", encoding="utf-8")

    (base / "service.env").write_text("T3CODE_LAN=true\n", encoding="utf-8")
    (userdata / "attachments").mkdir(exist_ok=True)
    (userdata / "attachments" / "shot.png").write_bytes(b"PNGDATA")
    (userdata / "secrets").mkdir(exist_ok=True)
    (userdata / "secrets" / "cloud-cli-oauth-token.bin").write_bytes(b"tok")
    (userdata / "secrets" / "cloud-health-jti-temp123.bin").write_bytes(b"tmp")
    (userdata / "secrets" / "cloud-health-nonce-temp456.bin").write_bytes(b"tmp")

    # Provider embedded DB in WAL mode + symlink that must be skipped
    prov = userdata / "providers" / "antigravity" / "hash1"
    acp = prov / "antigravity-acp"
    acp.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(acp / "conversation_summaries.db")) as con:
        con.execute("CREATE TABLE t (k TEXT)")
        con.execute("INSERT INTO t VALUES ('ok')")
        con.commit()

    settings = {
        "environmentName": "WinPC",
        "mcpServers": {
            "ego": {
                "enabled": True,
                "transport": {
                    "type": "stdio",
                    "command": f"{src_home}\\.local\\bin\\ego-browser-mcp.exe",
                    "args": ["--root", f"{src_home}\\.t3\\scratch"],
                    "env": [],
                },
            }
        },
    }
    (userdata / "settings.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")

    db_path = userdata / "statev2.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute(
            "CREATE TABLE projection_projects (project_id TEXT PRIMARY KEY, title TEXT, workspace_root TEXT, deleted_at TEXT)"
        )
        con.execute(
            "CREATE TABLE orchestration_v2_projection_threads "
            "(thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, updated_at TEXT, deleted_at TEXT)"
        )
        con.execute(
            "CREATE TABLE orchestration_v2_projection_messages (message_id TEXT PRIMARY KEY, text TEXT)"
        )
        con.execute(
            "INSERT INTO projection_projects VALUES ('p1', 'No project', ?, NULL)",
            (f"{src_home}\\.t3\\scratch",),
        )
        con.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES ('t1', 'p1', 'WAL Active Thread', '2026-12-30T11:00:00Z', NULL)"
        )
        con.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('m1', 'hello from t3')")
        con.commit()
    finally:
        con.close()
    return base


class AiSyncTests(unittest.TestCase):
    def test_detect_and_inspect_t3_excludes_runtime_bloat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            t3_dir = _make_t3_dir(root / ".t3")
            with mock.patch.dict(os.environ, {"T3CODE_HOME": str(t3_dir)}):
                found = core.detect_t3_dirs()
                self.assertEqual(found[0], t3_dir)
                self.assertEqual(core.default_t3_dir(), t3_dir)

            info = core.inspect_t3_dir(t3_dir)
            self.assertTrue(info["exists"])
            self.assertEqual(info["projects"], 1)
            self.assertEqual(info["threads"], 1)
            self.assertEqual(info["messages"], 1)
            self.assertEqual(info["attachments"], 1)
            self.assertEqual(info["titles"], ["WAL Active Thread"])
            self.assertTrue(info["has_service_env"])

    def test_pack_and_restore_agy_plus_t3_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_agy = _make_agy_dir(root / "src_agy", title="ARM Migration Check")
            src_t3 = _make_t3_dir(root / "src_t3", src_home=str(root / "src_home"))
            # Force projection_projects.workspace_root inside src_t3 so path rewrite is deterministic across OSes
            with contextlib.closing(sqlite3.connect(src_t3 / "userdata" / "statev2.sqlite")) as con:
                con.execute("UPDATE projection_projects SET workspace_root = ? WHERE project_id='p1'", (str(src_t3 / "scratch"),))
                con.commit()
            zip_path = root / "bundle.zip"

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"):
                manifest = core.build_bundle(
                    src_agy,
                    zip_path,
                    machine="SourceWin",
                    extras={"core_agy": True, "t3": True},
                    t3_dir=src_t3,
                )
                self.assertEqual(manifest["app"], "Ai Sync")
                self.assertTrue(manifest["t3_included"])
                self.assertEqual(manifest["t3_threads_count"], 1)

                with zipfile.ZipFile(zip_path, "r") as zf:
                    arcnames = set(zf.namelist())
                # Runtime/tools/logs and ephemeral nonces must be excluded
                self.assertFalse(any("_t3/runtime/" in n for n in arcnames))
                self.assertFalse(any("_t3/tools/" in n for n in arcnames))
                self.assertFalse(any("_t3/userdata/logs/" in n for n in arcnames))
                self.assertFalse(any("cloud-health-jti-" in n for n in arcnames))
                self.assertIn("_t3/userdata/secrets/cloud-cli-oauth-token.bin", arcnames)
                self.assertIn("_t3/userdata/statev2.sqlite", arcnames)
                self.assertIn("_t3/service.env", arcnames)

                dst_agy = root / "dst_agy"
                dst_t3 = root / "dst_t3"
                stats = core.apply_bundle(zip_path, dst_agy, force=True, t3_dir=dst_t3)

            self.assertTrue(stats["t3_restored"])
            self.assertEqual(stats["t3_projects"], 1)
            self.assertEqual(stats["t3_threads"], 1)
            self.assertTrue((dst_agy / "annotations" / "11111111-1111-1111-1111-111111111111.pbtxt").exists())
            self.assertTrue((dst_t3 / "userdata" / "attachments" / "shot.png").exists())
            self.assertTrue((dst_t3 / "service.env").exists())

            # Verify T3 workspace_root remapped when source_home was Windows
            with contextlib.closing(sqlite3.connect(dst_t3 / "userdata" / "statev2.sqlite")) as con:
                wroot = con.execute("SELECT workspace_root FROM projection_projects WHERE project_id='p1'").fetchone()[0]
            self.assertEqual(wroot, str((dst_t3 / "scratch")).replace("\\", "/") if os.name != "nt" else str(dst_t3 / "scratch"))

            if os.name != "nt":
                mode = (dst_t3 / "service.env").stat().st_mode & 0o777
                self.assertEqual(mode, 0o600)

    def test_lan_share_server_transfers_agy_and_t3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_agy = _make_agy_dir(root / "srv_agy", title="LAN P2P Title")
            src_t3 = _make_t3_dir(root / "srv_t3", src_home=str(Path.home()))
            dst_agy = root / "cli_agy"
            dst_t3 = root / "cli_t3"

            srv = core.SyncShareServer(src_agy, machine="ARM-Node", port=0, token="sec123", t3_dir=src_t3)
            # Bind ephemeral port manually via helper test: pick free port cleanly
            import socket
            with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
                s.bind(("127.0.0.1", 0))
                srv.port = s.getsockname()[1]

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"):
                srv.start()
                try:
                    info = core.fetch_peer_info(f"127.0.0.1:{srv.port}", token="sec123")
                    self.assertEqual(info["app"], "Ai Sync")
                    self.assertEqual(info["machine"], "ARM-Node")
                    self.assertEqual(info["conversations"], 1)
                    self.assertTrue(info["t3"]["exists"])
                    self.assertEqual(info["t3"]["threads"], 1)

                    stats = core.download_and_apply_from_peer(
                        f"127.0.0.1:{srv.port}",
                        dst_agy,
                        token="sec123",
                        force=True,
                        extras={"core_agy": True, "t3": True},
                        t3_dir=dst_t3,
                    )
                    self.assertTrue(stats["t3_restored"])
                    self.assertEqual(stats["t3_threads"], 1)
                    self.assertTrue((dst_agy / "conversations" / "11111111-1111-1111-1111-111111111111.db").exists())
                finally:
                    srv.stop()

    def test_rewrite_t3_settings_cross_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "settings.json"
            p.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "gemini-app": {
                                "enabled": True,
                                "transport": {
                                    "type": "stdio",
                                    "command": r"C:\Program Files\nodejs\node.exe",
                                    "args": [r"C:\Users\OldUser\AppData\Roaming\npm\node_modules\mcp-gemini-app\cli.js"],
                                    "env": [],
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            changed = core._rewrite_t3_settings(
                p,
                source_home=r"C:\Users\OldUser",
                target_home="/home/ubuntu",
                node_env={"node_bin": "/usr/bin/node", "npm_root": "/usr/lib/node_modules", "npm_prefix": "/usr"},
                _force_posix=True,
            )
            self.assertTrue(changed)
            data = json.loads(p.read_text(encoding="utf-8"))
            tr = data["mcpServers"]["gemini-app"]["transport"]
            self.assertEqual(tr["command"], "/usr/bin/node")
            self.assertEqual(tr["args"][0], "/usr/lib/node_modules/mcp-gemini-app/cli.js")

    def test_default_machine_name_prefers_t3_env_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t3_dir = _make_t3_dir(Path(tmp) / ".t3")
            s_path = t3_dir / "userdata" / "settings.json"
            data = json.loads(s_path.read_text(encoding="utf-8"))
            data["environmentName"] = "Oracle-arm"
            s_path.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(core.default_machine_name(t3_dir), "Oracle-arm")

    def test_start_stop_antigravity_linux_systemd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp) / "antigravity-cli-daemon.service"
            unit.write_text("[Unit]\n", encoding="utf-8")
            with mock.patch.object(core.sys, "platform", "linux"), \
                 mock.patch.object(core, "_linux_agy_daemon_unit", return_value=unit), \
                 mock.patch.object(core, "_find_posix_agy_pids", return_value=[]), \
                 mock.patch.object(core, "_is_linux_agy_daemon_active", return_value=False), \
                 mock.patch("shutil.which", return_value="/usr/bin/systemctl"), \
                 mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as mrun:
                stop_msg = core.stop_antigravity()
                start_msg = core.start_antigravity()
                self.assertIn("antigravity-cli-daemon.service", stop_msg)
                self.assertIn("antigravity-cli-daemon.service", start_msg)
                cmds = [c.args[0] for c in mrun.call_args_list]
                self.assertIn(["systemctl", "--user", "stop", "antigravity-cli-daemon.service"], cmds)
                self.assertIn(["systemctl", "--user", "start", "antigravity-cli-daemon.service"], cmds)


if __name__ == "__main__":
    unittest.main()
