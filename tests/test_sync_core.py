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


def _make_opencode_dirs(root: Path, src_home: str = "/home/olduser") -> tuple[Path, Path]:
    cfg_dir = root / ".config" / "opencode"
    data_dir = root / ".local" / "share" / "opencode"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    # Bloated runtime/log dirs that must be excluded
    (data_dir / "log").mkdir(exist_ok=True)
    (data_dir / "log" / "opencode.log").write_text("huge log\n", encoding="utf-8")
    (data_dir / "repos" / "demo").mkdir(parents=True, exist_ok=True)

    cfg = {
        "providers": {
            "sub2api": {
                "name": "ChatGPT",
                "settings": {"baseURL": "https://sub.2api.net/v1", "apiKey": "sk-test-inline-key-123"},
                "models": {"gpt-6.3-astra": {"name": "GPT-6.3 Astra"}},
            },
            "custom": {
                "settings": {"apiKey": "{env:SUB2API_API_KEY}"},
            },
        },
        "skills": [f"{src_home}/.agents/skills"],
    }
    (cfg_dir / "opencode.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    (cfg_dir / "service.json").write_text('{"password":"pw"}\n', encoding="utf-8")
    (data_dir / "auth.json").write_text('{"openai":{"key":"sk-auth-json"}}\n', encoding="utf-8")

    db_path = data_dir / "opencode.db"
    con = sqlite3.connect(db_path)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE project (id TEXT PRIMARY KEY)")
        con.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, title TEXT, time_updated INTEGER)")
        con.execute("CREATE TABLE session_message (id TEXT PRIMARY KEY, content TEXT)")
        con.execute("CREATE TABLE credential (id TEXT PRIMARY KEY, integration_id TEXT, label TEXT, value TEXT, active INTEGER)")
        con.execute("INSERT INTO project VALUES ('proj1')")
        con.execute("INSERT INTO session_v2 VALUES ('ses1', 'OpenCode Test Session', 100)")
        con.execute("INSERT INTO session_message VALUES ('msg1', 'hello opencode')")
        con.execute("INSERT INTO credential VALUES ('c1', 'google', 'Gemini API key', 'AIzaFakeSecretForUnitTest', 1)")
        con.commit()
    finally:
        con.close()
    return data_dir, cfg_dir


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

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch("pathlib.Path.home", return_value=root / "isolated_home"):
                manifest = core.build_bundle(
                    src_agy,
                    zip_path,
                    machine="SourceWin",
                    extras={"core_agy": True, "t3": True},
                    t3_dir=src_t3,
                    codex_dir=root / "no_codex",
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
                stats = core.apply_bundle(zip_path, dst_agy, force=True, t3_dir=dst_t3, codex_dir=root / "dst_codex")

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

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch("pathlib.Path.home", return_value=root / "isolated_home"):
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

    def test_detect_inspect_pack_and_restore_opencode_with_keys_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_home = str(root / "oldhome")
            src_oc_data, src_oc_cfg = _make_opencode_dirs(root / "oldhome", src_home=src_home)
            src_agy = _make_agy_dir(root / "src_agy")
            dst_agy = root / "dst_agy"
            dst_oc_data = root / "newhome" / ".local" / "share" / "opencode"
            dst_oc_cfg = root / "newhome" / ".config" / "opencode"
            zip_path = root / "oc-bundle.zip"

            with mock.patch.dict(os.environ, {"SUB2API_API_KEY": "sk-env-secret-999"}):
                with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                     mock.patch("pathlib.Path.home", return_value=root / "isolated_home"), \
                     mock.patch.object(core, "default_opencode_state_dir", return_value=root / "isolated_state"), \
                     mock.patch.object(core, "default_opencode_desktop_dir", return_value=root / "isolated_desk"):
                    info = core.inspect_opencode_dir(src_oc_data, src_oc_cfg)
                    self.assertTrue(info["exists"])
                    self.assertEqual(info["sessions"], 1)
                    self.assertEqual(info["providers"], 2)
                    self.assertEqual(info["keys"], 4)  # 1 db cred + 2 inline/placeholder + 1 auth.json

                    manifest = core.build_bundle(
                        src_agy,
                        zip_path,
                        machine="ARM-Node",
                        extras={"core_agy": False, "t3": False, "opencode": True},
                        oc_data_dir=src_oc_data,
                        oc_config_dir=src_oc_cfg,
                    )
                    self.assertTrue(manifest["opencode_included"])
                    self.assertEqual(manifest["opencode_sessions_count"], 1)

                    with zipfile.ZipFile(zip_path, "r") as zf:
                        names = set(zf.namelist())
                    self.assertIn("_opencode/config/opencode.json", names)
                    self.assertIn("_opencode/data/opencode.db", names)
                    self.assertIn("_opencode/data/auth.json", names)
                    self.assertIn("_opencode/env_vars.json", names)
                    self.assertFalse(any("_opencode/data/log/" in n for n in names))
                    self.assertFalse(any("_opencode/data/repos/" in n for n in names))

                    stats = core.apply_bundle(
                        zip_path,
                        dst_agy,
                        force=True,
                        oc_data_dir=dst_oc_data,
                        oc_config_dir=dst_oc_cfg,
                    )
            self.assertTrue(stats["oc_restored"])
            self.assertEqual(stats["oc_sessions"], 1)
            self.assertTrue((dst_oc_cfg / ".env").exists())
            self.assertIn("SUB2API_API_KEY=sk-env-secret-999", (dst_oc_cfg / ".env").read_text(encoding="utf-8"))
            restored_cfg = json.loads((dst_oc_cfg / "opencode.json").read_text(encoding="utf-8"))
            self.assertEqual(restored_cfg["providers"]["sub2api"]["settings"]["apiKey"], "sk-test-inline-key-123")
            self.assertTrue((dst_oc_data / "auth.json").exists())

            with contextlib.closing(sqlite3.connect(dst_oc_data / "opencode.db")) as con:
                row = con.execute("SELECT label, value FROM credential WHERE id='c1'").fetchone()
            self.assertEqual(row, ("Gemini API key", "AIzaFakeSecretForUnitTest"))

    def test_lan_share_server_transfers_opencode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_agy = _make_agy_dir(root / "srv_agy")
            src_oc_data, src_oc_cfg = _make_opencode_dirs(root / "srv_home")
            dst_agy = root / "cli_agy"
            dst_oc_data = root / "cli_home" / ".local" / "share" / "opencode"
            dst_oc_cfg = root / "cli_home" / ".config" / "opencode"

            srv = core.SyncShareServer(
                src_agy,
                machine="ARM-Node",
                port=0,
                token="ocsec",
                oc_data_dir=src_oc_data,
                oc_config_dir=src_oc_cfg,
            )
            import socket
            with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
                s.bind(("127.0.0.1", 0))
                srv.port = s.getsockname()[1]

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch("pathlib.Path.home", return_value=root / "isolated_home"), \
                 mock.patch.object(core, "default_opencode_state_dir", return_value=root / "isolated_state"), \
                 mock.patch.object(core, "default_opencode_desktop_dir", return_value=root / "isolated_desk"):
                srv.start()
                try:
                    info = core.fetch_peer_info(f"127.0.0.1:{srv.port}", token="ocsec")
                    self.assertTrue(info["opencode"]["exists"])
                    self.assertEqual(info["opencode"]["sessions"], 1)
                    self.assertEqual(info["opencode"]["providers"], 2)

                    stats = core.download_and_apply_from_peer(
                        f"127.0.0.1:{srv.port}",
                        dst_agy,
                        token="ocsec",
                        force=True,
                        extras={"core_agy": False, "t3": False, "opencode": True},
                        oc_data_dir=dst_oc_data,
                        oc_config_dir=dst_oc_cfg,
                    )
                    self.assertTrue(stats["oc_restored"])
                    self.assertEqual(stats["oc_sessions"], 1)
                    self.assertTrue((dst_oc_cfg / "opencode.json").exists())
                    self.assertTrue((dst_oc_data / "opencode.db").exists())
                finally:
                    srv.stop()

    def test_selective_import_only_restores_checked_software_and_skips_others(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_agy = _make_agy_dir(root / "src_agy", title="Do Not Restore")
            src_t3 = _make_t3_dir(root / "src_t3", src_home=str(root / "src_home"))
            src_oc_data, src_oc_cfg = _make_opencode_dirs(root / "src_home")
            zip_path = root / "full-bundle.zip"

            dst_agy = root / "dst_agy"
            dst_t3 = root / "dst_t3"
            dst_oc_data = root / "dst_home" / ".local" / "share" / "opencode"
            dst_oc_cfg = root / "dst_home" / ".config" / "opencode"

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch("pathlib.Path.home", return_value=root / "isolated_home"), \
                 mock.patch.object(core, "default_opencode_state_dir", return_value=root / "isolated_state"), \
                 mock.patch.object(core, "default_opencode_desktop_dir", return_value=root / "isolated_desk"):
                core.build_bundle(
                    src_agy,
                    zip_path,
                    machine="AllThree",
                    extras={"core_agy": True, "t3": True, "opencode": True},
                    t3_dir=src_t3,
                    oc_data_dir=src_oc_data,
                    oc_config_dir=src_oc_cfg,
                )
                binfo = core.inspect_bundle(zip_path)
                self.assertTrue(binfo["has_agy"])
                self.assertTrue(binfo["has_t3"])
                self.assertTrue(binfo["has_opencode"])

                # Even when Antigravity & T3 are running, OpenCode-only restore must succeed & isolate
                with mock.patch.object(core, "is_antigravity_running", return_value=["antigravity"]), \
                     mock.patch.object(core, "is_t3_running", return_value=["t3"]), \
                     mock.patch.object(core, "is_opencode_running", return_value=[]), \
                     mock.patch("pathlib.Path.home", return_value=root / "isolated_home"), \
                     mock.patch.object(core, "default_opencode_state_dir", return_value=root / "isolated_state"), \
                     mock.patch.object(core, "default_opencode_desktop_dir", return_value=root / "isolated_desk"):
                    stats = core.apply_bundle(
                        zip_path,
                        dst_agy,
                        force=False,
                        t3_dir=dst_t3,
                        oc_data_dir=dst_oc_data,
                        oc_config_dir=dst_oc_cfg,
                        selected_items={"core_agy": False, "t3": False, "opencode": True},
                    )
            self.assertTrue(stats["oc_restored"])
            self.assertFalse(stats["t3_restored"])
            self.assertEqual(stats["conv_written"], 0)
            self.assertFalse((dst_agy / "conversations").exists())
            self.assertFalse((dst_t3 / "userdata" / "statev2.sqlite").exists())
            self.assertTrue((dst_oc_data / "opencode.db").exists())

    def test_lan_server_selective_opencode_only_does_not_pack_agy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_agy = _make_agy_dir(root / "srv_agy", title="Should Not Transfer")
            src_t3 = _make_t3_dir(root / "srv_t3", src_home=str(root / "srv_home"))
            src_oc_data, src_oc_cfg = _make_opencode_dirs(root / "srv_home")
            dst_agy = root / "cli_agy"
            dst_t3 = root / "cli_t3"
            dst_oc_data = root / "cli_home" / ".local" / "share" / "opencode"
            dst_oc_cfg = root / "cli_home" / ".config" / "opencode"

            srv = core.SyncShareServer(
                src_agy,
                machine="Srv",
                port=0,
                t3_dir=src_t3,
                oc_data_dir=src_oc_data,
                oc_config_dir=src_oc_cfg,
            )
            import socket
            with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
                s.bind(("127.0.0.1", 0))
                srv.port = s.getsockname()[1]

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch.object(core, "is_antigravity_running", return_value=["antigravity"]), \
                 mock.patch.object(core, "is_t3_running", return_value=["t3"]), \
                 mock.patch.object(core, "is_opencode_running", return_value=[]), \
                 mock.patch("pathlib.Path.home", return_value=root / "isolated_home"), \
                 mock.patch.object(core, "default_opencode_state_dir", return_value=root / "isolated_state"), \
                 mock.patch.object(core, "default_opencode_desktop_dir", return_value=root / "isolated_desk"):
                srv.start()
                try:
                    stats = core.download_and_apply_from_peer(
                        f"127.0.0.1:{srv.port}",
                        dst_agy,
                        force=False,
                        extras={"core_agy": False, "t3": False, "opencode": True},
                        t3_dir=dst_t3,
                        oc_data_dir=dst_oc_data,
                        oc_config_dir=dst_oc_cfg,
                    )
                finally:
                    srv.stop()
            self.assertTrue(stats["oc_restored"])
            self.assertFalse(stats["t3_restored"])
            self.assertFalse((dst_agy / "conversations").exists())
            self.assertFalse((dst_t3 / "userdata" / "statev2.sqlite").exists())
            self.assertTrue((dst_oc_cfg / "opencode.json").exists())

    def test_t3_only_sync_includes_codex_config_auth_and_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_home = root / "src_home"
            dst_home = root / "dst_home"
            src_t3 = _make_t3_dir(src_home / ".t3", src_home=str(src_home))
            src_codex = src_home / ".codex"
            (src_codex / "skills" / "custom-skill").mkdir(parents=True)
            (src_codex / "config.toml").write_text(
                f'model_provider = "custom"\nmodel = "gpt-6.3-astra"\nnotes_dir = "{src_home}/notes"\n',
                encoding="utf-8",
            )
            (src_codex / "auth.json").write_text('{"OPENAI_API_KEY": "sk-codex-test"}\n', encoding="utf-8")
            (src_codex / "skills" / "custom-skill" / "SKILL.md").write_text("# T3 Custom Skill\n", encoding="utf-8")

            zip_path = root / "t3_only.zip"
            dst_agy = dst_home / ".gemini" / "antigravity"
            dst_t3 = dst_home / ".t3"
            dst_codex = dst_home / ".codex"

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch.object(core, "is_t3_running", return_value=[]):
                with mock.patch("pathlib.Path.home", return_value=src_home):
                    core.build_bundle(
                        src_home / ".gemini" / "antigravity",
                        zip_path,
                        machine="T3Src",
                        extras={"core_agy": False, "t3": True, "opencode": False},
                        t3_dir=src_t3,
                        codex_dir=src_codex,
                    )
                with mock.patch("pathlib.Path.home", return_value=dst_home):
                    stats = core.apply_bundle(
                        zip_path,
                        dst_agy,
                        force=False,
                        t3_dir=dst_t3,
                        selected_items={"core_agy": False, "t3": True, "opencode": False},
                        codex_dir=dst_codex,
                    )

            self.assertTrue(stats["t3_restored"])
            self.assertFalse(stats["oc_restored"])
            self.assertFalse((dst_agy / "conversations").exists())
            self.assertTrue((dst_t3 / "service.env").exists())
            self.assertTrue((dst_t3 / "userdata" / "settings.json").exists())
            self.assertIn(str(dst_home), (dst_codex / "config.toml").read_text(encoding="utf-8"))
            self.assertIn("sk-codex-test", (dst_codex / "auth.json").read_text(encoding="utf-8"))
            self.assertEqual((dst_codex / "skills" / "custom-skill" / "SKILL.md").read_text(encoding="utf-8"), "# T3 Custom Skill\n")

    def test_opencode_only_sync_includes_state_and_codex_skills_without_codex_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_home = root / "src_home"
            dst_home = root / "dst_home"
            src_oc_data, src_oc_cfg = _make_opencode_dirs(src_home)
            src_oc_state = src_home / ".local" / "state" / "opencode"
            src_oc_state.mkdir(parents=True)
            (src_oc_state / "prompt-history.jsonl").write_text('{"input":"hello"}\n', encoding="utf-8")

            src_oc_desk = src_home / ".local" / "share" / "rune-opencode.stable"
            src_oc_desk.mkdir(parents=True)
            with contextlib.closing(sqlite3.connect(src_oc_desk / "opencode.sqlite")) as con:
                con.execute("CREATE TABLE state (name TEXT, key TEXT, value TEXT)")
                con.execute("INSERT INTO state VALUES ('opencode.global.dat', 'language', 'zh-CN')")
                con.commit()

            src_codex = src_home / ".codex"
            (src_codex / "skills" / ".system" / "helper").mkdir(parents=True)
            (src_codex / "skills" / ".system" / "helper" / "SKILL.md").write_text("# OC Sys Skill\n", encoding="utf-8")
            (src_codex / "auth.json").write_text('{"secret":"should-not-copy"}\n', encoding="utf-8")

            zip_path = root / "oc_only.zip"
            dst_agy = dst_home / ".gemini" / "antigravity"
            dst_t3 = dst_home / ".t3"
            dst_oc_data = dst_home / ".local" / "share" / "opencode"
            dst_oc_cfg = dst_home / ".config" / "opencode"
            dst_oc_state = dst_home / ".local" / "state" / "opencode"
            dst_oc_desk = dst_home / ".local" / "share" / "rune-opencode.stable"
            dst_codex = dst_home / ".codex"

            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch.object(core, "is_opencode_running", return_value=[]):
                with mock.patch.object(core, "default_opencode_state_dir", return_value=src_oc_state):
                    core.build_bundle(
                        src_home / ".gemini" / "antigravity",
                        zip_path,
                        machine="OCSrc",
                        extras={"core_agy": False, "t3": False, "opencode": True},
                        oc_data_dir=src_oc_data,
                        oc_config_dir=src_oc_cfg,
                        codex_dir=src_codex,
                        oc_desktop_dir=src_oc_desk,
                    )
                with mock.patch.object(core, "default_opencode_state_dir", return_value=dst_oc_state):
                    stats = core.apply_bundle(
                        zip_path,
                        dst_agy,
                        force=False,
                        t3_dir=dst_t3,
                        oc_data_dir=dst_oc_data,
                        oc_config_dir=dst_oc_cfg,
                        selected_items={"core_agy": False, "t3": False, "opencode": True},
                        codex_dir=dst_codex,
                        oc_desktop_dir=dst_oc_desk,
                    )

            self.assertTrue(stats["oc_restored"])
            self.assertFalse(stats["t3_restored"])
            self.assertTrue((dst_oc_cfg / "opencode.json").exists())
            self.assertTrue((dst_oc_data / "auth.json").exists())
            self.assertTrue((dst_oc_state / "prompt-history.jsonl").exists())
            self.assertTrue((dst_oc_desk / "opencode.sqlite").exists())
            with contextlib.closing(sqlite3.connect(dst_oc_desk / "opencode.sqlite")) as con:
                row = con.execute("SELECT value FROM state WHERE key='language'").fetchone()
                self.assertEqual(row[0], "zh-CN")
            self.assertTrue((dst_codex / "skills" / ".system" / "helper" / "SKILL.md").exists())
            self.assertFalse((dst_codex / "auth.json").exists())

    def test_sync_share_server_stop_with_timeout_is_fast_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv = core.SyncShareServer(_make_agy_dir(root / "agy"), machine="Srv", port=0)
            import socket
            with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
                s.bind(("127.0.0.1", 0))
                srv.port = s.getsockname()[1]
            srv.start()
            self.assertTrue(srv.is_running)
            srv.stop(wait_timeout=0.5)
            self.assertFalse(srv.is_running)
            srv.stop(wait_timeout=0.5)  # idempotent

    def test_load_config_strips_legacy_agy_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            new_cfg = root / "config.json"
            legacy_cfg = root / "agy-sync-gui.json"
            legacy_cfg.write_text(
                json.dumps({"machine": "Oracle-arm", "agy_dir": "/home/ubuntu/.gemini/antigravity-cli", "port": 47851}),
                encoding="utf-8",
            )
            with mock.patch.object(core, "CONFIG_PATH", new_cfg), \
                 mock.patch.object(core, "LEGACY_CONFIG_PATH", legacy_cfg):
                loaded = core.load_config()
            self.assertEqual(loaded["machine"], "Oracle-arm")
            self.assertNotIn("agy_dir", loaded)

    def test_merge_summaries_db_rewrites_app_data_dir_and_cleans_wal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote_dir = _make_agy_dir(root / "antigravity-cli", cid="22222222-2222-2222-2222-222222222222", title="CLI Session")
            local_dir = _make_agy_dir(root / "antigravity", cid="11111111-1111-1111-1111-111111111111", title="App Session")
            local_db = local_dir / core.SUMMARIES_DB
            con = sqlite3.connect(local_db)
            try:
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("UPDATE conversation_summaries SET title='App WAL Updated'")
                con.commit()
            finally:
                con.close()

            ins, upd = core.merge_summaries_db(remote_dir / core.SUMMARIES_DB, local_db, target_app_data_dir="antigravity")
            self.assertEqual((ins, upd), (1, 0))
            with contextlib.closing(sqlite3.connect(local_db)) as con:
                rows = dict(con.execute("SELECT conversation_id, app_data_dir FROM conversation_summaries").fetchall())
                t1 = con.execute(
                    "SELECT title FROM conversation_summaries WHERE conversation_id='11111111-1111-1111-1111-111111111111'"
                ).fetchone()[0]
            self.assertEqual(t1, "App WAL Updated")
            self.assertEqual(rows["22222222-2222-2222-2222-222222222222"], "antigravity")

    def test_normalize_shell_scripts_posix(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX only")
        with tempfile.TemporaryDirectory() as tmp:
            sh = Path(tmp) / "run.sh"
            sh.write_bytes(b"#!/usr/bin/env bash\r\necho hi\r\n")
            sh.chmod(0o644)
            fixed = core._normalize_shell_scripts_posix(Path(tmp))
            self.assertEqual(fixed, 1)
            self.assertEqual(sh.read_bytes(), b"#!/usr/bin/env bash\necho hi\n")
            self.assertEqual(sh.stat().st_mode & 0o777, 0o755)

    def test_start_antigravity_linux_prefers_desktop_when_app_dir_selected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp) / "antigravity-cli-daemon.service"
            unit.write_text("[Unit]\n", encoding="utf-8")
            with mock.patch.object(core.sys, "platform", "linux"), \
                 mock.patch.object(core, "_linux_agy_daemon_unit", return_value=unit), \
                 mock.patch("shutil.which", side_effect=lambda name: "/usr/bin/antigravity" if name == "antigravity" else "/usr/bin/systemctl"), \
                 mock.patch("subprocess.Popen") as mpopen:
                msg = core.start_antigravity(agy_dir=Path("/home/ubuntu/.gemini/antigravity"))
            self.assertIn("/usr/bin/antigravity", msg)
            mpopen.assert_called_once()

    def test_cleanup_orphans_online_for_brain_only_and_auto_restart_for_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agy = _make_agy_dir(root / ".gemini" / "antigravity", "11111111-1111-1111-1111-111111111111", "Keep")
            orphan_br = agy / "brain" / "deadbeef-0000-0000-0000-000000000000"
            orphan_br.mkdir(parents=True)
            (orphan_br / "note.txt").write_text("hi", encoding="utf-8")

            # Case 1: Only orphan brain dir -> cleans online even while Antigravity is running
            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch.object(core, "is_antigravity_running", return_value=["antigravity-app"]), \
                 mock.patch.object(core, "stop_antigravity") as mstop, \
                 mock.patch.object(core, "start_antigravity") as mstart:
                res = core.cleanup_orphans(agy, force=False, auto_restart=False)
            self.assertEqual(res["removed_brains"], 1)
            self.assertFalse(orphan_br.exists())
            mstop.assert_not_called()
            mstart.assert_not_called()

            # Case 2: Orphan summary row -> stops & restarts Antigravity when auto_restart=True
            with contextlib.closing(sqlite3.connect(agy / core.SUMMARIES_DB)) as con:
                con.execute(
                    "INSERT INTO conversation_summaries(conversation_id, title, last_modified_time, app_data_dir) "
                    "VALUES (?, ?, ?, ?)",
                    ("22222222-2222-2222-2222-222222222222", "Deleted", "2026-01-01 00:00:00+00:00", "antigravity"),
                )
                con.commit()
            with mock.patch.object(core, "BACKUP_ROOT", root / "backups"), \
                 mock.patch.object(core, "is_antigravity_running", return_value=["antigravity-app"]), \
                 mock.patch.object(core, "stop_antigravity") as mstop, \
                 mock.patch.object(core, "start_antigravity") as mstart:
                res2 = core.cleanup_orphans(agy, force=False, auto_restart=True)
            self.assertEqual(res2["removed_summaries"], 1)
            mstop.assert_called_once()
            mstart.assert_called_once()


if __name__ == "__main__":
    unittest.main()
