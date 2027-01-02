"""Core sync engine for Ai Sync (Antigravity + T3 Code + AI environment sync)."""

from __future__ import annotations

import contextlib
import datetime as dt
import http.server
import json
import os
import re
import shutil
import socket
import socketserver
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

LogFn = Callable[[str], None]

APP_NAME = "Ai Sync"
BUNDLE_PREFIX = "ai-sync"
DEFAULT_PORT = 47851
SUMMARIES_DB = "conversation_summaries.db"
CONVS_DIR = "conversations"
SYNC_DIRS = ("brain", "annotations", "chapter_titles", "media_cas")
CONFIG_PATH = Path.home() / ".ai-sync" / "config.json"
LEGACY_CONFIG_PATH = Path.home() / ".gemini" / "antigravity" / "agy-sync-gui.json"
BACKUP_ROOT = Path.home() / ".ai-sync-backups"

T3_DB_REL = Path("userdata") / "statev2.sqlite"
T3_SINGLE_FILES = (
    "service.env",
    "usage-host-id",
    "userdata/settings.json",
    "userdata/keybindings.json",
    "userdata/keybindings-migrations",
    "userdata/model-manifest.json",
    "userdata/compacted-at-v2",
    "userdata/anonymous-id",
    "userdata/environment-id",
)
T3_USER_DIRS = (
    "userdata/attachments",
    "userdata/themes",
    "userdata/usage",
    "userdata/mcp-catalogs",
    "userdata/secrets",
    "userdata/providers",
    "scratch",
)
T3_SKIP_DIRS = {"log", "logs", "crashes", "cache", "caches", "node_modules", ".git", "__pycache__"}
T3_EPHEMERAL_SECRET_PREFIXES = ("cloud-health-jti-", "cloud-health-nonce-", "dpop-proof-")

OPENCODE_DB_NAME = "opencode.db"
OPENCODE_SKIP_DIRS = {"log", "logs", "repos", "bin", "shell", "locks", "pty", "node_modules", ".git", "__pycache__", "cli"}
OPENCODE_SENSITIVE_FILES = ("opencode.json", "opencode.jsonc", "service.json", "auth.json", ".env")
OPENCODE_COMMON_ENV_VARS = ("SUB2API_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENCODE_API_KEY")

EXTRA_ITEMS: dict[str, tuple[str, Path]] = {
    # key -> (arc_prefix, host_path)
    "rules": ("_extra/gemini/GEMINI.md", Path.home() / ".gemini" / "GEMINI.md"),
    "rules_dir": ("_extra/gemini/config/rules", Path.home() / ".gemini" / "config" / "rules"),
    "skills": ("_extra/gemini/config/skills", Path.home() / ".gemini" / "config" / "skills"),
    "agents_skills": ("_extra/agents/skills", Path.home() / ".agents" / "skills"),
    "mcp": ("_extra/antigravity/mcp_config.json", Path.home() / ".gemini" / "antigravity" / "mcp_config.json"),
    "mcp_global": ("_extra/gemini/config/mcp_config.json", Path.home() / ".gemini" / "config" / "mcp_config.json"),
    "plugins": ("_extra/gemini/config/plugins", Path.home() / ".gemini" / "config" / "plugins"),
    "powertools_settings": (
        "_extra/antigravity/plugin_data/agy-powertools/settings.json",
        Path.home() / ".gemini" / "antigravity" / "plugin_data" / "agy-powertools" / "settings.json",
    ),
    "scripts": ("_extra/antigravity/scripts", Path.home() / ".gemini" / "antigravity" / "scripts"),
    "hooks": ("_extra/gemini/config/hooks.json", Path.home() / ".gemini" / "config" / "hooks.json"),
    "codex_config": ("_extra/codex/config.toml", Path.home() / ".codex" / "config.toml"),
    "codex_auth": ("_extra/codex/auth.json", Path.home() / ".codex" / "auth.json"),
    "codex_skills": ("_extra/codex/skills", Path.home() / ".codex" / "skills"),
    "gitconfig": ("_extra/home/gitconfig", Path.home() / ".gitconfig"),
    "ssh": ("_extra/home/ssh", Path.home() / ".ssh"),
}


def _is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or Windows reparse point (junction)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    if file_attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return True
    return False


def _has_link_inside(target: Path, base: Path) -> bool:
    """Return True if target or any ancestor up to (excluding) base is a symlink/junction."""
    cur = target
    try:
        base_abs = base.resolve(strict=False)
    except OSError:
        base_abs = base
    while True:
        if _is_link_or_junction(cur):
            return True
        if cur == base or cur.parent == cur:
            break
        try:
            if cur.resolve(strict=False) == base_abs:
                break
        except OSError:
            pass
        cur = cur.parent
    return False


def _copytree_filtered(
    src: Path,
    dst: Path,
    skip_dirs: set[str] | None = None,
    skip_links: bool = True,
    follow_dir_links: bool = False,
) -> int:
    skip = skip_dirs or set()
    copied = 0
    visited_dirs: set[str] = set()

    def _walk(cur_src: Path, cur_dst: Path) -> None:
        nonlocal copied
        try:
            real_key = os.path.normcase(os.path.realpath(cur_src))
        except OSError:
            return
        if real_key in visited_dirs:
            return
        visited_dirs.add(real_key)
        try:
            entries = list(os.scandir(cur_src))
        except OSError:
            return
        cur_dst.mkdir(parents=True, exist_ok=True)
        for entry in entries:
            name = entry.name
            ep = Path(entry.path)
            is_link = _is_link_or_junction(ep)
            try:
                is_dir = ep.is_dir()
            except OSError:
                continue
            if is_dir:
                if name in skip:
                    continue
                if is_link and not follow_dir_links:
                    continue
                _walk(ep, cur_dst / name)
            else:
                if is_link and skip_links and not follow_dir_links:
                    continue
                try:
                    shutil.copy2(ep, cur_dst / name)
                    copied += 1
                except OSError:
                    pass

    _walk(src, dst)
    return copied


def _collect_plugins_manifest() -> str:
    agy_bin = shutil.which("agy")
    if agy_bin:
        try:
            res = subprocess.run(
                [agy_bin, "plugin", "list"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        except Exception:
            pass
    pdir = Path.home() / ".gemini" / "config" / "plugins"
    if pdir.exists():
        names = sorted(d.name for d in pdir.iterdir() if d.is_dir())
        return "Installed plugins:\n" + "\n".join(f"- {n}" for n in names)
    return ""


BASE_RUNTIMES: list[dict[str, str]] = [
    {
        "cmd": "git",
        "label": "Git（插件/仓库同步与版本控制）",
        "win": "winget install --id Git.Git -e --source winget",
        "mac": "brew install git",
        "linux": "sudo apt-get install -y git",
    },
    {
        "cmd": "node",
        "label": "Node.js LTS（含 npm/npx，大部分 MCP 服务依赖）",
        "win": "winget install --id OpenJS.NodeJS.LTS -e --source winget",
        "mac": "brew install node",
        "linux": "sudo apt-get install -y nodejs npm",
    },
    {
        "cmd": "python",
        "label": "Python 3（脚本与工具依赖）",
        "win": "winget install --id Python.Python.3.12 -e --source winget",
        "mac": "brew install python",
        "linux": "sudo apt-get install -y python3 python3-venv python3-tk",
    },
    {
        "cmd": "uv",
        "label": "uv（Python 工具链 / mcp-server-qdrant）",
        "win": "winget install --id astral-sh.uv -e --source winget",
        "mac": "brew install uv",
        "linux": "curl -LsSf https://astral.sh/uv/install.sh | sh",
    },
    {
        "cmd": "gh",
        "label": "GitHub CLI（GitHub 插件与仓库操作）",
        "win": "winget install --id GitHub.cli -e --source winget",
        "mac": "brew install gh",
        "linux": "sudo apt-get install -y gh",
    },
    {
        "cmd": "tailscale",
        "label": "Tailscale（异地直连同步）",
        "win": "winget install --id Tailscale.Tailscale -e --source winget",
        "mac": "brew install --cask tailscale",
        "linux": "curl -fsSL https://tailscale.com/install.sh | sh",
    },
    {
        "cmd": "rg",
        "label": "ripgrep（高速代码搜索）",
        "win": "winget install --id BurntSushi.ripgrep.MSVC -e --source winget",
        "mac": "brew install ripgrep",
        "linux": "sudo apt-get install -y ripgrep",
    },
    {
        "cmd": "ffmpeg",
        "label": "FFmpeg（音视频处理）",
        "win": "winget install --id Gyan.FFmpeg -e --source winget",
        "mac": "brew install ffmpeg",
        "linux": "sudo apt-get install -y ffmpeg",
    },
]


def _check_missing_runtimes() -> tuple[list[dict[str, str]], list[str]]:
    """Probe PATH for base runtimes required by Antigravity on the target machine."""
    missing: list[dict[str, str]] = []
    present: list[str] = []
    for item in BASE_RUNTIMES:
        cmd = item["cmd"]
        found = shutil.which(cmd)
        if not found and cmd == "python":
            found = shutil.which("python3")
        if found:
            present.append(cmd)
        else:
            missing.append(item)
    return missing, present


def _detect_external_mcp_deps(stage: Path) -> dict[str, object]:
    """Scan staged mcp_config.json files for global npm packages, uv tools, and known local repos."""
    npm_pkgs: set[str] = set()
    uv_tools: set[str] = set()
    manual_bins: set[str] = set()
    needs_aas = False
    mcp_files: list[Path] = []
    for rel in ("_extra/antigravity/mcp_config.json", "_extra/gemini/config/mcp_config.json"):
        p = stage / rel
        if p.exists():
            mcp_files.append(p)
    plugins_root = stage / "_extra" / "gemini" / "config" / "plugins"
    if plugins_root.exists():
        mcp_files.extend(plugins_root.glob("*/mcp_config.json"))

    npm_re = re.compile(r"node_modules[/\\]+((?:@[^/\\]+[/\\]+)?[^/\\]+)")

    def _collect_strings(obj: object) -> list[str]:
        if isinstance(obj, str):
            return [obj]
        if isinstance(obj, dict):
            out: list[str] = []
            for v in obj.values():
                out.extend(_collect_strings(v))
            return out
        if isinstance(obj, list):
            out = []
            for v in obj:
                out.extend(_collect_strings(v))
            return out
        return []

    for mf in mcp_files:
        try:
            raw = mf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            texts = _collect_strings(json.loads(raw))
        except Exception:
            texts = [raw]
        for text in texts:
            for m in npm_re.finditer(text):
                pkg = re.sub(r"[/\\]+", "/", m.group(1)).strip()
                if pkg:
                    npm_pkgs.add(pkg)
            low = text.lower()
            if "chrome-devtools-mcp" in low:
                npm_pkgs.add("chrome-devtools-mcp")
            if "mcp-gemini-app" in low:
                npm_pkgs.add("mcp-gemini-app")
            if "mcp-server-qdrant" in low:
                uv_tools.add("mcp-server-qdrant")
            if "cua-driver" in low:
                manual_bins.add("cua-driver（桌面 GUI 驱动程序，安装后建议执行 cua-driver telemetry disable）")
            if text.strip().lower() == "codegraph":
                manual_bins.add("codegraph（代码图谱 CLI，需在新机单独安装）")
            if ".aas" in low and "agentic-awesome-skills" in low:
                needs_aas = True

    return {
        "npm_packages": sorted(npm_pkgs),
        "uv_tools": sorted(uv_tools),
        "manual_bins": sorted(manual_bins),
        "needs_aas_repo": needs_aas,
    }


def _probe_node_env() -> dict[str, object]:
    """Return local node/npm binary paths, major versions, and global npm roots."""
    node_bin = shutil.which("node") or ""
    npm_bin = shutil.which("npm") or ""
    node_major = 0
    node_ver = ""
    npm_major = 0
    npm_ver = ""
    npm_root = ""
    npm_prefix = ""
    cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    if node_bin:
        try:
            r = subprocess.run([node_bin, "-v"], capture_output=True, text=True, timeout=5, creationflags=cflags)
            if r.returncode == 0:
                node_ver = r.stdout.strip()
                m = re.match(r"v?(\d+)", node_ver)
                if m:
                    node_major = int(m.group(1))
        except Exception:
            pass
    if npm_bin:
        for flag, target in (("-v", "ver"), ("root -g", "root"), ("prefix -g", "prefix")):
            try:
                r = subprocess.run(
                    [npm_bin, *flag.split()],
                    capture_output=True, text=True, timeout=6, creationflags=cflags,
                )
                if r.returncode == 0:
                    val = r.stdout.strip()
                    if target == "ver":
                        npm_ver = val
                        m = re.match(r"v?(\d+)", val)
                        if m:
                            npm_major = int(m.group(1))
                    elif target == "root":
                        npm_root = val
                    elif target == "prefix":
                        npm_prefix = val
            except Exception:
                pass
    return {
        "node_bin": node_bin,
        "node_ver": node_ver,
        "node_major": node_major,
        "npm_bin": npm_bin,
        "npm_ver": npm_ver,
        "npm_major": npm_major,
        "npm_root": npm_root,
        "npm_prefix": npm_prefix,
    }


def _resolve_posix_tool(tool_name: str, npm_prefix: str = "") -> str:
    """Resolve a bare CLI tool name on POSIX (prefers ~/.local/bin, PATH, npm global bin)."""
    local_bin = Path.home() / ".local" / "bin" / tool_name
    if local_bin.exists():
        return str(local_bin)
    found = shutil.which(tool_name)
    if found:
        return found
    if npm_prefix:
        cand = Path(npm_prefix) / "bin" / tool_name
        if cand.exists():
            return str(cand)
    return tool_name


def _normalize_win_path_for_posix(val: str, source_home: str, target_home: str, npm_root: str = "") -> str:
    """Replace source_home prefixes and convert Windows separators to POSIX /."""
    out = val
    if source_home and target_home:
        src_norm = source_home.rstrip("/\\")
        dst_norm = target_home.rstrip("/\\").replace("\\", "/")
        src_fwd = src_norm.replace("\\", "/")
        src_bs = src_norm.replace("/", "\\")
        flags = re.IGNORECASE if re.match(r"^[A-Za-z]:", src_norm) else 0
        for s_pat in (src_fwd, src_bs):
            out = re.sub(re.escape(s_pat), lambda _m, v=dst_norm: v, out, flags=flags)
    # Map Windows global npm node_modules path to actual POSIX npm root -g
    if npm_root:
        out = re.sub(
            r"(?:[A-Za-z]:)?[/\\]+[^/\\]+[/\\]+[^/\\]+[/\\]+AppData[/\\]+Roaming[/\\]+npm[/\\]+node_modules[/\\]+",
            lambda _m, r=npm_root.rstrip("/") + "/": r,
            out,
            flags=re.IGNORECASE,
        )
        # Also handle already-replaced <target_home>/AppData/Roaming/npm/node_modules/
        if target_home:
            th = target_home.rstrip("/\\").replace("\\", "/")
            out = re.sub(
                re.escape(th) + r"[/\\]+AppData[/\\]+Roaming[/\\]+npm[/\\]+node_modules[/\\]+",
                lambda _m, r=npm_root.rstrip("/") + "/": r,
                out,
                flags=re.IGNORECASE,
            )
    # Convert backslashes when string looks like a path containing target_home, npm_root, or Windows leftovers
    if "\\" in out and (
        out.startswith("\\")
        or (target_home and target_home.replace("\\", "/") in out.replace("\\", "/"))
        or (npm_root and npm_root.replace("\\", "/") in out.replace("\\", "/"))
        or re.match(r"^[A-Za-z]:\\", out)
        or "AppData\\" in out
        or "node_modules" in out
        or "Program Files\\" in out
    ):
        out = out.replace("\\", "/")
    # Collapse duplicate slashes inside path (preserve URL schemes like http:// anywhere in string)
    if "://" not in out:
        out = re.sub(r"/{2,}", "/", out)
    return out


def _ensure_mcp_data_dirs(data: dict) -> list[str]:
    """Create parent/data directories referenced by MCP env vars and --cache-root args."""
    created: list[str] = []
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return created
    for srv in servers.values():
        if not isinstance(srv, dict):
            continue
        env = srv.get("env")
        if isinstance(env, dict):
            for k, v in env.items():
                if not isinstance(v, str) or not v.strip():
                    continue
                target_dir: Path | None = None
                if k == "MEMORY_FILE_PATH":
                    target_dir = Path(v).expanduser().parent
                elif k == "QDRANT_LOCAL_PATH":
                    target_dir = Path(v).expanduser()
                if target_dir is not None and not target_dir.exists():
                    try:
                        target_dir.mkdir(parents=True, exist_ok=True)
                        created.append(str(target_dir))
                    except OSError:
                        pass
        args = srv.get("args")
        if isinstance(args, list):
            for i, a in enumerate(args):
                if a == "--cache-root" and i + 1 < len(args) and isinstance(args[i + 1], str):
                    cdir = Path(args[i + 1]).expanduser()
                    if not cdir.exists():
                        try:
                            cdir.mkdir(parents=True, exist_ok=True)
                            created.append(str(cdir))
                        except OSError:
                            pass
    return created


def _rewrite_home_in_mcp_file(
    path: Path,
    source_home: str,
    target_home: str,
    node_env: dict[str, object] | None = None,
    _force_posix: bool | None = None,
) -> tuple[bool, list[str]]:
    """Structurally rewrite mcp_config.json for target platform and create required data dirs.

    Returns (modified, created_dirs).
    """
    if not path.exists():
        return False, []
    try:
        orig = path.read_text(encoding="utf-8")
    except OSError:
        return False, []

    is_posix = (os.name != "nt") if _force_posix is None else _force_posix
    src_is_win = bool(source_home and re.match(r"^[A-Za-z]:", source_home.strip()))
    need_home_replace = bool(
        source_home
        and target_home
        and (
            source_home.rstrip("/\\").lower() != target_home.rstrip("/\\").lower()
            if os.name == "nt"
            else source_home.rstrip("/\\") != target_home.rstrip("/\\")
        )
    )

    try:
        data = json.loads(orig)
    except Exception:
        # Fallback plain home replacement only if JSON is malformed
        if not need_home_replace:
            return False, []
        src_norm = source_home.rstrip("/\\")
        dst_norm = target_home.rstrip("/\\")
        updated = orig
        for s_pat, d_val in (
            (src_norm.replace("/", "\\").replace("\\", "\\\\"), dst_norm.replace("/", "\\").replace("\\", "\\\\")),
            (src_norm.replace("\\", "/"), dst_norm.replace("\\", "/")),
            (src_norm.replace("/", "\\"), dst_norm.replace("/", "\\")),
        ):
            updated = re.sub(re.escape(s_pat), lambda _m, v=d_val: v, updated, flags=re.IGNORECASE if src_is_win else 0)
        if updated != orig:
            path.write_text(updated, encoding="utf-8")
            return True, []
        return False, []

    if not isinstance(data, dict):
        return False, []

    node_env = node_env or (_probe_node_env() if is_posix else {})
    node_bin = str(node_env.get("node_bin") or "node")
    npm_root = str(node_env.get("npm_root") or "")
    npm_prefix = str(node_env.get("npm_prefix") or "")

    servers = data.get("mcpServers")
    changed = False
    if isinstance(servers, dict):
        for srv in servers.values():
            if not isinstance(srv, dict):
                continue
            cmd = str(srv.get("command") or "")
            args = [str(a) for a in (srv.get("args") or [])] if isinstance(srv.get("args"), list) else []

            if is_posix:
                # 1. Strip Windows `cmd /c <target> ...` wrapper
                if cmd.lower() in ("cmd", "cmd.exe") and len(args) >= 2 and args[0].lower() == "/c":
                    cmd = args[1]
                    args = args[2:]
                    changed = True

                # 2. Rewrite command
                new_cmd = _normalize_win_path_for_posix(cmd, source_home, target_home, npm_root=npm_root)
                low_cmd = new_cmd.lower()
                if low_cmd.endswith("/nodejs/node.exe") or low_cmd.endswith("/node.exe") or low_cmd == "node.exe":
                    new_cmd = node_bin
                elif low_cmd.endswith((".exe", ".cmd", ".bat")):
                    stem = Path(new_cmd.replace("\\", "/")).stem
                    new_cmd = _resolve_posix_tool(stem, npm_prefix=npm_prefix)
                elif new_cmd and "/" not in new_cmd and "\\" not in new_cmd:
                    resolved = _resolve_posix_tool(new_cmd, npm_prefix=npm_prefix)
                    if resolved != new_cmd:
                        new_cmd = resolved

                if new_cmd != cmd:
                    srv["command"] = new_cmd
                    changed = True

                # 3. Rewrite args
                new_args = [
                    _normalize_win_path_for_posix(a, source_home, target_home, npm_root=npm_root)
                    for a in args
                ]
                if new_args != (srv.get("args") or []):
                    srv["args"] = new_args
                    changed = True

                # 4. Rewrite env string values
                env = srv.get("env")
                if isinstance(env, dict):
                    for ek, ev in list(env.items()):
                        if isinstance(ev, str):
                            nv = _normalize_win_path_for_posix(ev, source_home, target_home, npm_root=npm_root)
                            if nv != ev:
                                env[ek] = nv
                                changed = True
            elif need_home_replace:
                # Windows -> Windows different username: replace source_home cleanly
                src_norm = source_home.rstrip("/\\")
                dst_norm = target_home.rstrip("/\\")

                def _rep_win(val: str) -> str:
                    out_v = val
                    for s_pat, d_val in (
                        (src_norm.replace("\\", "/"), dst_norm.replace("\\", "/")),
                        (src_norm.replace("/", "\\"), dst_norm.replace("/", "\\")),
                    ):
                        out_v = re.sub(re.escape(s_pat), lambda _m, v=d_val: v, out_v, flags=re.IGNORECASE)
                    return out_v

                nc = _rep_win(cmd)
                if nc != cmd:
                    srv["command"] = nc
                    changed = True
                na = [_rep_win(a) for a in args]
                if na != (srv.get("args") or []):
                    srv["args"] = na
                    changed = True
                env = srv.get("env")
                if isinstance(env, dict):
                    for ek, ev in list(env.items()):
                        if isinstance(ev, str):
                            nv = _rep_win(ev)
                            if nv != ev:
                                env[ek] = nv
                                changed = True

    if changed:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    created_dirs = _ensure_mcp_data_dirs(data)
    return changed, created_dirs


def _rewrite_home_in_text_file(
    path: Path,
    source_home: str,
    target_home: str,
    is_posix: bool | None = None,
) -> bool:
    """Replace source_home prefixes inside JSON/text files (e.g. hooks.json)."""
    if not path.exists() or not source_home or not target_home:
        return False
    target_posix = (os.name != "nt") if is_posix is None else is_posix
    src_norm = source_home.rstrip("/\\")
    dst_norm = target_home.rstrip("/\\")
    src_is_win = bool(re.match(r"^[A-Za-z]:", src_norm))
    if (
        src_norm.lower() == dst_norm.lower()
        if (src_is_win and not target_posix)
        else src_norm == dst_norm
    ):
        return False
    try:
        orig = path.read_text(encoding="utf-8")
    except OSError:
        return False
    updated = orig
    if target_posix:
        for s_pat in (src_norm.replace("/", "\\").replace("\\", "\\\\"), src_norm.replace("\\", "/"), src_norm.replace("/", "\\")):
            updated = re.sub(
                re.escape(s_pat),
                lambda _m, v=dst_norm.replace("\\", "/"): v,
                updated,
                flags=re.IGNORECASE if src_is_win else 0,
            )
    else:
        for s_pat, d_val in (
            (src_norm.replace("/", "\\").replace("\\", "\\\\"), dst_norm.replace("/", "\\").replace("\\", "\\\\")),
            (src_norm.replace("\\", "/"), dst_norm.replace("\\", "/")),
            (src_norm.replace("/", "\\"), dst_norm.replace("/", "\\")),
        ):
            updated = re.sub(re.escape(s_pat), lambda _m, v=d_val: v, updated, flags=re.IGNORECASE if src_is_win else 0)
    if updated != orig:
        path.write_text(updated, encoding="utf-8")
        return True
    return False


def _rewrite_t3_settings(
    path: Path,
    source_home: str,
    target_home: str,
    node_env: dict[str, object] | None = None,
    _force_posix: bool | None = None,
) -> bool:
    """Adapt T3 Code userdata/settings.json (home paths + mcpServers transport) for target OS."""
    if not path.exists():
        return False
    try:
        orig = path.read_text(encoding="utf-8")
        data = json.loads(orig)
    except Exception:
        return _rewrite_home_in_text_file(path, source_home, target_home, is_posix=_force_posix)
    if not isinstance(data, dict):
        return False

    is_posix = (os.name != "nt") if _force_posix is None else _force_posix
    node_env = node_env or (_probe_node_env() if is_posix else {})
    node_bin = str(node_env.get("node_bin") or "node")
    npm_root = str(node_env.get("npm_root") or "")
    npm_prefix = str(node_env.get("npm_prefix") or "")
    changed = False

    def _adapt_str(val: str) -> str:
        if is_posix:
            return _normalize_win_path_for_posix(val, source_home, target_home, npm_root=npm_root)
        if source_home and target_home:
            src_norm = source_home.rstrip("/\\")
            dst_norm = target_home.rstrip("/\\")
            out_v = val
            for s_pat, d_val in (
                (src_norm.replace("\\", "/"), dst_norm.replace("\\", "/")),
                (src_norm.replace("/", "\\"), dst_norm.replace("/", "\\")),
            ):
                out_v = re.sub(re.escape(s_pat), lambda _m, d=d_val: d, out_v, flags=re.IGNORECASE)
            return out_v
        return val

    servers = data.get("mcpServers")
    if isinstance(servers, dict):
        for srv in servers.values():
            if not isinstance(srv, dict):
                continue
            tr = srv.get("transport") if isinstance(srv.get("transport"), dict) else srv
            if tr.get("type") == "http":
                continue
            cmd = str(tr.get("command") or "")
            args = [str(a) for a in (tr.get("args") or [])] if isinstance(tr.get("args"), list) else []
            if is_posix and cmd:
                if cmd.lower() in ("cmd", "cmd.exe") and len(args) >= 2 and args[0].lower() == "/c":
                    cmd = args[1]
                    args = args[2:]
                    changed = True
                new_cmd = _adapt_str(cmd)
                low_cmd = new_cmd.lower()
                if low_cmd.endswith("/nodejs/node.exe") or low_cmd.endswith("/node.exe") or low_cmd == "node.exe" or Path(new_cmd).name == "node":
                    new_cmd = node_bin
                elif low_cmd.endswith((".exe", ".cmd", ".bat")):
                    new_cmd = _resolve_posix_tool(Path(new_cmd.replace("\\", "/")).stem, npm_prefix=npm_prefix)
                elif new_cmd and "/" not in new_cmd and "\\" not in new_cmd:
                    resolved = _resolve_posix_tool(new_cmd, npm_prefix=npm_prefix)
                    if resolved != new_cmd:
                        new_cmd = resolved
                if new_cmd != cmd:
                    tr["command"] = new_cmd
                    changed = True
            elif cmd:
                new_cmd = _adapt_str(cmd)
                if new_cmd != cmd:
                    tr["command"] = new_cmd
                    changed = True

            if args:
                new_args = [_adapt_str(a) for a in args]
                if new_args != tr.get("args"):
                    tr["args"] = new_args
                    changed = True

            env = tr.get("env")
            if isinstance(env, dict):
                for ek, ev in list(env.items()):
                    if isinstance(ev, str):
                        nv = _adapt_str(ev)
                        if nv != ev:
                            env[ek] = nv
                            changed = True

    if changed:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return changed


def _rewrite_t3_db_paths(
    db_path: Path,
    source_home: str,
    target_home: str,
    source_t3_dir: str,
    target_t3_dir: str,
) -> int:
    """Rewrite T3-internal project workspace_root paths (e.g. ~/.t3/scratch) across machines."""
    if not db_path.exists() or not target_t3_dir:
        return 0
    src_t3 = (source_t3_dir or (source_home.rstrip("/\\") + "/.t3" if source_home else "")).rstrip("/\\")
    if not src_t3:
        return 0
    dst_t3 = target_t3_dir.rstrip("/\\")
    is_posix = os.name != "nt"

    def _remap(val: str | None) -> str | None:
        if not val:
            return val
        val_fwd = val.replace("\\", "/")
        src_fwd = src_t3.replace("\\", "/")
        matched = (val_fwd.lower() == src_fwd.lower() or val_fwd.lower().startswith(src_fwd.lower() + "/"))
        if not matched and source_home:
            alt_src = source_home.rstrip("/\\").replace("\\", "/") + "/.t3"
            if val_fwd.lower() == alt_src.lower() or val_fwd.lower().startswith(alt_src.lower() + "/"):
                src_fwd = alt_src
                matched = True
        if not matched:
            return val
        suffix = val_fwd[len(src_fwd):]
        joined = dst_t3.replace("\\", "/") + suffix
        return joined if is_posix else joined.replace("/", "\\")

    updated = 0
    try:
        with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "projection_projects" in tables:
                cols = {r[1] for r in con.execute("PRAGMA table_info(projection_projects)").fetchall()}
                if "workspace_root" in cols and "project_id" in cols:
                    for pid, wroot in con.execute("SELECT project_id, workspace_root FROM projection_projects").fetchall():
                        nw = _remap(wroot)
                        if nw != wroot:
                            con.execute("UPDATE projection_projects SET workspace_root = ? WHERE project_id = ?", (nw, pid))
                            updated += 1
            if "orchestration_v2_projection_threads" in tables:
                cols = {r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_threads)").fetchall()}
                if "payload_json" in cols and "thread_id" in cols:
                    pass
            con.commit()
    except Exception:
        return updated
    return updated


def _collect_all_local_mcp_files() -> list[Path]:
    """Return all known local mcp_config.json files (2 main + plugin configs)."""
    files: list[Path] = []
    for rel in (
        Path.home() / ".gemini" / "config" / "mcp_config.json",
        Path.home() / ".gemini" / "antigravity" / "mcp_config.json",
    ):
        if rel.exists():
            files.append(rel)
    pdir = Path.home() / ".gemini" / "config" / "plugins"
    if pdir.exists():
        files.extend(sorted(pdir.glob("*/mcp_config.json")))
    return files


def _verify_mcp_configs_after_import(mcp_files: list[Path], log: LogFn | None = None) -> dict[str, object]:
    """Check that every configured MCP command and JS entrypoint exists, plus daemon status on Linux."""
    ok_items: list[str] = []
    broken_items: list[str] = []
    warnings: list[str] = []

    for mf in mcp_files:
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except Exception as exc:
            broken_items.append(f"{mf}: JSON 解析失败 ({exc})")
            continue
        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            continue
        for name, srv in servers.items():
            if not isinstance(srv, dict) or srv.get("disabled"):
                continue
            cmd = str(srv.get("command") or "").strip()
            args = [str(a) for a in (srv.get("args") or [])] if isinstance(srv.get("args"), list) else []
            label = f"{mf.parent.name}/{name}"
            if not cmd:
                broken_items.append(f"{label}: command 为空")
                continue
            cmd_ok = False
            if os.path.isabs(cmd) or "/" in cmd or "\\" in cmd:
                p = Path(cmd).expanduser()
                cmd_ok = p.exists() and (os.name == "nt" or os.access(p, os.X_OK))
            else:
                cmd_ok = shutil.which(cmd) is not None
            if not cmd_ok:
                broken_items.append(f"{label}: 命令不存在或不可执行 ({cmd})")
                continue
            # Check first JS/MJS entrypoint if running via node
            if Path(cmd).stem.lower() == "node" and args:
                entry = Path(args[0]).expanduser()
                if args[0].endswith((".js", ".mjs", ".cjs")) and not entry.exists():
                    broken_items.append(f"{label}: 入口脚本不存在 ({entry})")
                    continue
            if any("127.0.0.1:9222" in a for a in args) and sys.platform.startswith("linux"):
                warnings.append(f"{label}: 依赖 Chrome 调试端口 127.0.0.1:9222（Linux 无头环境默认未监听）")
            ok_items.append(label)

    daemon_procs: list[str] = []
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        try:
            r = subprocess.run(
                ["systemctl", "--user", "status", "antigravity-cli-daemon.service", "--no-pager"],
                capture_output=True, text=True, timeout=6,
            )
            if r.returncode == 0:
                in_cgroup = False
                for line in r.stdout.splitlines():
                    if "CGroup:" in line:
                        in_cgroup = True
                        continue
                    if in_cgroup and line.strip().startswith(("├", "└", "│")):
                        daemon_procs.append(line.strip())
        except Exception:
            pass

    if log:
        log(f"[MCP 自检] 正常 {len(ok_items)} 项，异常 {len(broken_items)} 项")
        for b in broken_items:
            log(f"  ✗ {b}")
        for w in warnings:
            log(f"  ! {w}")
    return {"ok": ok_items, "broken": broken_items, "warnings": warnings, "daemon_procs": daemon_procs}


def _ensure_linux_daemon_dropin(npm_prefix: str = "", log: LogFn | None = None) -> tuple[Path | None, bool]:
    """On Linux, ensure systemd user drop-in injects ~/.local/bin, npm bin, and DISPLAY=:0."""
    if not sys.platform.startswith("linux"):
        return None, False
    unit_file = Path.home() / ".config" / "systemd" / "user" / "antigravity-cli-daemon.service"
    if not unit_file.exists():
        return None, False
    dropin_dir = unit_file.parent / f"{unit_file.name}.d"
    dropin_file = dropin_dir / "env.conf"
    path_parts = [str(Path.home() / ".local" / "bin")]
    if npm_prefix:
        path_parts.append(str(Path(npm_prefix) / "bin"))
    path_parts.extend(["/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"])
    seen: list[str] = []
    for p in path_parts:
        if p and p not in seen:
            seen.append(p)
    content = (
        "[Service]\n"
        f'Environment="PATH={":".join(seen)}"\n'
        'Environment="DISPLAY=:0"\n'
    )
    if dropin_file.exists():
        try:
            if dropin_file.read_text(encoding="utf-8") == content:
                return dropin_file, False
        except OSError:
            pass
    try:
        dropin_dir.mkdir(parents=True, exist_ok=True)
        dropin_file.write_text(content, encoding="utf-8")
        if log:
            log(f"[Linux] 已写入 systemd drop-in：{dropin_file}（含 ~/.local/bin 与 DISPLAY=:0）")
        return dropin_file, True
    except OSError as exc:
        if log:
            log(f"[警告] 写入 systemd drop-in 失败：{exc}")
        return None, False


def _collect_source_plugins() -> dict[str, dict[str, object]]:
    """Collect lightweight plugin inventory (name -> {enabled, marketplace}) from local config & plugins dir."""
    cfg_path = Path.home() / ".gemini" / "config" / "config.json"
    pdir = Path.home() / ".gemini" / "config" / "plugins"
    inventory: dict[str, dict[str, object]] = {}
    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            plugins = data.get("plugins")
            if isinstance(plugins, dict):
                for name, meta in plugins.items():
                    if not isinstance(meta, dict):
                        continue
                    entry: dict[str, object] = {}
                    if isinstance(meta.get("enabled"), bool):
                        entry["enabled"] = meta["enabled"]
                    inst = meta.get("installedFrom")
                    if isinstance(inst, dict) and inst.get("marketplace"):
                        entry["marketplace"] = str(inst["marketplace"])
                    if entry:
                        inventory[name] = entry
        except Exception:
            pass
    if pdir.exists():
        for child in pdir.iterdir():
            if not child.is_dir():
                continue
            cur = inventory.setdefault(child.name, {})
            cur.setdefault("enabled", True)
            cur["installed"] = True
    return dict(sorted(inventory.items()))


def _detect_missing_plugins(source_plugins: dict[str, dict[str, object]]) -> list[dict[str, object]]:
    """Return plugins present/enabled on source but missing from target ~/.gemini/config/plugins/."""
    if not source_plugins:
        return []
    pdir = Path.home() / ".gemini" / "config" / "plugins"
    local_dirs = {p.name for p in pdir.iterdir() if p.is_dir()} if pdir.exists() else set()
    missing: list[dict[str, object]] = []
    for name, meta in sorted(source_plugins.items()):
        if not isinstance(meta, dict):
            continue
        if not meta.get("installed", False):
            continue
        if name not in local_dirs:
            missing.append({
                "name": name,
                "enabled": bool(meta.get("enabled", True)),
                "marketplace": str(meta.get("marketplace") or ""),
            })
    return missing


def _collect_plugin_enabled_states() -> dict[str, bool]:
    """Collect enabled/disabled plugin flags from ~/.gemini/config/config.json and plugins dir."""
    cfg_path = Path.home() / ".gemini" / "config" / "config.json"
    pdir = Path.home() / ".gemini" / "config" / "plugins"
    result: dict[str, bool] = {}
    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            plugins = data.get("plugins")
            if isinstance(plugins, dict):
                for name, meta in plugins.items():
                    if isinstance(meta, dict) and isinstance(meta.get("enabled"), bool):
                        result[name] = meta["enabled"]
        except Exception:
            pass
    if pdir.exists():
        for child in pdir.iterdir():
            if child.is_dir() and child.name not in result:
                result[child.name] = True
    return dict(sorted(result.items()))


def _apply_plugin_enabled_states(
    plugin_enabled: dict[str, bool],
    backup_dir: Path | None = None,
    log: LogFn | None = None,
) -> tuple[int, list[str]]:
    """Merge only plugins.<name>.enabled into ~/.gemini/config/config.json, preserving local settings."""
    if not plugin_enabled:
        return 0, []
    cfg_path = Path.home() / ".gemini" / "config" / "config.json"
    data: dict = {}
    if cfg_path.exists():
        try:
            raw = cfg_path.read_text(encoding="utf-8")
            if backup_dir is not None:
                bak_path = backup_dir / "config.json"
                bak_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cfg_path, bak_path)
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                data = parsed
        except Exception as exc:
            if log:
                log(f"[警告] 读取本机 config.json 失败，已跳过插件启停状态同步：{exc}")
            return 0, []

    plugins = data.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}
        data["plugins"] = plugins

    changed = 0
    disabled_names: list[str] = []
    for name, desired in sorted(plugin_enabled.items()):
        if not isinstance(desired, bool):
            continue
        if not desired:
            disabled_names.append(name)
        entry = plugins.get(name)
        if not isinstance(entry, dict):
            entry = {}
            plugins[name] = entry
        if entry.get("enabled") != desired:
            entry["enabled"] = desired
            changed += 1

    if changed:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if log:
        dis_note = f"（已停用：{', '.join(disabled_names)}）" if disabled_names else ""
        log(f"插件启用/停用状态已同步：更新 {changed} 项{dis_note}（保留本机权限与设备配置）")
    return changed, disabled_names


def _write_migration_checklist(
    agy_dir: Path,
    applied_extras: list[str],
    plugin_names: list[str],
    log: LogFn | None,
    external_mcp_deps: dict[str, object] | None = None,
    source_home: str = "",
    rewritten_mcp_files: list[str] | None = None,
    created_data_dirs: list[str] | None = None,
    node_env: dict[str, object] | None = None,
    daemon_dropin_updated: bool = False,
    mcp_verify: dict[str, object] | None = None,
    missing_runtimes: list[dict[str, str]] | None = None,
    present_runtimes: list[str] | None = None,
    missing_plugins: list[dict[str, object]] | None = None,
    t3_stats: dict[str, object] | None = None,
    oc_stats: dict[str, object] | None = None,
) -> tuple[Path, list[str], list[dict[str, str]]]:
    is_win = os.name == "nt"
    is_linux = sys.platform.startswith("linux")
    external_mcp_deps = external_mcp_deps or {}
    npm_packages = list(external_mcp_deps.get("npm_packages") or [])
    uv_tools = list(external_mcp_deps.get("uv_tools") or [])
    manual_bins = list(external_mcp_deps.get("manual_bins") or [])
    needs_aas = bool(external_mcp_deps.get("needs_aas_repo"))
    rewritten_mcp_files = rewritten_mcp_files or []
    created_data_dirs = created_data_dirs or []
    node_env = node_env or {}
    mcp_verify = mcp_verify or {}
    missing_plugins = missing_plugins or []
    t3_stats = t3_stats or {}
    oc_stats = oc_stats or {}
    if missing_runtimes is None or present_runtimes is None:
        missing_runtimes, present_runtimes = _check_missing_runtimes()

    platform_label = "Windows (PowerShell)" if is_win else ("Linux (Terminal)" if is_linux else "macOS (Terminal)")
    lines = [
        "# Ai Sync 换机部署检查清单",
        "",
        f"- 同步时间：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 目标平台：{platform_label}",
        f"- 已恢复附加项：{', '.join(applied_extras) if applied_extras else '无（仅核心会话数据）'}",
        f"- 本机已检测到的底层工具：{', '.join(present_runtimes) if present_runtimes else '无'}",
        "",
        "## 需要手动确认 / 执行的命令",
        "",
    ]

    manual_logs: list[str] = []
    manual_commands: list[dict[str, str]] = []

    def _add_cmd(title: str, command: str, note: str = "") -> None:
        manual_commands.append({"title": title, "command": command, "note": note})
        header = f"[{title}]" + (f"（{note}）" if note else "")
        manual_logs.append(header)
        manual_logs.append(command)

    if missing_runtimes:
        lines.append("### 0. 补装新机缺失的底层运行环境")
        if is_win:
            if not shutil.which("winget"):
                lines.append("- 未检测到 `winget`，请先在 Microsoft Store 安装 **App Installer**（应用安装程序），或到官网下载安装。")
            cmd_list = [r["win"] for r in missing_runtimes]
            refresh_path = '$env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path","User")'
            one_line = "; ".join([*cmd_list, refresh_path])
            lines.extend([
                "在 PowerShell 中执行（末尾会自动刷新当前窗口 PATH；若仍提示找不到命令，请重开终端）：",
                "```powershell",
                *cmd_list,
                refresh_path,
                "```",
                "",
            ])
            _add_cmd(f"底层环境缺失 {len(missing_runtimes)} 项", one_line, "在 PowerShell 执行，末尾已自动刷新 PATH")
        elif is_linux:
            cmd_list = [r.get("linux") or r["mac"] for r in missing_runtimes]
            one_line = " && ".join(cmd_list)
            lines.extend(["在终端中执行（Debian/Ubuntu 示例，其他发行版请改用对应包管理器，装完后**重开终端**刷新 PATH）：", "```bash", *cmd_list, "```", ""])
            _add_cmd(f"底层环境缺失 {len(missing_runtimes)} 项", one_line, "在终端执行，Debian/Ubuntu 示例，装完重开终端刷新 PATH")
        else:
            if not shutil.which("brew"):
                brew_cmd = '/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
                lines.extend(["未检测到 Homebrew，请先安装：", "```bash", brew_cmd, "```", ""])
                _add_cmd("前置 - 安装 Homebrew", brew_cmd, "在终端执行")
            cmd_list = [r["mac"] for r in missing_runtimes]
            one_line = " && ".join(cmd_list)
            lines.extend(["在终端中执行（装完后**重开终端**刷新 PATH）：", "```bash", *cmd_list, "```", ""])
            _add_cmd(f"底层环境缺失 {len(missing_runtimes)} 项", one_line, "在终端执行，装完重开终端刷新 PATH")
        lines.append("- 若为全新裸机，请先安装上述底层工具后再执行下面步骤。")
        lines.append("")

    if "plugins" in applied_extras:
        lines.append("### 1. 核对已同步插件")
        if plugin_names:
            lines.append(f"本次已直接复制 {len(plugin_names)} 个插件目录到 `{Path.home() / '.gemini' / 'config' / 'plugins'}` 并同步了启用/停用状态：{', '.join(plugin_names)}")
        lines.append("- **无需**再执行 `agy plugin install`（目录已到位，直接重启 Antigravity 即可生效）。")
        lines.extend(["重启后如需核对，可执行：", "```powershell" if is_win else "```bash", "agy plugin list", "```", ""])
        _add_cmd("核对已同步插件（可选）", "agy plugin list", "插件目录与启用状态已直接同步，无需 install")

    if missing_plugins:
        lines.append("### 1b. 补装新机缺失的插件（未随本次同步复制）")
        enabled_missing = [p for p in missing_plugins if p.get("enabled", True)]
        disabled_missing = [p for p in missing_plugins if not p.get("enabled", True)]
        mkt_cmds: list[str] = []
        local_only: list[str] = []
        for p in enabled_missing:
            pname = str(p["name"])
            mkt = str(p.get("marketplace") or "")
            if mkt:
                mkt_cmds.append(f"agy plugin install {pname}@{mkt}")
            else:
                local_only.append(pname)
        if mkt_cmds:
            sep = "; " if is_win else " && "
            lines.extend([
                "以下为有市场来源的缺失插件（如当前 `agy` 版本提示需本地目录，请在 Plugins Manager 安装，或勾选「插件目录+清单」重新同步）：",
                "```powershell" if is_win else "```bash",
                *mkt_cmds,
                "```",
                "",
            ])
            _add_cmd("缺失插件 - 市场安装", sep.join(mkt_cmds), "如提示需本地目录，请在 Plugins Manager 安装")
        if local_only:
            lines.append(
                f"- 以下为本地/第三方插件（未复制过来，请在同步工具勾选「插件目录+清单」重新同步后执行 `agy plugin install <目录>`）：{', '.join(local_only)}"
            )
            lines.append("")
            manual_logs.append(f"[缺失插件 - 需勾选插件目录重传] {', '.join(local_only)}")
        if disabled_missing:
            lines.append(
                f"- 以下插件在源端已停用（可按需跳过）：{', '.join(str(p['name']) for p in disabled_missing)}"
            )
            lines.append("")

    if "mcp" in applied_extras or "mcp_global" in applied_extras or npm_packages or uv_tools or manual_bins or needs_aas or rewritten_mcp_files:
        lines.append("### 2. 检查 MCP 配置与补装外部依赖")
        if "mcp" in applied_extras:
            lines.append(f"- 已写入：`{Path.home() / '.gemini' / 'antigravity' / 'mcp_config.json'}`")
        if "mcp_global" in applied_extras:
            lines.append(f"- 已写入：`{Path.home() / '.gemini' / 'config' / 'mcp_config.json'}`")
        if rewritten_mcp_files:
            lines.append(
                f"- 已结构化重写 {len(rewritten_mcp_files)} 个 `mcp_config.json`（处理跨平台路径、`cmd /c`、`node.exe`、`.exe/.cmd` 及插件内配置）。"
            )
            manual_logs.append(
                f"[路径已结构化重写] 共 {len(rewritten_mcp_files)} 个 mcp_config.json（含插件内配置）已适配当前平台"
            )
        if created_data_dirs:
            lines.append(f"- 已自动创建 MCP 运行时数据目录：{', '.join(created_data_dirs)}")
            manual_logs.append(f"[目录已创建] {', '.join(created_data_dirs)}")

        # Node.js >= 24 and npm >= 12 checks (Linux/POSIX)
        node_major = int(node_env.get("node_major") or 0)
        node_ver = str(node_env.get("node_ver") or "")
        npm_major = int(node_env.get("npm_major") or 0)
        npm_ver = str(node_env.get("npm_ver") or "")
        if is_linux and (0 < node_major < 24):
            ns_cmd = (
                "curl -fsSL https://deb.nodesource.com/setup_24.x | sudo -E bash - && "
                "DEBIAN_FRONTEND=noninteractive sudo apt-get install -y nodejs </dev/null"
            )
            lines.extend([
                f"- **警告**：当前 Node.js 为 `{node_ver}`（低于 v24）。`context-mode`、`@modelcontextprotocol/server-memory`、`@modelcontextprotocol/server-sequential-thinking` 最新版要求 `node >= 24`，在 Node 22 下 `npm install -g` 会静默降级到旧版 1.0.x。",
                "```bash",
                ns_cmd,
                "```",
                "",
            ])
            _add_cmd("升级 Node.js 至 24.x（避免 MCP 静默降级）", ns_cmd, f"当前 {node_ver} < v24")
        if npm_major >= 12:
            lines.append(
                f"- **警告**：当前 npm 为 `{npm_ver}`（>= 12），默认启用 `allowScripts` 拦截；安装 `context-mode`、`better-sqlite3`、`node-pty`、`@github/keytar`、`frida` 时请留意是否需要 `--allow-scripts`。"
            )
            manual_logs.append(f"[警告] 当前 npm {npm_ver} >= 12，若安装原生模块被脚本拦截请加 --allow-scripts。")

        if npm_packages:
            npm_cmd = "npm install -g " + " ".join(npm_packages)
            lines.extend(["补装 MCP 依赖的全局 npm 包（需先确保 Node.js >= 24）：", "```powershell" if is_win else "```bash", npm_cmd, "```", ""])
            _add_cmd("MCP npm 依赖", npm_cmd, "需先确保 Node.js >= 24")
        if uv_tools:
            for ut in uv_tools:
                uv_cmd = f"uv tool install {ut}"
                lines.extend([f"补装 Python MCP 工具 `{ut}`（需先装 uv）：", "```powershell" if is_win else "```bash", uv_cmd, "```", ""])
                _add_cmd(f"uv MCP 工具（{ut}）", uv_cmd, "需先安装 uv")
        if manual_bins:
            lines.append("以下 MCP 依赖独立可执行程序，请确认在新机安装（Linux 支持 x86_64/arm64）：")
            for mb in manual_bins:
                lines.append(f"- {mb}")
            lines.append("")
            manual_logs.append("[手动安装 - 独立程序] " + "；".join(manual_bins))
        if needs_aas:
            if is_win:
                aas_cmd = (
                    'New-Item -ItemType Directory -Force -Path "$env:USERPROFILE\\.aas","$env:USERPROFILE\\.cache\\aas" | Out-Null; '
                    'git -c core.autocrlf=false -c core.eol=lf clone --config core.autocrlf=false --config core.eol=lf --depth 1 '
                    'https://github.com/sickn33/agentic-awesome-skills.git "$env:USERPROFILE\\.aas\\agentic-awesome-skills"; '
                    'Push-Location "$env:USERPROFILE\\.aas\\agentic-awesome-skills"; npm ci --omit=dev; Pop-Location'
                )
                lines.extend(["补装 `aas-core` 仓库并安装依赖（需先装 Git + Node，强制 LF）：", "```powershell", aas_cmd, "```", ""])
            else:
                aas_cmd = (
                    'mkdir -p ~/.aas ~/.cache/aas && '
                    'git -c core.autocrlf=false -c core.eol=lf clone --config core.autocrlf=false --config core.eol=lf --depth 1 '
                    'https://github.com/sickn33/agentic-awesome-skills.git ~/.aas/agentic-awesome-skills && '
                    'cd ~/.aas/agentic-awesome-skills && npm ci --omit=dev'
                )
                lines.extend(["补装 `aas-core` 仓库并安装依赖（需先装 Git + Node，强制 LF）：", "```bash", aas_cmd, "```", ""])
            _add_cmd("aas-core 仓库与依赖", aas_cmd, "克隆后自动执行 npm ci --omit=dev")
        if is_linux and daemon_dropin_updated:
            reload_cmd = "systemctl --user daemon-reload && systemctl --user restart antigravity-cli-daemon.service"
            lines.extend([
                "已更新 `antigravity-cli-daemon.service.d/env.conf`（注入 `~/.local/bin` 与 `DISPLAY=:0`），请重载并重启 daemon：",
                "```bash",
                reload_cmd,
                "```",
                "",
            ])
            _add_cmd("重载并重启 Antigravity daemon", reload_cmd, "使 PATH 和 DISPLAY=:0 drop-in 生效")
        if source_home and ((re.match(r"^[A-Za-z]:", source_home) is not None) != is_win):
            lines.append("- 已执行跨平台结构化重写；如有未识别的第三方命令，请按下方自检结果核对。")
        elif not rewritten_mcp_files and ("mcp" in applied_extras or "mcp_global" in applied_extras):
            lines.append("- 若本机用户目录与源机器不同，请核对 `mcp_config.json` 中的绝对路径。")
        lines.append("")

    broken_mcps = list(mcp_verify.get("broken") or [])
    warn_mcps = list(mcp_verify.get("warnings") or [])
    ok_mcps = list(mcp_verify.get("ok") or [])
    if ok_mcps or broken_mcps or warn_mcps:
        lines.append("### 2b. 导入后 MCP 自检结果")
        lines.append(f"- 正常：{len(ok_mcps)} 项  |  异常：{len(broken_mcps)} 项")
        for b in broken_mcps:
            lines.append(f"- ✗ {b}")
        for w in warn_mcps:
            lines.append(f"- ! {w}")
        lines.append("")

    if is_linux:
        lines.extend([
            "### 3a. Linux 常用工具与避坑提示（按需）",
            "- 常见辅助工具：`fd-find`（软链 `fd`）、`bat`（软链 `bat`）、`fzf`、`socat`、`net-tools`、`zip`、`tree`、`btop`、`python3-pip`、`xclip`、`xdotool`、`lsof`、`httpie`。",
            "- Ubuntu 24.04 自带 `gh` 与 `yq` 版本偏旧，如需新版建议从官方源 / GitHub Releases 安装。",
            "- 脚本化执行 `apt-get install`（尤其 `iperf3`/`tshark`/`wireshark-common`）务必加 `DEBIAN_FRONTEND=noninteractive ... </dev/null` 并预置 `debconf-set-selections`。",
            "- `chrome-devtools` 默认带 `--browserUrl=http://127.0.0.1:9222`，Linux 无头环境默认未监听 9222。",
            "",
        ])

    if t3_stats.get("restored"):
        lines.extend([
            "### 3b. T3 Code 数据恢复确认",
            f"- 目标目录：`{t3_stats.get('t3_dir', '')}`",
            f"- 已恢复项目/线程：{t3_stats.get('projects', 0)} 个项目，{t3_stats.get('threads', 0)} 个线程，附加文件 {t3_stats.get('files', 0)} 个",
            "",
        ])
        if is_linux and (Path.home() / ".config" / "systemd" / "user" / "t3code.service").exists():
            t3_restart = "systemctl --user restart t3code.service"
            lines.extend(["请重启 T3 Code 服务以加载恢复的数据：", "```bash", t3_restart, "```", ""])
            _add_cmd("重启 T3 Code 服务", t3_restart, "Linux systemd 用户服务")
        elif not shutil.which("t3"):
            manual_logs.append("[T3 Code] 新机尚未检测到 `t3` 命令，恢复的 `~/.t3` 数据将在安装并启动 T3 Code 后自动生效。")

    if oc_stats.get("restored"):
        lines.extend([
            "### 3c. OpenCode 配置、模型密钥与会话恢复确认",
            f"- 配置目录：`{oc_stats.get('config_dir', '')}`",
            f"- 数据目录：`{oc_stats.get('data_dir', '')}`",
            f"- 已恢复会话：{oc_stats.get('sessions', 0)} 个，模型密钥/凭据：{oc_stats.get('keys', 0)} 组，文件：{oc_stats.get('files', 0)} 个",
        ])
        env_names = list(oc_stats.get("env_var_names") or [])
        if env_names:
            lines.append(f"- 已随 `.env` 同步引用环境变量：`{', '.join(env_names)}`（位于 `{oc_stats.get('config_dir', '')}/.env`）")
        lines.append("")
        if shutil.which("opencode"):
            lines.extend(["重启 OpenCode 后可运行以下命令验证模型与配置：", "```powershell" if is_win else "```bash", "opencode models", "```", ""])
            _add_cmd("验证 OpenCode 模型与密钥", "opencode models", "核对同步后的模型配置与 API Key")
        else:
            manual_logs.append("[OpenCode] 新机尚未检测到 `opencode` 命令，安装后会自动读取恢复的配置与模型密钥。")

    if "ssh" in applied_extras:
        lines.extend([
            "### 3. 验证 SSH 密钥",
            "- 已恢复 `~/.ssh/`（非 Windows 系统已尝试设置目录 700、私钥 600 权限）。",
            "- 可在终端测试：`ssh -T git@github.com`",
            "",
        ])
        _add_cmd("验证 SSH 密钥", "ssh -T git@github.com", "可选")

    lines.extend([
        "### 4. 重新登录云端授权（如需）",
        "- 在 Antigravity Plugins Manager 中确认 `gdrive`、`github`、`mcp-gemini-app` 等插件账号登录状态。",
        "- 如使用 `gh`、`codex`、`t3` 等 CLI，请在目标机重新执行登录（如 `gh auth login`）。",
        "- 重启 Antigravity / T3 Code 以加载同步后的全部会话、标题、置顶、分组与规则。",
        "",
    ])
    manual_logs.append("[手动确认] 重启 Antigravity / T3 Code；mcp-gemini-app / codex / gh / gdrive / t3 需按需重新登录。")

    agy_dir.mkdir(parents=True, exist_ok=True)
    out_path = agy_dir / "migration-checklist.md"
    out_path.write_text("\n".join(lines), encoding="utf-8")
    if log:
        log("---- 需手动确认 / 执行的命令（每行命令可直接复制）----")
        for m in manual_logs:
            log(m)
        log("----------------------------------------------------")
        log(f"已生成换机部署清单：{out_path}")
    return out_path, manual_logs, manual_commands


def load_config() -> dict:
    for cfg_path in (CONFIG_PATH, LEGACY_CONFIG_PATH):
        try:
            if cfg_path.exists():
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if cfg_path == LEGACY_CONFIG_PATH and isinstance(data, dict):
                    # Do not carry over legacy agy_dir so users aren't pinned to antigravity-cli on App installs.
                    data.pop("agy_dir", None)
                return data
        except Exception:
            pass
    return {}


def default_machine_name(t3_dir: Path | None = None) -> str:
    """Prefer explicit T3 environmentName if present, otherwise OS hostname."""
    td = t3_dir or default_t3_dir()
    settings_path = td / "userdata" / "settings.json"
    if settings_path.exists():
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
            env_name = str(data.get("environmentName") or "").strip()
            if env_name:
                return env_name
        except Exception:
            pass
    return socket.gethostname()


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def detect_antigravity_dirs() -> list[Path]:
    """Auto-discover local Antigravity data directories."""
    candidates: list[Path] = []
    home = Path.home()
    for p in (
        home / ".gemini" / "antigravity",
        home / ".gemini" / "antigravity-ide",
        home / ".gemini" / "antigravity-cli",
    ):
        if p.exists():
            candidates.append(p)

    # Also check sibling folders under ~/.gemini containing conversation_summaries.db or conversations/
    gemini_root = home / ".gemini"
    if gemini_root.exists():
        for child in gemini_root.iterdir():
            if not child.is_dir() or child in candidates:
                continue
            if (child / SUMMARIES_DB).exists() or (child / CONVS_DIR).exists():
                candidates.append(child)

    # Prioritize dirs that actually have conversations or summaries DB
    def score(path: Path) -> int:
        s = 0
        if (path / SUMMARIES_DB).exists():
            s += 10
        if (path / CONVS_DIR).exists():
            s += 5
        if (path / "annotations").exists():
            s += 3
        if path.name == "antigravity":
            s += 2
        return s

    candidates.sort(key=score, reverse=True)
    return candidates


def default_antigravity_dir() -> Path:
    """Return existing best Antigravity dir, or sensible default for this machine."""
    dirs = detect_antigravity_dirs()
    if dirs:
        return dirs[0]
    home = Path.home()
    if shutil.which("agy") or (home / ".local" / "bin" / "agy").exists():
        return home / ".gemini" / "antigravity-cli"
    return home / ".gemini" / "antigravity"


def detect_t3_dirs() -> list[Path]:
    """Auto-discover local T3 Code data directories across Windows, macOS, and Linux (x64/ARM64)."""
    home = Path.home()
    raw_candidates: list[Path] = []
    env_home = os.environ.get("T3CODE_HOME", "").strip()
    if env_home:
        raw_candidates.append(Path(env_home).expanduser())
    raw_candidates.append(home / ".t3")
    if (home / ".t3" / "dev" / "userdata").exists():
        raw_candidates.append(home / ".t3" / "dev")

    desktop_fallbacks: list[Path] = []
    if os.name == "nt":
        for env_key in ("APPDATA", "LOCALAPPDATA"):
            base = os.environ.get(env_key, "").strip()
            if base:
                desktop_fallbacks.append(Path(base) / "T3 Code")
    elif sys.platform == "darwin":
        desktop_fallbacks.append(home / "Library" / "Application Support" / "T3 Code")
    else:
        desktop_fallbacks.append(home / ".config" / "T3 Code")
    for fb in desktop_fallbacks:
        if (fb / T3_DB_REL).exists():
            raw_candidates.append(fb)

    seen: set[str] = set()
    candidates: list[Path] = []
    for p in raw_candidates:
        if not p.exists():
            continue
        key = os.path.normcase(str(p.resolve(strict=False)))
        if key not in seen:
            seen.add(key)
            candidates.append(p)

    def score(path: Path) -> int:
        s = 0
        if (path / T3_DB_REL).exists():
            s += 10
        if (path / "userdata" / "settings.json").exists():
            s += 5
        if (path / "userdata" / "providers").exists():
            s += 3
        if (path / "service.env").exists():
            s += 2
        if path.name == ".t3":
            s += 1
        return s

    candidates.sort(key=score, reverse=True)
    return candidates


def default_t3_dir() -> Path:
    dirs = detect_t3_dirs()
    if dirs:
        return dirs[0]
    env_home = os.environ.get("T3CODE_HOME", "").strip()
    return Path(env_home).expanduser() if env_home else (Path.home() / ".t3")


def detect_opencode_config_dirs() -> list[Path]:
    """Auto-discover OpenCode config directories (~/.config/opencode across Windows/macOS/Linux)."""
    home = Path.home()
    raw: list[Path] = []
    for env_key in ("OPENCODE_CONFIG_DIR",):
        v = os.environ.get(env_key, "").strip()
        if v:
            raw.append(Path(v).expanduser())
    cfg_file_env = os.environ.get("OPENCODE_CONFIG", "").strip()
    if cfg_file_env:
        raw.append(Path(cfg_file_env).expanduser().parent)
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_cfg:
        raw.append(Path(xdg_cfg).expanduser() / "opencode")
    raw.append(home / ".config" / "opencode")
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            raw.append(Path(appdata) / "opencode")

    seen: set[str] = set()
    out: list[Path] = []
    for p in raw:
        if not p.exists():
            continue
        key = os.path.normcase(str(p.resolve(strict=False)))
        if key not in seen:
            seen.add(key)
            out.append(p)
    out.sort(
        key=lambda p: (
            (10 if (p / "opencode.json").exists() or (p / "opencode.jsonc").exists() else 0)
            + (3 if (p / "service.json").exists() else 0)
        ),
        reverse=True,
    )
    return out


def default_opencode_config_dir() -> Path:
    dirs = detect_opencode_config_dirs()
    if dirs:
        return dirs[0]
    env_dir = os.environ.get("OPENCODE_CONFIG_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    return (Path(xdg_cfg).expanduser() / "opencode") if xdg_cfg else (Path.home() / ".config" / "opencode")


def detect_opencode_data_dirs() -> list[Path]:
    """Auto-discover OpenCode data directories (~/.local/share/opencode across Windows/macOS/Linux)."""
    home = Path.home()
    raw: list[Path] = []
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        raw.append(Path(xdg_data).expanduser() / "opencode")
    raw.append(home / ".local" / "share" / "opencode")
    if os.name == "nt":
        for env_key in ("LOCALAPPDATA", "APPDATA"):
            base = os.environ.get(env_key, "").strip()
            if base:
                raw.append(Path(base) / "opencode")

    seen: set[str] = set()
    out: list[Path] = []
    for p in raw:
        if not p.exists():
            continue
        key = os.path.normcase(str(p.resolve(strict=False)))
        if key not in seen:
            seen.add(key)
            out.append(p)
    out.sort(
        key=lambda p: (
            (10 if (p / OPENCODE_DB_NAME).exists() else 0)
            + (5 if (p / "auth.json").exists() else 0)
            + (2 if (p / "imported-skills").exists() or (p / "storage").exists() else 0)
        ),
        reverse=True,
    )
    return out


def default_opencode_data_dir() -> Path:
    dirs = detect_opencode_data_dirs()
    if dirs:
        return dirs[0]
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    return (Path(xdg_data).expanduser() / "opencode") if xdg_data else (Path.home() / ".local" / "share" / "opencode")


def default_opencode_state_dir() -> Path:
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    return (Path(xdg_state).expanduser() / "opencode") if xdg_state else (Path.home() / ".local" / "state" / "opencode")


def detect_opencode_desktop_dirs() -> list[Path]:
    """Locate OpenCode Desktop app settings directories (contains opencode.sqlite)."""
    home = Path.home()
    raw: list[Path] = []
    if sys.platform == "darwin":
        app_sup = home / "Library" / "Application Support"
        raw.extend([app_sup / "rune-opencode.stable", app_sup / "ai.opencode.desktop"])
    elif os.name == "nt":
        for env_key in ("LOCALAPPDATA", "APPDATA"):
            base = os.environ.get(env_key, "").strip()
            if base:
                bp = Path(base)
                raw.extend([bp / "rune-opencode.stable", bp / "ai.opencode.desktop"])
    else:
        xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
        base = Path(xdg_data).expanduser() if xdg_data else (home / ".local" / "share")
        raw.extend([base / "rune-opencode.stable", base / "ai.opencode.desktop"])

    seen: set[str] = set()
    out: list[Path] = []
    for p in raw:
        if not p.exists():
            continue
        key = os.path.normcase(str(p.resolve(strict=False)))
        if key not in seen:
            seen.add(key)
            out.append(p)
    out.sort(key=lambda p: (1 if (p / "opencode.sqlite").exists() else 0), reverse=True)
    return out


def default_opencode_desktop_dir() -> Path:
    dirs = detect_opencode_desktop_dirs()
    if dirs:
        return dirs[0]
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "rune-opencode.stable"
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip() or os.environ.get("APPDATA", "").strip()
        return (Path(base) / "rune-opencode.stable") if base else (home / "AppData" / "Local" / "rune-opencode.stable")
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    return (Path(xdg_data).expanduser() if xdg_data else (home / ".local" / "share")) / "rune-opencode.stable"


def _classify_ipv4(ip: str, tailscale_ips: list[str], lan_ips: list[str]) -> None:
    if not re.match(r"^\d+\.\d+\.\d+\.\d+$", ip):
        return
    if ip.startswith(("127.", "169.254.", "0.")):
        return
    parts = [int(x) for x in ip.split(".")]
    if parts[0] == 100 and 64 <= parts[1] <= 127:
        if ip not in tailscale_ips:
            tailscale_ips.append(ip)
    elif ip not in lan_ips:
        lan_ips.append(ip)


def get_local_ips() -> dict[str, list[str]]:
    """Return Tailscale IPs (100.64.0.0/10) and LAN IPv4 addresses across Windows/macOS/Linux(ARM)."""
    tailscale_ips: list[str] = []
    lan_ips: list[str] = []
    cflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    ts_bin = shutil.which("tailscale")
    if ts_bin:
        try:
            res = subprocess.run([ts_bin, "ip", "-4"], capture_output=True, text=True, timeout=3, creationflags=cflags)
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    _classify_ipv4(line.strip(), tailscale_ips, lan_ips)
        except Exception:
            pass

    iface_scanned = False
    if sys.platform.startswith("linux") and shutil.which("ip"):
        iface_scanned = True
        try:
            res = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True, timeout=3)
            if res.returncode == 0:
                for m in re.finditer(r"\binet\s+(\d+\.\d+\.\d+\.\d+)/", res.stdout):
                    _classify_ipv4(m.group(1), tailscale_ips, lan_ips)
        except Exception:
            pass
    elif sys.platform == "darwin" and shutil.which("ifconfig"):
        iface_scanned = True
        try:
            res = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=3)
            if res.returncode == 0:
                for m in re.finditer(r"\binet\s+(\d+\.\d+\.\d+\.\d+)\b", res.stdout):
                    _classify_ipv4(m.group(1), tailscale_ips, lan_ips)
        except Exception:
            pass

    for probe_host in ("8.8.8.8", "10.0.0.1", "192.168.1.1"):
        try:
            with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as sock:
                sock.settimeout(1.0)
                sock.connect((probe_host, 80))
                _classify_ipv4(sock.getsockname()[0], tailscale_ips, lan_ips)
        except Exception:
            pass

    # Avoid macOS/Linux mDNS .local DNS stalls in getaddrinfo when interface scan already ran
    if os.name == "nt" or (not iface_scanned and not lan_ips and not tailscale_ips):
        try:
            hostname = socket.gethostname()
            for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
                _classify_ipv4(info[4][0], tailscale_ips, lan_ips)
        except Exception:
            pass

    return {"tailscale": tailscale_ips, "lan": lan_ips}


def parse_pbtxt_title(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'title:"((?:\\.|[^"\\])*)"', text)
        return m.group(1) if m else ""
    except OSError:
        return ""


def inspect_agy_dir(agy_dir: Path) -> dict:
    """Summarize conversations, annotations, titles, and size for a directory."""
    if not agy_dir.exists():
        return {"exists": False, "path": str(agy_dir), "conversations": 0, "annotations": 0, "size_mb": 0.0, "titles": []}

    conv_dir = agy_dir / CONVS_DIR
    ann_dir = agy_dir / "annotations"
    convs = [p for p in conv_dir.glob("*.db")] if conv_dir.exists() else []
    anns = [p for p in ann_dir.glob("*.pbtxt")] if ann_dir.exists() else []

    titles: list[str] = []
    for a in sorted(anns, key=lambda p: p.stat().st_mtime, reverse=True):
        t = parse_pbtxt_title(a)
        if t and t not in titles:
            titles.append(t)

    if not titles and (agy_dir / SUMMARIES_DB).exists():
        try:
            with contextlib.closing(
                sqlite3.connect(f"file:{(agy_dir / SUMMARIES_DB).as_posix()}?mode=ro", uri=True, timeout=5)
            ) as con:
                for (t,) in con.execute(
                    "SELECT title FROM conversation_summaries WHERE title != '' ORDER BY last_modified_time DESC LIMIT 20"
                ):
                    if t and t not in titles:
                        titles.append(t)
        except Exception:
            pass

    total_bytes = 0
    sum_db = agy_dir / SUMMARIES_DB
    if sum_db.exists():
        total_bytes += sum_db.stat().st_size
    for sub in (CONVS_DIR, *SYNC_DIRS):
        sd = agy_dir / sub
        if not sd.exists():
            continue
        for root, _, files in os.walk(sd):
            for fn in files:
                try:
                    total_bytes += (Path(root) / fn).stat().st_size
                except OSError:
                    pass

    cls = _classify_conversations(agy_dir)

    return {
        "exists": True,
        "path": str(agy_dir),
        "conversations": len(cls["top_ids"]),
        "active_subagents": len(cls["active_subagent_ids"]),
        "annotations": len(anns),
        "size_mb": round(total_bytes / (1024 * 1024), 2),
        "titles": titles[:15],
    }


def sqlite_online_backup(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    src_uri = f"file:{src.as_posix()}?mode=ro"
    try:
        import time as _time

        t_start = _time.monotonic()

        def _guard(_status: int, _remaining: int, _total: int) -> int:
            if _time.monotonic() - t_start > 5.0:
                return 0
            return 1

        with contextlib.closing(sqlite3.connect(src_uri, uri=True, timeout=1.5)) as s_con:
            # Probe read access first so exclusive-locked DBs don't spin inside backup()
            s_con.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
            with contextlib.closing(sqlite3.connect(dst, timeout=5.0)) as d_con:
                s_con.backup(d_con, pages=256, progress=_guard)
        return
    except (sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
        low = str(exc).lower()
        if not any(tok in low for tok in ("locked", "busy", "interrupt")):
            raise
    if dst.exists():
        dst.unlink()
    imm_uri = f"file:{src.as_posix()}?immutable=1"
    with contextlib.closing(sqlite3.connect(imm_uri, uri=True, timeout=2.0)) as s_con:
        with contextlib.closing(sqlite3.connect(dst, timeout=5.0)) as d_con:
            s_con.backup(d_con)


def _t3_copy_rel_file(src: Path, dst: Path) -> None:
    if src.suffix in (".db", ".sqlite"):
        sqlite_online_backup(src, dst)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    try:
        st = src.stat()
        os.utime(dst, (st.st_atime, st.st_mtime))
    except OSError:
        pass


def _should_skip_t3_entry(rel_parts: tuple[str, ...], name: str, is_dir: bool) -> bool:
    if is_dir:
        return name in T3_SKIP_DIRS
    if name.endswith((".db-wal", ".db-shm", ".db-journal", ".sqlite-wal", ".sqlite-shm", ".sqlite-journal")):
        return True
    if len(rel_parts) >= 2 and rel_parts[0] == "userdata" and rel_parts[1] == "secrets":
        if name.startswith(T3_EPHEMERAL_SECRET_PREFIXES):
            return True
    return False


def _query_t3_counts(db_path: Path) -> tuple[int, int, int, list[str]]:
    projects = 0
    threads = 0
    messages = 0
    titles: list[str] = []
    if not db_path.exists():
        return projects, threads, messages, titles
    try:
        with contextlib.closing(
            sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)
        ) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "projection_projects" in tables:
                projects = con.execute("SELECT COUNT(*) FROM projection_projects WHERE deleted_at IS NULL").fetchone()[0]
            if "orchestration_v2_projection_threads" in tables:
                threads = con.execute(
                    "SELECT COUNT(*) FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL"
                ).fetchone()[0]
                for (t,) in con.execute(
                    "SELECT title FROM orchestration_v2_projection_threads "
                    "WHERE deleted_at IS NULL AND title != '' AND title != 'Deleted thread' "
                    "ORDER BY updated_at DESC LIMIT 15"
                ):
                    if t and t not in titles:
                        titles.append(t)
            elif "projection_threads" in tables:
                threads = con.execute("SELECT COUNT(*) FROM projection_threads WHERE deleted_at IS NULL").fetchone()[0]
                for (t,) in con.execute(
                    "SELECT title FROM projection_threads "
                    "WHERE deleted_at IS NULL AND title != '' ORDER BY updated_at DESC LIMIT 15"
                ):
                    if t and t not in titles:
                        titles.append(t)
            if "orchestration_v2_projection_messages" in tables:
                messages = con.execute("SELECT COUNT(*) FROM orchestration_v2_projection_messages").fetchone()[0]
            elif "projection_thread_messages" in tables:
                messages = con.execute("SELECT COUNT(*) FROM projection_thread_messages").fetchone()[0]
    except Exception:
        pass
    return projects, threads, messages, titles


def inspect_t3_dir(t3_dir: Path | None) -> dict:
    """Summarize T3 Code projects, threads, messages, and user-data payload size (excluding runtime/tools/logs)."""
    if t3_dir is None or not t3_dir.exists():
        return {
            "exists": False,
            "path": str(t3_dir or ""),
            "projects": 0,
            "threads": 0,
            "messages": 0,
            "attachments": 0,
            "size_mb": 0.0,
            "titles": [],
            "has_service_env": False,
        }

    db_path = t3_dir / T3_DB_REL
    projects, threads, messages, titles = _query_t3_counts(db_path)

    total_bytes = 0
    for sf in (str(T3_DB_REL), *T3_SINGLE_FILES):
        p = t3_dir / sf
        if p.exists() and p.is_file():
            try:
                total_bytes += p.stat().st_size
            except OSError:
                pass
    if db_path.exists():
        for suffix in ("-wal", "-shm"):
            side = db_path.with_name(db_path.name + suffix)
            if side.exists():
                try:
                    total_bytes += side.stat().st_size
                except OSError:
                    pass

    att_dir = t3_dir / "userdata" / "attachments"
    attachments = sum(1 for p in att_dir.iterdir() if p.is_file()) if att_dir.exists() else 0

    for rel_dir in T3_USER_DIRS:
        sd = t3_dir / rel_dir
        if not sd.exists():
            continue
        for root, dirs, files in os.walk(sd):
            rel_root = Path(root).relative_to(t3_dir)
            dirs[:] = [
                d for d in dirs
                if not _is_link_or_junction(Path(root) / d) and not _should_skip_t3_entry(rel_root.parts, d, True)
            ]
            for fn in files:
                fp = Path(root) / fn
                if _is_link_or_junction(fp) or _should_skip_t3_entry(rel_root.parts, fn, False):
                    continue
                try:
                    total_bytes += fp.stat().st_size
                except OSError:
                    pass

    return {
        "exists": True,
        "path": str(t3_dir),
        "projects": projects,
        "threads": threads,
        "messages": messages,
        "attachments": attachments,
        "size_mb": round(total_bytes / (1024 * 1024), 2),
        "titles": titles,
        "has_service_env": (t3_dir / "service.env").exists(),
    }


def is_t3_running() -> list[str]:
    if os.name == "nt":
        res = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        hits = []
        for line in res.stdout.splitlines():
            low = line.lower()
            if '"t3.exe"' in low or '"t3 code' in low:
                hits.append(line.split(",")[0].strip('"'))
        return sorted(set(hits))
    if sys.platform == "darwin" or sys.platform.startswith("linux"):
        hits = []
        for pattern in ("t3 __service-launcher", "t3 serve", "T3 Code"):
            flags = ["-fl", pattern] if sys.platform == "darwin" else ["-afl", pattern]
            res = subprocess.run(["pgrep", *flags], capture_output=True, text=True, errors="replace")
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    low = line.lower()
                    if "aisync" not in low and "ai-sync" not in low and "pgrep" not in low:
                        hits.append("t3")
                        break
        return sorted(set(hits))
    return []


def _stop_posix_patterns(patterns: tuple[str, ...], skip_tokens: tuple[str, ...] = ()) -> list[str]:
    import signal
    import time

    my_pid = os.getpid()
    stopped: list[str] = []
    skip_all = ("aisync", "ai-sync", "pgrep", *skip_tokens)

    def _find() -> list[tuple[int, str]]:
        found: dict[int, str] = {}
        for pattern in patterns:
            flags = ["-fl", pattern] if sys.platform == "darwin" else ["-afl", pattern]
            res = subprocess.run(["pgrep", *flags], capture_output=True, text=True, errors="replace")
            if res.returncode != 0:
                continue
            for line in res.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) != 2:
                    continue
                try:
                    pid = int(parts[0])
                except ValueError:
                    continue
                if pid == my_pid:
                    continue
                low = parts[1].lower()
                if any(tok in low for tok in skip_all):
                    continue
                found[pid] = pattern
        return sorted(found.items())

    for _ in range(10):
        pids = _find()
        if not pids:
            break
        for pid, pat in pids:
            try:
                os.kill(pid, signal.SIGTERM)
                stopped.append(pat)
            except OSError:
                pass
        time.sleep(0.4)
    for pid, pat in _find():
        try:
            os.kill(pid, signal.SIGKILL)
            stopped.append(pat)
        except OSError:
            pass
    return sorted(set(stopped))


def stop_t3(log: LogFn | None = None) -> str:
    """Stop running T3 Code service / desktop app cleanly."""
    if os.name == "nt":
        stopped = []
        for img in ("T3 Code.exe", "t3.exe"):
            r = subprocess.run(
                ["taskkill", "/IM", img, "/T", "/F"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if r.returncode == 0:
                stopped.append(img)
        msg = f"已停止 T3 Code（{', '.join(stopped)}）" if stopped else "未发现运行中的 T3 Code"
        if log:
            log(msg)
        return msg

    actions: list[str] = []
    unit = Path.home() / ".config" / "systemd" / "user" / "t3code.service"
    if sys.platform.startswith("linux") and unit.exists() and shutil.which("systemctl"):
        r = subprocess.run(["systemctl", "--user", "stop", "t3code.service"], capture_output=True, text=True, timeout=20)
        if r.returncode == 0:
            actions.append("t3code.service")
    t3_bin = shutil.which("t3")
    if t3_bin and not actions:
        try:
            r = subprocess.run([t3_bin, "service", "stop"], capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                actions.append("t3 service")
        except Exception:
            pass
    actions.extend(_stop_posix_patterns(("t3 __service-launcher", "t3 serve", "T3 Code")))
    msg = f"已停止 T3 Code（{', '.join(sorted(set(actions)))}）" if actions else "T3 Code 当前未在运行"
    if log:
        log(msg)
    return msg


def start_t3(log: LogFn | None = None) -> str:
    """Start T3 Code service / desktop app."""
    t3_bin = shutil.which("t3") or (str(Path.home() / ".local" / "bin" / "t3") if os.name != "nt" else "")
    if os.name == "nt":
        if t3_bin and Path(t3_bin).exists():
            subprocess.Popen([t3_bin, "up", "--yes"], creationflags=subprocess.CREATE_NO_WINDOW)
            msg = f"已通过 `t3 up --yes` 重新拉起 T3 Code 服务：{t3_bin}"
            if log:
                log(msg)
            return msg
        raise RuntimeError("未找到 t3 命令，请手动重新打开 T3 Code。")
    unit = Path.home() / ".config" / "systemd" / "user" / "t3code.service"
    if sys.platform.startswith("linux") and unit.exists() and shutil.which("systemctl"):
        r = subprocess.run(["systemctl", "--user", "start", "t3code.service"], capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            msg = "已重新拉起 t3code.service"
            if log:
                log(msg)
            return msg
    if t3_bin and Path(t3_bin).exists():
        r = subprocess.run([t3_bin, "up", "--yes"], capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            msg = f"已通过 `t3 up --yes` 重新拉起 T3 Code 后台服务：{t3_bin}"
            if log:
                log(msg)
            return msg
        raise RuntimeError(f"拉起 T3 Code 失败：{r.stderr.strip() or r.stdout.strip()}")
    if sys.platform == "darwin" and Path("/Applications/T3 Code.app").exists():
        subprocess.Popen(["open", "-a", "T3 Code"])
        msg = "已重新打开 T3 Code.app"
        if log:
            log(msg)
        return msg
    raise RuntimeError("未找到 T3 Code 启动入口，请手动重新打开。")


def backup_t3_state(t3_dir: Path, dst_root: Path | None = None) -> Path:
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    root = dst_root if dst_root is not None else (BACKUP_ROOT / ts / "t3")
    root.mkdir(parents=True, exist_ok=True)
    db_src = t3_dir / T3_DB_REL
    if db_src.exists():
        sqlite_online_backup(db_src, root / T3_DB_REL)
    for sf in T3_SINGLE_FILES:
        src = t3_dir / sf
        if src.exists() and src.is_file() and not _is_link_or_junction(src):
            dst = root / sf
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    for rel_dir in ("userdata/attachments", "userdata/themes", "userdata/secrets", "userdata/providers"):
        sd = t3_dir / rel_dir
        if sd.exists():
            _copytree_filtered(sd, root / rel_dir, skip_dirs=T3_SKIP_DIRS, skip_links=True, follow_dir_links=False)
    return root


def _pack_codex_payload(codex_dir: Path, dst_codex: Path, skills_only: bool = False) -> int:
    """Pack Codex config/auth/skills into dst_codex without copying transient logs/sqlite caches."""
    if not codex_dir.exists():
        return 0
    copied = 0
    if not skills_only:
        for fn in ("config.toml", "auth.json"):
            sf = codex_dir / fn
            if sf.exists() and sf.is_file() and not _is_link_or_junction(sf):
                df = dst_codex / fn
                df.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sf, df)
                copied += 1
    sk_dir = codex_dir / "skills"
    if sk_dir.exists() and sk_dir.is_dir() and not _is_link_or_junction(sk_dir):
        copied += _copytree_filtered(
            sk_dir,
            dst_codex / "skills",
            skip_dirs={"node_modules", ".git", "__pycache__"},
            skip_links=False,
            follow_dir_links=True,
        )
    return copied


def _restore_codex_payload(
    src_codex: Path,
    codex_dir: Path,
    backup_dir: Path,
    source_home: str,
    target_home: str,
    skills_only: bool = False,
) -> int:
    """Restore Codex config/auth/skills from src_codex with pre-backup and 0600 permissions."""
    if not src_codex.exists():
        return 0
    written = 0
    if not skills_only:
        for fn in ("config.toml", "auth.json"):
            sf = src_codex / fn
            if not sf.exists() or not sf.is_file():
                continue
            df = codex_dir / fn
            if _is_link_or_junction(df):
                continue
            if df.exists():
                bkp = backup_dir / "codex" / fn
                bkp.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.copy2(df, bkp)
                except OSError:
                    pass
            df.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sf, df)
            written += 1
            if fn == "config.toml":
                _rewrite_home_in_text_file(df, source_home, target_home)
            elif fn == "auth.json" and os.name != "nt":
                try:
                    os.chmod(df, 0o600)
                except OSError:
                    pass

    src_skills = src_codex / "skills"
    if src_skills.exists() and src_skills.is_dir():
        dst_skills = codex_dir / "skills"
        for root, _, files in os.walk(src_skills):
            rel_root = Path(root).relative_to(src_skills)
            for fn in files:
                sf = Path(root) / fn
                df = dst_skills / rel_root / fn
                if _has_link_inside(df, dst_skills):
                    continue
                df.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sf, df)
                written += 1
    return written


def _pack_t3_dir(
    t3_dir: Path,
    stage_t3: Path,
    log: LogFn | None = None,
    codex_dir: Path | None = None,
) -> dict[str, object]:
    """Copy T3 Code userdata + Codex provider config/auth/skills safely into stage/_t3."""
    c_dir = codex_dir or (Path.home() / ".codex")
    codex_has_payload = c_dir.exists() and any(
        (c_dir / name).exists() for name in ("config.toml", "auth.json", "skills")
    )
    if not t3_dir.exists() and not codex_has_payload:
        return {"t3_included": False, "t3_files": 0, "t3_projects": 0, "t3_threads": 0}
    if log:
        log(f"正在在线备份 T3 Code 数据：{t3_dir} ...")

    t3_files = 0
    db_src = t3_dir / T3_DB_REL
    projects = 0
    threads = 0
    if db_src.exists():
        db_dst = stage_t3 / T3_DB_REL
        sqlite_online_backup(db_src, db_dst)
        projects, threads, _, _ = _query_t3_counts(db_dst)
        t3_files += 1

    for sf in T3_SINGLE_FILES:
        src = t3_dir / sf
        if src.exists() and src.is_file() and not _is_link_or_junction(src):
            _t3_copy_rel_file(src, stage_t3 / sf)
            t3_files += 1

    for rel_dir in T3_USER_DIRS:
        sd = t3_dir / rel_dir
        if not sd.exists():
            continue
        for root, dirs, files in os.walk(sd):
            rel_root = Path(root).relative_to(t3_dir)
            dirs[:] = [
                d for d in dirs
                if not _is_link_or_junction(Path(root) / d) and not _should_skip_t3_entry(rel_root.parts, d, True)
            ]
            for fn in files:
                fp = Path(root) / fn
                if _is_link_or_junction(fp) or _should_skip_t3_entry(rel_root.parts, fn, False):
                    continue
                _t3_copy_rel_file(fp, stage_t3 / rel_root / fn)
                t3_files += 1

    codex_files = _pack_codex_payload(c_dir, stage_t3 / "_codex", skills_only=False)
    t3_files += codex_files

    if log:
        log(
            f"T3 Code 打包完成：{t3_files} 个文件（{projects} 个项目，{threads} 个线程，"
            f"含 settings/service.env/providers/secrets"
            + (f" 与 Codex({codex_files} 文件)" if codex_files else "")
            + "）"
        )
    return {"t3_included": t3_files > 0, "t3_files": t3_files, "t3_projects": projects, "t3_threads": threads}


def _restore_t3_dir(
    src_t3: Path,
    t3_dir: Path,
    backup_dir: Path,
    mirror: bool,
    source_home: str,
    target_home: str,
    source_t3_dir: str,
    node_env: dict[str, object],
    log: LogFn | None = None,
    codex_dir: Path | None = None,
) -> dict[str, object]:
    """Restore _t3/ payload into t3_dir with pre-backup, WAL cleanup, and cross-platform path rewrite."""
    res: dict[str, object] = {"restored": False, "t3_dir": str(t3_dir), "projects": 0, "threads": 0, "files": 0}
    if not src_t3.exists():
        return res

    if t3_dir.exists():
        backup_t3_state(t3_dir, dst_root=backup_dir / "t3")
    (t3_dir / "userdata").mkdir(parents=True, exist_ok=True)

    src_db = src_t3 / T3_DB_REL
    dst_db = t3_dir / T3_DB_REL
    if src_db.exists():
        _, src_threads, _, _ = _query_t3_counts(src_db)
        _, dst_threads, _, _ = _query_t3_counts(dst_db)
        if mirror or not dst_db.exists() or src_threads > 0 or dst_threads == 0:
            dst_db.parent.mkdir(parents=True, exist_ok=True)
            for suffix in ("-wal", "-shm", "-journal"):
                side = dst_db.with_name(dst_db.name + suffix)
                if side.exists():
                    side.unlink()
            shutil.copy2(src_db, dst_db)
            _rewrite_t3_db_paths(dst_db, source_home, target_home, source_t3_dir, str(t3_dir))
            res["files"] = int(res["files"]) + 1
        elif log:
            log("[T3 Code] 源端数据库无线程而本机已有线程，已保留本机 statev2.sqlite（勾选「完全镜像覆盖」可强制替换）。")

    if mirror:
        for rel_dir in ("userdata/attachments", "userdata/providers"):
            src_sub = src_t3 / rel_dir
            dst_sub = t3_dir / rel_dir
            if src_sub.exists() and dst_sub.exists():
                keep_names = {p.name for p in src_sub.iterdir()}
                for child in list(dst_sub.iterdir()):
                    if child.name in keep_names or _is_link_or_junction(child):
                        continue
                    prune_dst = backup_dir / "_pruned_t3" / rel_dir / child.name
                    prune_dst.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        shutil.move(str(child), str(prune_dst))
                    except OSError:
                        pass

    for sf in T3_SINGLE_FILES:
        sfile = src_t3 / sf
        if sfile.exists() and sfile.is_file():
            dfile = t3_dir / sf
            dfile.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sfile, dfile)
            res["files"] = int(res["files"]) + 1

    for rel_dir in T3_USER_DIRS:
        sd = src_t3 / rel_dir
        if not sd.exists():
            continue
        for root, _, files in os.walk(sd):
            rel_root = Path(root).relative_to(src_t3)
            for fn in files:
                sfile = Path(root) / fn
                dfile = t3_dir / rel_root / fn
                if _has_link_inside(dfile, t3_dir):
                    continue
                dfile.parent.mkdir(parents=True, exist_ok=True)
                if dfile.suffix in (".db", ".sqlite"):
                    for suffix in ("-wal", "-shm", "-journal"):
                        side = dfile.with_name(dfile.name + suffix)
                        if side.exists():
                            side.unlink()
                shutil.copy2(sfile, dfile)
                res["files"] = int(res["files"]) + 1

    settings_path = t3_dir / "userdata" / "settings.json"
    if settings_path.exists():
        if _rewrite_t3_settings(settings_path, source_home, target_home, node_env=node_env) and log:
            log(f"[T3 Code] 已自动适配跨平台路径：{settings_path}")

    c_dir = codex_dir or (Path.home() / ".codex")
    codex_restored = _restore_codex_payload(
        src_t3 / "_codex", c_dir, backup_dir=backup_dir, source_home=source_home, target_home=target_home, skills_only=False
    )
    res["files"] = int(res["files"]) + codex_restored

    if os.name != "nt":
        for p in (t3_dir / "service.env",):
            if p.exists():
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass
        sec_dir = t3_dir / "userdata" / "secrets"
        if sec_dir.exists():
            try:
                os.chmod(sec_dir, 0o700)
                for p in sec_dir.rglob("*"):
                    if p.is_file():
                        os.chmod(p, 0o600)
            except OSError:
                pass

    projects, threads, _, _ = _query_t3_counts(dst_db)
    res["restored"] = True
    res["projects"] = projects
    res["threads"] = threads
    if log:
        log(f"T3 Code 恢复完成：{projects} 个项目，{threads} 个线程，写入 {res['files']} 个文件 -> {t3_dir}")
    return res


def is_opencode_running() -> list[str]:
    if os.name == "nt":
        res = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        hits = []
        for line in res.stdout.splitlines():
            low = line.lower()
            if '"opencode.exe"' in low or '"opencode-cli.exe"' in low:
                hits.append(line.split(",")[0].strip('"'))
        return sorted(set(hits))
    if sys.platform == "darwin" or sys.platform.startswith("linux"):
        hits = []
        for pattern in ("opencode-cli", "opencode serve", "/opencode"):
            flags = ["-fl", pattern] if sys.platform == "darwin" else ["-afl", pattern]
            res = subprocess.run(["pgrep", *flags], capture_output=True, text=True, errors="replace")
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    low = line.lower()
                    if (
                        "aisync" not in low
                        and "ai-sync" not in low
                        and "opencode-pty" not in low
                        and "pgrep" not in low
                    ):
                        hits.append("opencode")
                        break
        return sorted(set(hits))
    return []


def stop_opencode(log: LogFn | None = None) -> str:
    """Stop running OpenCode CLI / serve / desktop processes cleanly."""
    if os.name == "nt":
        stopped = []
        for img in ("OpenCode.exe", "opencode-cli.exe", "opencode.exe"):
            r = subprocess.run(
                ["taskkill", "/IM", img, "/T", "/F"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if r.returncode == 0:
                stopped.append(img)
        msg = f"已停止 OpenCode（{', '.join(stopped)}）" if stopped else "未发现运行中的 OpenCode"
        if log:
            log(msg)
        return msg

    actions: list[str] = []
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        for uname in ("opencode-background.service", "opencode.service"):
            unit = Path.home() / ".config" / "systemd" / "user" / uname
            if unit.exists():
                r = subprocess.run(["systemctl", "--user", "stop", uname], capture_output=True, text=True, timeout=20)
                if r.returncode == 0:
                    actions.append(uname)
    oc_bin = shutil.which("opencode") or str(Path.home() / ".local" / "bin" / "opencode")
    if Path(oc_bin).exists() and not actions:
        try:
            r = subprocess.run([oc_bin, "service", "stop"], capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                actions.append("opencode service")
        except Exception:
            pass
    actions.extend(_stop_posix_patterns(("opencode-cli", "opencode serve", "/opencode"), skip_tokens=("opencode-pty",)))
    msg = f"已停止 OpenCode（{', '.join(sorted(set(actions)))}）" if actions else "OpenCode 当前未在运行"
    if log:
        log(msg)
    return msg


def start_opencode(log: LogFn | None = None) -> str:
    """Start OpenCode background service / desktop app."""
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        for uname in ("opencode-background.service", "opencode.service"):
            unit = Path.home() / ".config" / "systemd" / "user" / uname
            if unit.exists():
                r = subprocess.run(["systemctl", "--user", "start", uname], capture_output=True, text=True, timeout=15)
                if r.returncode == 0:
                    msg = f"已重新拉起 {uname}"
                    if log:
                        log(msg)
                    return msg
    oc_bin = shutil.which("opencode") or str(Path.home() / ".local" / "bin" / "opencode")
    if Path(oc_bin).exists():
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        subprocess.Popen(
            [oc_bin, "service", "start"],
            start_new_session=(os.name != "nt"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        msg = f"已重新拉起 OpenCode 服务：{oc_bin}"
        if log:
            log(msg)
        return msg
    if sys.platform == "darwin" and Path("/Applications/OpenCode.app").exists():
        subprocess.Popen(["open", "-a", "OpenCode"])
        msg = "已重新打开 OpenCode.app"
        if log:
            log(msg)
        return msg
    raise RuntimeError("未找到 OpenCode 启动入口，请手动重新打开。")


def _query_opencode_counts(db_path: Path) -> tuple[int, int, int, int, list[str]]:
    sessions = 0
    messages = 0
    projects = 0
    credentials = 0
    titles: list[str] = []
    if not db_path.exists():
        return sessions, messages, projects, credentials, titles
    try:
        with contextlib.closing(
            sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)
        ) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "project" in tables:
                projects = con.execute("SELECT COUNT(*) FROM project").fetchone()[0]
            if "session_v2" in tables:
                sessions = con.execute("SELECT COUNT(*) FROM session_v2").fetchone()[0]
                for (t,) in con.execute(
                    "SELECT title FROM session_v2 WHERE title IS NOT NULL AND title != '' ORDER BY time_updated DESC LIMIT 15"
                ):
                    if t and t not in titles:
                        titles.append(t)
            elif "session" in tables:
                sessions = con.execute("SELECT COUNT(*) FROM session").fetchone()[0]
            if "session_message" in tables:
                messages = con.execute("SELECT COUNT(*) FROM session_message").fetchone()[0]
            elif "message" in tables:
                messages = con.execute("SELECT COUNT(*) FROM message").fetchone()[0]
            for tbl in ("credential", "account", "env_secret"):
                if tbl in tables:
                    credentials += con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
    except Exception:
        pass
    return sessions, messages, projects, credentials, titles


def _count_opencode_config_providers(cfg_dir: Path | None) -> tuple[int, int, list[str]]:
    """Return (provider_count, inline_key_count, env_var_refs) from opencode.json/jsonc."""
    if cfg_dir is None or not cfg_dir.exists():
        return 0, 0, []
    providers = 0
    inline_keys = 0
    env_refs: set[str] = set()
    for fname in ("opencode.json", "opencode.jsonc"):
        fp = cfg_dir / fname
        if not fp.exists():
            continue
        try:
            raw = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in re.finditer(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}", raw):
            env_refs.add(m.group(1))
        try:
            data = json.loads(raw)
        except Exception:
            continue
        if isinstance(data, dict):
            pmap = data.get("providers") or data.get("provider")
            if isinstance(pmap, dict):
                providers += len(pmap)
                for pval in pmap.values():
                    if not isinstance(pval, dict):
                        continue
                    for sec_key in ("settings", "options"):
                        sec = pval.get(sec_key)
                        if isinstance(sec, dict) and str(sec.get("apiKey") or "").strip():
                            inline_keys += 1
                    if str(pval.get("apiKey") or "").strip():
                        inline_keys += 1
    return providers, inline_keys, sorted(env_refs)


def inspect_opencode_dir(oc_data_dir: Path | None, oc_config_dir: Path | None = None) -> dict:
    """Summarize OpenCode sessions, projects, providers, and model keys (excluding logs/repos bloat)."""
    cfg_dir = oc_config_dir or default_opencode_config_dir()
    data_exists = oc_data_dir is not None and oc_data_dir.exists()
    cfg_exists = cfg_dir.exists()
    if not data_exists and not cfg_exists:
        return {
            "exists": False,
            "path": str(oc_data_dir or ""),
            "config_path": str(cfg_dir),
            "sessions": 0,
            "messages": 0,
            "projects": 0,
            "credentials": 0,
            "providers": 0,
            "keys": 0,
            "has_auth_json": False,
            "size_mb": 0.0,
            "titles": [],
        }

    db_path = (oc_data_dir / OPENCODE_DB_NAME) if oc_data_dir else Path()
    sessions, messages, projects, db_creds, titles = _query_opencode_counts(db_path) if data_exists else (0, 0, 0, 0, [])
    providers, inline_keys, _ = _count_opencode_config_providers(cfg_dir)

    auth_keys = 0
    has_auth_json = False
    if data_exists and oc_data_dir is not None and (oc_data_dir / "auth.json").exists():
        has_auth_json = True
        try:
            ad = json.loads((oc_data_dir / "auth.json").read_text(encoding="utf-8"))
            if isinstance(ad, dict):
                auth_keys = len(ad)
        except Exception:
            pass

    total_bytes = 0
    for base_d in (cfg_dir, oc_data_dir):
        if base_d is None or not base_d.exists():
            continue
        for root, dirs, files in os.walk(base_d):
            dirs[:] = [d for d in dirs if d not in OPENCODE_SKIP_DIRS and not _is_link_or_junction(Path(root) / d)]
            for fn in files:
                fp = Path(root) / fn
                if _is_link_or_junction(fp):
                    continue
                if fn.endswith((".db-wal", ".db-shm", ".db-journal")):
                    continue
                try:
                    total_bytes += fp.stat().st_size
                except OSError:
                    pass

    return {
        "exists": True,
        "path": str(oc_data_dir or ""),
        "config_path": str(cfg_dir),
        "sessions": sessions,
        "messages": messages,
        "projects": projects,
        "credentials": db_creds,
        "providers": providers,
        "keys": db_creds + inline_keys + auth_keys,
        "has_auth_json": has_auth_json,
        "size_mb": round(total_bytes / (1024 * 1024), 2),
        "titles": titles,
    }


def backup_opencode_state(
    oc_data_dir: Path | None,
    oc_config_dir: Path | None,
    dst_root: Path | None = None,
) -> Path:
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    root = dst_root if dst_root is not None else (BACKUP_ROOT / ts / "opencode")
    root.mkdir(parents=True, exist_ok=True)
    if oc_config_dir and oc_config_dir.exists():
        _copytree_filtered(oc_config_dir, root / "config", skip_dirs=OPENCODE_SKIP_DIRS, skip_links=True)
    if oc_data_dir and oc_data_dir.exists():
        db_src = oc_data_dir / OPENCODE_DB_NAME
        if db_src.exists():
            sqlite_online_backup(db_src, root / "data" / OPENCODE_DB_NAME)
        auth_src = oc_data_dir / "auth.json"
        if auth_src.exists():
            (root / "data").mkdir(parents=True, exist_ok=True)
            shutil.copy2(auth_src, root / "data" / "auth.json")
    return root


def _pack_opencode_dir(
    oc_data_dir: Path | None,
    oc_config_dir: Path | None,
    stage_oc: Path,
    log: LogFn | None = None,
    codex_dir: Path | None = None,
    oc_desktop_dir: Path | None = None,
) -> dict[str, object]:
    """Pack OpenCode configs, model keys, credentials, auth.json, state, desktop settings DB, and codex skills."""
    cfg_dir = oc_config_dir or default_opencode_config_dir()
    data_dir = oc_data_dir or default_opencode_data_dir()
    state_dir = default_opencode_state_dir()
    desktop_dir = oc_desktop_dir or default_opencode_desktop_dir()
    if not cfg_dir.exists() and not data_dir.exists() and not (desktop_dir.exists() and (desktop_dir / "opencode.sqlite").exists()):
        return {"opencode_included": False, "oc_files": 0, "oc_sessions": 0, "oc_keys": 0}

    if log:
        log(f"正在在线备份 OpenCode 配置与会话：{cfg_dir} + {data_dir} ...")

    oc_files = 0
    if cfg_dir.exists():
        oc_files += _copytree_filtered(
            cfg_dir, stage_oc / "config", skip_dirs=OPENCODE_SKIP_DIRS, skip_links=False, follow_dir_links=True
        )

    sessions = 0
    db_creds = 0
    if data_dir.exists():
        db_src = data_dir / OPENCODE_DB_NAME
        if db_src.exists():
            db_dst = stage_oc / "data" / OPENCODE_DB_NAME
            sqlite_online_backup(db_src, db_dst)
            sessions, _, _, db_creds, _ = _query_opencode_counts(db_dst)
            oc_files += 1

        for root, dirs, files in os.walk(data_dir):
            rel_root = Path(root).relative_to(data_dir)
            dirs[:] = [d for d in dirs if d not in OPENCODE_SKIP_DIRS and not _is_link_or_junction(Path(root) / d)]
            for fn in files:
                if fn == OPENCODE_DB_NAME or fn.endswith((".db-wal", ".db-shm", ".db-journal", ".sqlite-wal", ".sqlite-shm")):
                    continue
                fp = Path(root) / fn
                if _is_link_or_junction(fp):
                    continue
                dst = stage_oc / "data" / rel_root / fn
                if fp.suffix in (".db", ".sqlite"):
                    sqlite_online_backup(fp, dst)
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(fp, dst)
                oc_files += 1

    if state_dir.exists():
        for fname in ("model.json", "kv.json", "prompt-history.jsonl"):
            sf = state_dir / fname
            if sf.exists() and sf.is_file():
                df = stage_oc / "state" / fname
                df.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sf, df)
                oc_files += 1
        latest_dir = state_dir / "latest"
        if latest_dir.exists():
            oc_files += _copytree_filtered(latest_dir, stage_oc / "state" / "latest", skip_dirs=OPENCODE_SKIP_DIRS)

    c_dir = codex_dir or (Path.home() / ".codex")
    oc_files += _pack_codex_payload(c_dir, stage_oc / "_codex_skills", skills_only=True)

    if desktop_dir.exists():
        desk_db = desktop_dir / "opencode.sqlite"
        if desk_db.exists():
            sqlite_online_backup(desk_db, stage_oc / "desktop" / "opencode.sqlite")
            oc_files += 1
        last_exit = desktop_dir / "last-exit.bin"
        if last_exit.exists() and last_exit.is_file():
            df = stage_oc / "desktop" / "last-exit.bin"
            df.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(last_exit, df)
            oc_files += 1

    _, inline_keys, env_refs = _count_opencode_config_providers(cfg_dir)
    captured_env: dict[str, str] = {}
    for var_name in sorted(set(env_refs) | set(OPENCODE_COMMON_ENV_VARS)):
        val = os.environ.get(var_name, "").strip()
        if val and (var_name in env_refs or var_name == "OPENCODE_API_KEY"):
            captured_env[var_name] = val
    if captured_env:
        (stage_oc / "env_vars.json").write_text(json.dumps(captured_env, ensure_ascii=False, indent=2), encoding="utf-8")
        oc_files += 1

    total_keys = db_creds + inline_keys + (1 if (stage_oc / "data" / "auth.json").exists() else 0)
    if log:
        log(f"OpenCode 打包完成：{oc_files} 个文件（{sessions} 个会话，{total_keys} 组密钥/凭据）")
    return {
        "opencode_included": oc_files > 0,
        "oc_files": oc_files,
        "oc_sessions": sessions,
        "oc_keys": total_keys,
    }


def _restore_opencode_dir(
    src_oc: Path,
    oc_data_dir: Path,
    oc_config_dir: Path,
    backup_dir: Path,
    mirror: bool,
    source_home: str,
    target_home: str,
    log: LogFn | None = None,
    codex_dir: Path | None = None,
    oc_desktop_dir: Path | None = None,
) -> dict[str, object]:
    """Restore _opencode/ configs, keys, auth.json, and opencode.db into target machine."""
    res: dict[str, object] = {
        "restored": False,
        "data_dir": str(oc_data_dir),
        "config_dir": str(oc_config_dir),
        "sessions": 0,
        "keys": 0,
        "files": 0,
        "env_var_names": [],
    }
    if not src_oc.exists():
        return res

    if oc_data_dir.exists() or oc_config_dir.exists():
        backup_opencode_state(oc_data_dir, oc_config_dir, dst_root=backup_dir / "opencode")

    oc_config_dir.mkdir(parents=True, exist_ok=True)
    oc_data_dir.mkdir(parents=True, exist_ok=True)

    src_cfg = src_oc / "config"
    if src_cfg.exists():
        for root, _, files in os.walk(src_cfg):
            rel_root = Path(root).relative_to(src_cfg)
            for fn in files:
                sf = Path(root) / fn
                df = oc_config_dir / rel_root / fn
                if _has_link_inside(df, oc_config_dir):
                    continue
                df.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sf, df)
                res["files"] = int(res["files"]) + 1
                if fn in ("opencode.json", "opencode.jsonc"):
                    _rewrite_home_in_text_file(df, source_home, target_home)
                if os.name != "nt" and fn in OPENCODE_SENSITIVE_FILES:
                    try:
                        os.chmod(df, 0o600)
                    except OSError:
                        pass

    src_data = src_oc / "data"
    if src_data.exists():
        src_db = src_data / OPENCODE_DB_NAME
        dst_db = oc_data_dir / OPENCODE_DB_NAME
        if src_db.exists():
            src_sess, _, _, src_creds, _ = _query_opencode_counts(src_db)
            dst_sess, _, _, dst_creds, _ = _query_opencode_counts(dst_db)
            if mirror or not dst_db.exists() or src_sess > 0 or src_creds > 0 or (dst_sess == 0 and dst_creds == 0):
                for suffix in ("-wal", "-shm", "-journal"):
                    side = dst_db.with_name(dst_db.name + suffix)
                    if side.exists():
                        side.unlink()
                shutil.copy2(src_db, dst_db)
                res["files"] = int(res["files"]) + 1
            elif log:
                log("[OpenCode] 源端 opencode.db 无会话与凭据而本机已有数据，已保留本机库（勾选「完全镜像覆盖」可强制替换）。")

        for root, _, files in os.walk(src_data):
            rel_root = Path(root).relative_to(src_data)
            for fn in files:
                if fn == OPENCODE_DB_NAME:
                    continue
                sf = Path(root) / fn
                df = oc_data_dir / rel_root / fn
                if _has_link_inside(df, oc_data_dir):
                    continue
                df.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(sf, df)
                res["files"] = int(res["files"]) + 1
                if os.name != "nt" and fn in OPENCODE_SENSITIVE_FILES:
                    try:
                        os.chmod(df, 0o600)
                    except OSError:
                        pass

    src_state = src_oc / "state"
    if src_state.exists():
        target_state = default_opencode_state_dir()
        _copytree_filtered(src_state, target_state, skip_dirs=OPENCODE_SKIP_DIRS, skip_links=True)

    env_vars_file = src_oc / "env_vars.json"
    if env_vars_file.exists():
        try:
            env_map = json.loads(env_vars_file.read_text(encoding="utf-8"))
            if isinstance(env_map, dict) and env_map:
                dotenv_path = oc_config_dir / ".env"
                lines = [f"{k}={v}" for k, v in sorted(env_map.items()) if isinstance(k, str) and isinstance(v, str)]
                dotenv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                if os.name != "nt":
                    try:
                        os.chmod(dotenv_path, 0o600)
                    except OSError:
                        pass
                res["env_var_names"] = sorted(env_map.keys())
                res["files"] = int(res["files"]) + 1
        except Exception:
            pass

    c_dir = codex_dir or (Path.home() / ".codex")
    res["files"] = int(res["files"]) + _restore_codex_payload(
        src_oc / "_codex_skills", c_dir, backup_dir=backup_dir, source_home=source_home, target_home=target_home, skills_only=True
    )

    src_desktop = src_oc / "desktop"
    if src_desktop.exists():
        target_desktop = oc_desktop_dir or default_opencode_desktop_dir()
        target_desktop.mkdir(parents=True, exist_ok=True)
        src_desk_db = src_desktop / "opencode.sqlite"
        if src_desk_db.exists():
            dst_desk_db = target_desktop / "opencode.sqlite"
            if dst_desk_db.exists():
                bkp_db = backup_dir / "opencode_desktop" / "opencode.sqlite"
                bkp_db.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.copy2(dst_desk_db, bkp_db)
                except OSError:
                    pass
            for suffix in ("-wal", "-shm", "-journal", "-boot"):
                side = dst_desk_db.with_name(dst_desk_db.name + suffix)
                if side.exists():
                    try:
                        side.unlink()
                    except OSError:
                        pass
            shutil.copy2(src_desk_db, dst_desk_db)
            res["files"] = int(res["files"]) + 1
        src_last = src_desktop / "last-exit.bin"
        if src_last.exists():
            shutil.copy2(src_last, target_desktop / "last-exit.bin")
            res["files"] = int(res["files"]) + 1

    info = inspect_opencode_dir(oc_data_dir, oc_config_dir)
    res["restored"] = True
    res["sessions"] = int(info.get("sessions") or 0)
    res["keys"] = int(info.get("keys") or 0)
    if log:
        log(
            f"OpenCode 恢复完成：{res['sessions']} 个会话，{res['keys']} 组密钥/凭据，"
            f"写入 {res['files']} 个文件 -> {oc_config_dir} / {oc_data_dir}"
        )
    return res


def _linux_agy_daemon_unit() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / "antigravity-cli-daemon.service"


def _is_linux_agy_daemon_active() -> bool:
    if not sys.platform.startswith("linux") or not shutil.which("systemctl"):
        return False
    if not _linux_agy_daemon_unit().exists():
        return False
    try:
        r = subprocess.run(
            ["systemctl", "--user", "is-active", "antigravity-cli-daemon.service"],
            capture_output=True, text=True, timeout=4,
        )
        return r.returncode == 0 and r.stdout.strip() == "active"
    except Exception:
        return False


def _find_posix_agy_pids() -> list[tuple[int, str]]:
    """Return [(pid, label)] of running Antigravity/agy/language_server processes (excluding self)."""
    my_pid = os.getpid()
    found: dict[int, str] = {}
    patterns = ("Antigravity", "language_server", "agy") if sys.platform == "darwin" else ("antigravity", "language_server", "agy")
    for pattern in patterns:
        flags = ["-fl", pattern] if sys.platform == "darwin" else ["-afl", pattern]
        res = subprocess.run(["pgrep", *flags], capture_output=True, text=True, errors="replace")
        if res.returncode != 0:
            continue
        for line in res.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            if pid == my_pid:
                continue
            cmd = parts[1]
            low = cmd.lower()
            if any(skip in low for skip in ("antigravitysync", "aisync", "ai-sync", "pgrep", "systemd", "mcp-server")):
                continue
            exe_token = cmd.split()[0]
            exe_name = Path(exe_token).name.lower()
            if pattern == "agy" and exe_name not in ("agy", "agy-cli"):
                continue
            if pattern in ("antigravity", "Antigravity") and "antigravity" not in exe_name and "antigravity.app" not in low:
                continue
            found[pid] = exe_name or pattern
    return sorted(found.items())


def is_antigravity_running() -> list[str]:
    if os.name == "nt":
        res = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        hits = []
        for line in res.stdout.splitlines():
            low = line.lower()
            if '"antigravity.exe"' in low or '"agy.exe"' in low or "language_server" in low:
                hits.append(line.split(",")[0].strip('"'))
        return sorted(set(hits))
    if sys.platform == "darwin" or sys.platform.startswith("linux"):
        labels = [lbl for _, lbl in _find_posix_agy_pids()]
        if _is_linux_agy_daemon_active():
            labels.append("antigravity-cli-daemon")
        return sorted(set(labels))
    return []


def stop_antigravity(log: LogFn | None = None) -> str:
    """Stop running Antigravity IDE / CLI daemon cleanly across Windows, macOS, and Linux."""
    if os.name == "nt":
        stopped = []
        for img in ("Antigravity.exe", "agy.exe"):
            r = subprocess.run(
                ["taskkill", "/IM", img, "/T", "/F"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if r.returncode == 0:
                stopped.append(img)
        # Also terminate language_server_*.exe if lingering
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-Process | Where-Object { $_.ProcessName -like 'language_server*' } | Stop-Process -Force -ErrorAction SilentlyContinue"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        msg = f"已停止 Antigravity 进程（{', '.join(stopped)}）" if stopped else "未发现运行中的 Antigravity 进程"
        if log:
            log(msg)
        return msg

    actions: list[str] = []
    if sys.platform == "darwin":
        try:
            subprocess.run(["osascript", "-e", 'tell application "Antigravity" to quit'], capture_output=True, timeout=5)
            actions.append("Antigravity.app")
        except Exception:
            pass
    elif sys.platform.startswith("linux") and _linux_agy_daemon_unit().exists() and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=5)
        r = subprocess.run(
            ["systemctl", "--user", "stop", "antigravity-cli-daemon.service"],
            capture_output=True, text=True, timeout=20,
        )
        if r.returncode == 0:
            actions.append("antigravity-cli-daemon.service")

    import signal
    import time
    for _ in range(10):
        pids = _find_posix_agy_pids()
        if not pids and not _is_linux_agy_daemon_active():
            break
        for pid, lbl in pids:
            try:
                os.kill(pid, signal.SIGTERM)
                actions.append(lbl)
            except OSError:
                pass
        time.sleep(0.5)

    # Final SIGKILL fallback only for lingering non-daemon processes
    for pid, lbl in _find_posix_agy_pids():
        try:
            os.kill(pid, signal.SIGKILL)
            actions.append(lbl)
        except OSError:
            pass

    msg = f"已停止 Antigravity（{', '.join(sorted(set(actions)))}）" if actions else "Antigravity 当前未在运行"
    if log:
        log(msg)
    return msg


def start_antigravity(log: LogFn | None = None, agy_dir: Path | None = None) -> str:
    """Start Antigravity IDE or CLI daemon across Windows, macOS, and Linux."""
    if os.name == "nt":
        candidates = [
            shutil.which("antigravity"),
            str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Antigravity" / "Antigravity.exe"),
            str(Path(os.environ.get("ProgramFiles", "")) / "Antigravity" / "Antigravity.exe"),
            str(Path.home() / "scoop" / "apps" / "antigravity" / "current" / "Antigravity.exe"),
        ]
        exe = next((c for c in candidates if c and Path(c).exists()), "")
        if not exe:
            raise RuntimeError("未在本机找到 Antigravity.exe，请手动启动 Antigravity。")
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen([exe], creationflags=flags)
        msg = f"已启动 Antigravity：{exe}"
        if log:
            log(msg)
        return msg

    if sys.platform == "darwin":
        if Path("/Applications/Antigravity.app").exists():
            subprocess.Popen(["open", "-a", "Antigravity"])
            msg = "已启动 /Applications/Antigravity.app"
            if log:
                log(msg)
            return msg
        agy_bin = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
        if Path(agy_bin).exists():
            subprocess.Popen([agy_bin, "remote-control", "serve"], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            msg = f"已启动 Antigravity CLI 服务：{agy_bin}"
            if log:
                log(msg)
            return msg
        raise RuntimeError("未找到 Antigravity.app 或 agy 命令，请手动启动。")

    # Linux
    prefer_desktop = agy_dir is not None and agy_dir.name != "antigravity-cli"
    if prefer_desktop:
        desktop_bin = shutil.which("antigravity")
        if desktop_bin:
            subprocess.Popen([desktop_bin], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            msg = f"已启动 Antigravity：{desktop_bin}"
            if log:
                log(msg)
            return msg

    if _linux_agy_daemon_unit().exists() and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=5)
        r = subprocess.run(
            ["systemctl", "--user", "start", "antigravity-cli-daemon.service"],
            capture_output=True, text=True, timeout=15,
        )
        if r.returncode != 0:
            raise RuntimeError(f"启动 antigravity-cli-daemon.service 失败：{r.stderr.strip() or r.stdout.strip()}")
        msg = "已启动 antigravity-cli-daemon.service"
        if log:
            log(msg)
        return msg

    desktop_bin = shutil.which("antigravity")
    if desktop_bin:
        subprocess.Popen([desktop_bin], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        msg = f"已启动 Antigravity：{desktop_bin}"
        if log:
            log(msg)
        return msg

    agy_bin = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
    if Path(agy_bin).exists():
        subprocess.Popen([agy_bin, "remote-control", "serve"], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        msg = f"已启动 Antigravity CLI 服务：{agy_bin}"
        if log:
            log(msg)
        return msg

    raise RuntimeError("未找到 Antigravity 可执行文件或 systemd 服务，请手动启动。")


UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def get_valid_conv_ids(agy_dir: Path) -> set[str]:
    """Return conversation IDs that actually have a backing .db or .pb file."""
    conv_dir = agy_dir / CONVS_DIR
    if not conv_dir.exists():
        return set()
    ids: set[str] = set()
    for p in conv_dir.iterdir():
        if p.is_file() and p.suffix in (".db", ".pb"):
            ids.add(p.stem)
    return ids


def _resolve_valid_ids_for_row(agy_dir: Path, app_data_dir: str, cache: dict[str, set[str]]) -> set[str]:
    """Return valid conversation IDs for a given app_data_dir (supports sibling dirs like antigravity-cli)."""
    key = (app_data_dir or agy_dir.name).strip()
    if key in cache:
        return cache[key]
    ids = get_valid_conv_ids(agy_dir) if key == agy_dir.name else get_valid_conv_ids(agy_dir.parent / key)
    cache[key] = ids
    return ids


def _classify_conversations(agy_dir: Path, valid_ids: set[str] | None = None) -> dict:
    """Classify local conversation files into top-level, active subagents, and orphan subagents."""
    if valid_ids is None:
        valid_ids = get_valid_conv_ids(agy_dir)
    parent_map: dict[str, str] = {}
    agent_map: dict[str, str] = {}
    sum_db = agy_dir / SUMMARIES_DB
    if sum_db.exists():
        try:
            with contextlib.closing(
                sqlite3.connect(f"file:{sum_db.as_posix()}?mode=ro", uri=True, timeout=10)
            ) as con:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "conversation_parents" in tables:
                    for cid, pid in con.execute("SELECT conversation_id, parent_id FROM conversation_parents"):
                        if cid and pid:
                            parent_map[cid] = pid
                if "conversation_summaries" in tables:
                    cols = {r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                    has_parent = "parent_conversation_id" in cols
                    has_agent = "agent_name" in cols
                    sel = [
                        "conversation_id",
                        "parent_conversation_id" if has_parent else "''",
                        "agent_name" if has_agent else "''",
                    ]
                    for cid, pid, agent in con.execute(f"SELECT {', '.join(sel)} FROM conversation_summaries"):
                        if pid and cid not in parent_map:
                            parent_map[cid] = pid
                        if agent:
                            agent_map[cid] = agent
        except Exception:
            pass

    orphan_subagent_ids: set[str] = set()
    active_subagent_ids: set[str] = set()
    top_ids: set[str] = set()
    for cid in valid_ids:
        if cid not in parent_map:
            top_ids.add(cid)
            continue
        cur = parent_map[cid]
        seen = {cid}
        missing_parent = False
        while cur:
            if cur in seen:
                break
            seen.add(cur)
            if cur not in valid_ids:
                missing_parent = True
                break
            cur = parent_map.get(cur, "")
        if missing_parent:
            orphan_subagent_ids.add(cid)
        else:
            active_subagent_ids.add(cid)

    return {
        "valid_ids": valid_ids,
        "parent_map": parent_map,
        "agent_map": agent_map,
        "top_ids": top_ids,
        "active_subagent_ids": active_subagent_ids,
        "orphan_subagent_ids": orphan_subagent_ids,
    }


def find_orphans(agy_dir: Path) -> dict:
    """Scan local Antigravity dir for deleted/orphan summaries, subagents, annotations, and brain dirs."""
    cls = _classify_conversations(agy_dir)
    valid_ids = cls["valid_ids"]
    orphan_sub_ids = cls["orphan_subagent_ids"]
    keep_ids = valid_ids - orphan_sub_ids
    ids_cache: dict[str, set[str]] = {agy_dir.name: valid_ids}
    orphan_anns: list[Path] = []
    orphan_brains: list[Path] = []
    orphan_summaries: list[tuple[str, str, str]] = []
    orphan_subagents: list[tuple[str, str, str]] = [
        (cid, cls["parent_map"].get(cid, ""), cls["agent_map"].get(cid, ""))
        for cid in sorted(orphan_sub_ids)
    ]

    ann_dir = agy_dir / "annotations"
    if ann_dir.exists():
        for p in ann_dir.glob("*.pbtxt"):
            if UUID_RE.match(p.stem) and p.stem not in keep_ids:
                orphan_anns.append(p)

    brain_dir = agy_dir / "brain"
    if brain_dir.exists():
        for p in brain_dir.iterdir():
            if p.is_dir() and UUID_RE.match(p.name) and p.name not in keep_ids:
                orphan_brains.append(p)

    sum_db = agy_dir / SUMMARIES_DB
    if sum_db.exists():
        try:
            with contextlib.closing(
                sqlite3.connect(f"file:{sum_db.as_posix()}?mode=ro", uri=True, timeout=10)
            ) as con:
                for cid, title, killed, app_dir in con.execute(
                    "SELECT conversation_id, title, killed, app_data_dir FROM conversation_summaries"
                ):
                    if cid in orphan_sub_ids:
                        continue
                    row_valid_ids = _resolve_valid_ids_for_row(agy_dir, app_dir or "", ids_cache)
                    if killed or (cid not in valid_ids and cid not in row_valid_ids):
                        orphan_summaries.append((cid, title or "", app_dir or ""))
        except Exception:
            pass

    return {
        "valid_count": len(cls["top_ids"]),
        "orphan_subagents": orphan_subagents,
        "orphan_anns": orphan_anns,
        "orphan_brains": orphan_brains,
        "orphan_summaries": orphan_summaries,
    }


def cleanup_orphans(
    agy_dir: Path,
    force: bool = False,
    auto_restart: bool = False,
    log: LogFn | None = None,
) -> dict:
    """Backup then remove deleted/orphan summary rows, orphan subagents, annotations, and brain directories.

    When only orphan annotations or brain directories exist (no SQLite DB writes needed),
    cleans safely online without requiring Antigravity to exit. When SQLite writes are needed
    and Antigravity is running, supports `auto_restart=True` to stop -> clean -> restart.
    """
    info = find_orphans(agy_dir)
    if not (info["orphan_anns"] or info["orphan_brains"] or info["orphan_summaries"] or info["orphan_subagents"]):
        if log:
            log("扫描完成：没有发现已删除或孤儿残留会话。")
        return {"removed_summaries": 0, "removed_subagents": 0, "removed_anns": 0, "removed_brains": 0}

    needs_db_write = bool(info["orphan_summaries"] or info["orphan_subagents"])
    running = is_antigravity_running() if needs_db_write else []
    was_running = False
    if running and not force:
        if not auto_restart:
            raise RuntimeError(
                f"检测到 Antigravity 正在运行（{', '.join(running)}）。\n"
                "请先完全退出 Antigravity 再清理（避免 SQLite WAL 写入冲突），或选择自动关闭重拉。"
            )
        stop_antigravity(log=log)
        was_running = True

    try:
        backup_dir = backup_local_state(agy_dir)
        if log:
            log(f"清理前已自动备份到：{backup_dir}")

        removed_subagents = 0
        conv_dir = agy_dir / CONVS_DIR
        orphan_sub_ids = [r[0] for r in info["orphan_subagents"]]
        for cid in orphan_sub_ids:
            removed_any = False
            for suffix in (".db", ".db-wal", ".db-shm", ".db-journal", ".pb"):
                fp = conv_dir / f"{cid}{suffix}"
                if fp.exists():
                    try:
                        fp.unlink()
                        if suffix in (".db", ".pb"):
                            removed_any = True
                    except OSError:
                        pass
            if removed_any:
                removed_subagents += 1

        removed_anns = 0
        for p in info["orphan_anns"]:
            try:
                p.unlink()
                removed_anns += 1
            except OSError:
                pass

        removed_brains = 0
        if info["orphan_brains"]:
            br_bak = backup_dir / "orphan_brains"
            br_bak.mkdir(parents=True, exist_ok=True)
            for p in info["orphan_brains"]:
                try:
                    shutil.copytree(p, br_bak / p.name, dirs_exist_ok=True)
                except OSError:
                    pass
                try:
                    shutil.rmtree(p)
                    removed_brains += 1
                except OSError:
                    pass

        removed_summaries = 0
        sum_db = agy_dir / SUMMARIES_DB
        bad_ids = [r[0] for r in info["orphan_summaries"]] + orphan_sub_ids
        if sum_db.exists() and bad_ids:
            with contextlib.closing(sqlite3.connect(sum_db, timeout=30)) as con:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                for cid in bad_ids:
                    cur = con.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (cid,))
                    if cid not in orphan_sub_ids:
                        removed_summaries += cur.rowcount
                    if "conversation_parents" in tables:
                        con.execute("DELETE FROM conversation_parents WHERE conversation_id = ?", (cid,))
                if "conversations_fts" in tables:
                    try:
                        con.execute("INSERT INTO conversations_fts(conversations_fts) VALUES('rebuild')")
                    except sqlite3.Error:
                        pass
                con.commit()

        if log:
            log(
                f"清理完成：移除孤儿索引 {removed_summaries} 条，无父节点子代理 {removed_subagents} 个，"
                f"孤儿标题注解 {removed_anns} 个，孤儿 brain 目录 {removed_brains} 个。"
            )
        return {
            "removed_summaries": removed_summaries,
            "removed_subagents": removed_subagents,
            "removed_anns": removed_anns,
            "removed_brains": removed_brains,
        }
    finally:
        if was_running and auto_restart:
            try:
                start_antigravity(agy_dir=agy_dir, log=log)
            except Exception as exc:
                if log:
                    log(f"[Antigravity 清理] 自动重新拉起失败：{exc}")


def _prune_staged_summaries(db_path: Path, valid_ids: set[str], agy_dir: Path | None = None) -> int:
    """Remove deleted/orphan rows from the STAGED copy of conversation_summaries.db."""
    if not db_path.exists():
        return 0
    removed = 0
    ids_cache: dict[str, set[str]] = {agy_dir.name: valid_ids} if agy_dir else {}
    with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as con:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        rows = con.execute("SELECT conversation_id, killed, app_data_dir FROM conversation_summaries").fetchall()
        bad_ids = []
        for cid, killed, app_dir in rows:
            if killed:
                bad_ids.append(cid)
            elif cid not in valid_ids:
                row_valid = _resolve_valid_ids_for_row(agy_dir, app_dir or "", ids_cache) if agy_dir else valid_ids
                if cid not in row_valid:
                    bad_ids.append(cid)
        for cid in bad_ids:
            cur = con.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (cid,))
            removed += cur.rowcount
            if "conversation_parents" in tables:
                con.execute("DELETE FROM conversation_parents WHERE conversation_id = ?", (cid,))
        if removed and "conversations_fts" in tables:
            try:
                con.execute("INSERT INTO conversations_fts(conversations_fts) VALUES('rebuild')")
            except sqlite3.Error:
                pass
        con.commit()
    return removed


def build_bundle(
    agy_dir: Path,
    zip_path: Path,
    machine: str,
    extras: dict[str, bool] | None = None,
    log: LogFn | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    oc_config_dir: Path | None = None,
    codex_dir: Path | None = None,
    oc_desktop_dir: Path | None = None,
) -> dict:
    extras = extras or {}
    include_agy = bool(extras.get("core_agy", True))
    if extras.get("t3", False) and t3_dir is None:
        t3_dir = default_t3_dir()
    c_dir = codex_dir or (Path.home() / ".codex")
    include_t3 = bool(extras.get("t3", False)) and (
        (t3_dir is not None and t3_dir.exists())
        or (c_dir.exists() and any((c_dir / name).exists() for name in ("config.toml", "auth.json", "skills")))
    )
    include_oc = bool(extras.get("opencode", False))
    if include_oc:
        oc_data_dir = oc_data_dir or default_opencode_data_dir()
        oc_config_dir = oc_config_dir or default_opencode_config_dir()
        desk_check = oc_desktop_dir or default_opencode_desktop_dir()
        include_oc = (
            oc_data_dir.exists()
            or oc_config_dir.exists()
            or (desk_check.exists() and (desk_check / "opencode.sqlite").exists())
        )
    if log:
        targets = []
        if include_agy:
            targets.append(f"Antigravity({agy_dir})")
        if include_t3:
            targets.append(f"T3({t3_dir})")
        if include_oc:
            targets.append(f"OpenCode({oc_config_dir})")
        log(f"正在在线备份数据：{' + '.join(targets) if targets else '仅附加项'}...")
    file_count = 0
    titles: dict[str, str] = {}
    cls = _classify_conversations(agy_dir) if include_agy else {"valid_ids": set(), "orphan_subagent_ids": set(), "top_ids": set(), "active_subagent_ids": set()}
    valid_ids = cls["valid_ids"]
    orphan_sub_ids = cls["orphan_subagent_ids"]
    keep_ids = valid_ids - orphan_sub_ids
    pruned_summaries = 0
    skipped_orphans = 0
    included_extras: list[str] = []
    t3_pack_meta: dict[str, object] = {"t3_included": False, "t3_files": 0, "t3_projects": 0, "t3_threads": 0}
    oc_pack_meta: dict[str, object] = {"opencode_included": False, "oc_files": 0, "oc_sessions": 0, "oc_keys": 0}

    with tempfile.TemporaryDirectory(prefix="ai_sync_stage_") as tmp:
        stage = Path(tmp)

        if include_agy and agy_dir.exists():
            sum_src = agy_dir / SUMMARIES_DB
            if sum_src.exists():
                sqlite_online_backup(sum_src, stage / SUMMARIES_DB)
                pruned_summaries = _prune_staged_summaries(stage / SUMMARIES_DB, keep_ids, agy_dir=agy_dir)
                with contextlib.closing(sqlite3.connect(stage / SUMMARIES_DB)) as con:
                    for cid, title in con.execute("SELECT conversation_id, title FROM conversation_summaries"):
                        if title:
                            titles[cid] = title

            conv_src = agy_dir / CONVS_DIR
            if conv_src.exists():
                for entry in conv_src.iterdir():
                    if not entry.is_file() or entry.name.endswith((".db-wal", ".db-shm", ".db-journal")):
                        continue
                    if entry.suffix in (".db", ".pb") and entry.stem in orphan_sub_ids:
                        skipped_orphans += 1
                        continue
                    dst = stage / CONVS_DIR / entry.name
                    if entry.suffix == ".db":
                        sqlite_online_backup(entry, dst)
                    else:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(entry, dst)
                    os.utime(dst, (entry.stat().st_atime, entry.stat().st_mtime))

            for sub in SYNC_DIRS:
                src_dir = agy_dir / sub
                if not src_dir.exists():
                    continue
                for root, _, files in os.walk(src_dir):
                    rel_root = Path(root).relative_to(agy_dir)
                    # Skip orphan brain/<uuid> dirs that have no backing active conversation file
                    if sub == "brain" and len(rel_root.parts) >= 2:
                        conv_id = rel_root.parts[1]
                        if UUID_RE.match(conv_id) and conv_id not in keep_ids:
                            skipped_orphans += 1
                            continue
                    for fn in files:
                        s_file = Path(root) / fn
                        if sub == "annotations" and s_file.suffix == ".pbtxt":
                            if UUID_RE.match(s_file.stem) and s_file.stem not in keep_ids:
                                skipped_orphans += 1
                                continue
                        d_file = stage / rel_root / fn
                        d_file.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(s_file, d_file)
                        if sub == "annotations" and s_file.suffix == ".pbtxt":
                            t = parse_pbtxt_title(s_file)
                            if t:
                                titles[s_file.stem] = t

        if include_t3 and t3_dir is not None:
            t3_pack_meta = _pack_t3_dir(t3_dir, stage / "_t3", log=log, codex_dir=codex_dir)
            if t3_pack_meta.get("t3_included"):
                included_extras.append("t3")

        if include_oc:
            oc_pack_meta = _pack_opencode_dir(
                oc_data_dir,
                oc_config_dir,
                stage / "_opencode",
                log=log,
                codex_dir=codex_dir,
                oc_desktop_dir=oc_desktop_dir,
            )
            if oc_pack_meta.get("opencode_included"):
                included_extras.append("opencode")

        # Copy optional extras (rules, skills, agents_skills, mcp, plugins, env, ssh)
        extra_keys: list[str] = []
        if extras.get("rules"):
            extra_keys.extend(["rules", "rules_dir"])
        if extras.get("skills"):
            extra_keys.append("skills")
        if extras.get("agents_skills"):
            extra_keys.append("agents_skills")
        if extras.get("mcp"):
            extra_keys.extend(["mcp", "mcp_global"])
        if extras.get("plugins"):
            extra_keys.extend(["plugins", "powertools_settings"])
        if extras.get("env"):
            extra_keys.extend(["scripts", "hooks", "codex_config", "codex_auth", "codex_skills", "gitconfig"])
        if extras.get("ssh"):
            extra_keys.append("ssh")

        for k in extra_keys:
            arc_prefix, host_path = EXTRA_ITEMS[k]
            if not host_path.exists():
                continue
            dst_base = stage / arc_prefix
            if host_path.is_dir():
                skip = {"node_modules", ".git", "__pycache__"} if k == "plugins" else None
                follow_links = k in ("skills", "agents_skills")
                _copytree_filtered(
                    host_path,
                    dst_base,
                    skip_dirs=skip,
                    skip_links=not follow_links,
                    follow_dir_links=follow_links,
                )
            else:
                dst_base.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(host_path, dst_base)
            included_extras.append(k)

        if extras.get("plugins"):
            manifest_txt = _collect_plugins_manifest()
            if manifest_txt:
                (stage / "plugins-manifest.txt").write_text(manifest_txt, encoding="utf-8")

        skills_dst = stage / EXTRA_ITEMS["skills"][0]
        agents_skills_dst = stage / EXTRA_ITEMS["agents_skills"][0]
        skills_count = sum(1 for p in skills_dst.iterdir() if p.is_dir()) if skills_dst.exists() else 0
        agents_skills_count = (
            sum(1 for p in agents_skills_dst.iterdir() if p.is_dir()) if agents_skills_dst.exists() else 0
        )

        external_mcp_deps = _detect_external_mcp_deps(stage)
        plugin_enabled = _collect_plugin_enabled_states() if extras.get("plugins") else {}
        source_plugins = _collect_source_plugins()
        manifest = {
            "version": 3,
            "app": APP_NAME,
            "machine": machine,
            "source_home": str(Path.home()),
            "source_agy_dir": str(agy_dir) if include_agy else "",
            "source_t3_dir": str(t3_dir) if t3_dir else "",
            "core_agy_included": include_agy,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "conversations_count": len(cls["top_ids"]),
            "active_subagents_count": len(cls["active_subagent_ids"]),
            "annotations_count": len(list((stage / "annotations").glob("*.pbtxt"))) if (stage / "annotations").exists() else 0,
            "t3_included": bool(t3_pack_meta.get("t3_included")),
            "t3_projects_count": int(t3_pack_meta.get("t3_projects") or 0),
            "t3_threads_count": int(t3_pack_meta.get("t3_threads") or 0),
            "opencode_included": bool(oc_pack_meta.get("opencode_included")),
            "opencode_sessions_count": int(oc_pack_meta.get("oc_sessions") or 0),
            "opencode_keys_count": int(oc_pack_meta.get("oc_keys") or 0),
            "pruned_summaries": pruned_summaries,
            "skipped_orphans": skipped_orphans,
            "included_extras": included_extras,
            "skills_count": skills_count,
            "agents_skills_count": agents_skills_count,
            "external_mcp_deps": external_mcp_deps,
            "plugin_enabled": plugin_enabled,
            "source_plugins": source_plugins,
            "titles_sample": dict(list(titles.items())[:25]),
        }
        (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        if zip_path.exists():
            zip_path.unlink()
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for root, _, files in os.walk(stage):
                for fn in files:
                    fp = Path(root) / fn
                    rel = fp.relative_to(stage).as_posix()
                    zf.write(fp, arcname=rel)
                    file_count += 1

    manifest["packed_files"] = file_count
    manifest["zip_size_mb"] = round(zip_path.stat().st_size / (1024 * 1024), 2)
    if log:
        extra = ""
        if pruned_summaries or skipped_orphans:
            extra = f"（已过滤已删除/孤儿索引 {pruned_summaries} 条，孤儿文件 {skipped_orphans} 处）"
        extra_note = f"，附加项：{','.join(included_extras)}" if included_extras else ""
        t3_note = f"，T3 线程 {manifest['t3_threads_count']} 个" if manifest["t3_included"] else ""
        oc_note = f"，OpenCode 会话 {manifest['opencode_sessions_count']} / 密钥 {manifest['opencode_keys_count']}" if manifest["opencode_included"] else ""
        log(
            f"打包完成：{file_count} 个文件，{manifest['zip_size_mb']} MB"
            f"（AGY 会话 {manifest['conversations_count']} 个，标题注解 {manifest['annotations_count']} 个{t3_note}{oc_note}{extra_note}）{extra}"
        )
    return manifest


def backup_local_state(agy_dir: Path) -> Path:
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dst_root = BACKUP_ROOT / ts
    dst_root.mkdir(parents=True, exist_ok=True)
    sum_src = agy_dir / SUMMARIES_DB
    if sum_src.exists():
        sqlite_online_backup(sum_src, dst_root / SUMMARIES_DB)
    for sub in ("annotations", "chapter_titles", CONVS_DIR):
        s_dir = agy_dir / sub
        if s_dir.exists():
            shutil.copytree(s_dir, dst_root / sub, dirs_exist_ok=True)
    return dst_root


def _normalize_shell_scripts_posix(scripts_dir: Path) -> int:
    """Convert CRLF line endings to LF and mark *.sh scripts executable on POSIX."""
    if os.name == "nt" or not scripts_dir.exists():
        return 0
    changed = 0
    for p in scripts_dir.rglob("*.sh"):
        if not p.is_file() or _is_link_or_junction(p):
            continue
        try:
            raw = p.read_bytes()
            if b"\r\n" in raw:
                p.write_bytes(raw.replace(b"\r\n", b"\n"))
            os.chmod(p, 0o755)
            changed += 1
        except OSError:
            pass
    return changed


def _checkpoint_and_clean_wal(db_path: Path) -> None:
    """Flush SQLite WAL safely into db_path and remove leftover sidecar files."""
    if not db_path.exists():
        return
    try:
        with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as con:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass
    for suffix in ("-wal", "-shm", "-journal"):
        side = db_path.with_name(db_path.name + suffix)
        if side.exists():
            try:
                side.unlink()
            except OSError:
                pass


def merge_summaries_db(remote_db: Path, local_db: Path, target_app_data_dir: str | None = None) -> tuple[int, int]:
    if not local_db.exists():
        local_db.parent.mkdir(parents=True, exist_ok=True)
        for suffix in ("-wal", "-shm", "-journal"):
            side = local_db.with_name(local_db.name + suffix)
            if side.exists():
                try:
                    side.unlink()
                except OSError:
                    pass
        shutil.copy2(remote_db, local_db)
        with contextlib.closing(sqlite3.connect(local_db)) as con:
            if target_app_data_dir:
                cols = {r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                if "app_data_dir" in cols:
                    con.execute("UPDATE conversation_summaries SET app_data_dir = ?", (target_app_data_dir,))
                    con.commit()
            cnt = con.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0]
        return cnt, 0

    _checkpoint_and_clean_wal(local_db)
    inserted = 0
    updated = 0
    with contextlib.closing(sqlite3.connect(local_db, timeout=30)) as l_con, contextlib.closing(
        sqlite3.connect(f"file:{remote_db.as_posix()}?mode=ro", uri=True, timeout=30)
    ) as r_con:
        l_cols = [r[1] for r in l_con.execute("PRAGMA table_info(conversation_summaries)").fetchall()]
        r_cols = [r[1] for r in r_con.execute("PRAGMA table_info(conversation_summaries)").fetchall()]
        common_cols = [c for c in l_cols if c in r_cols]
        col_list = ", ".join(f"`{c}`" for c in common_cols)
        placeholders = ", ".join("?" for _ in common_cols)
        update_assign = ", ".join(f"`{c}`=excluded.`{c}`" for c in common_cols if c != "conversation_id")

        idx_id = common_cols.index("conversation_id")
        idx_mtime = common_cols.index("last_modified_time")
        idx_app_dir = common_cols.index("app_data_dir") if "app_data_dir" in common_cols else -1

        local_times = dict(
            l_con.execute("SELECT conversation_id, last_modified_time FROM conversation_summaries").fetchall()
        )
        for row in r_con.execute(f"SELECT {col_list} FROM conversation_summaries").fetchall():
            cid = row[idx_id]
            r_time = str(row[idx_mtime] or "")
            if target_app_data_dir and idx_app_dir >= 0:
                row = list(row)
                row[idx_app_dir] = target_app_data_dir
                row = tuple(row)
            if cid not in local_times:
                l_con.execute(f"INSERT INTO conversation_summaries ({col_list}) VALUES ({placeholders})", row)
                inserted += 1
            elif r_time > str(local_times[cid] or ""):
                l_con.execute(
                    f"INSERT INTO conversation_summaries ({col_list}) VALUES ({placeholders}) "
                    f"ON CONFLICT(conversation_id) DO UPDATE SET {update_assign}",
                    row,
                )
                updated += 1

        l_tables = {r[0] for r in l_con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        r_tables = {r[0] for r in r_con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "conversation_parents" in l_tables and "conversation_parents" in r_tables:
            p_cols = [r[1] for r in l_con.execute("PRAGMA table_info(conversation_parents)").fetchall()]
            p_r_cols = [r[1] for r in r_con.execute("PRAGMA table_info(conversation_parents)").fetchall()]
            p_common = [c for c in p_cols if c in p_r_cols]
            if p_common:
                p_list = ", ".join(f"`{c}`" for c in p_common)
                p_ph = ", ".join("?" for _ in p_common)
                for prow in r_con.execute(f"SELECT {p_list} FROM conversation_parents").fetchall():
                    l_con.execute(f"INSERT OR IGNORE INTO conversation_parents ({p_list}) VALUES ({p_ph})", prow)

        if "conversations_fts" in l_tables:
            try:
                l_con.execute("INSERT INTO conversations_fts(conversations_fts) VALUES('rebuild')")
            except sqlite3.Error:
                pass

        l_con.commit()
    _checkpoint_and_clean_wal(local_db)
    return inserted, updated


def _zip_info_mtime(info: zipfile.ZipInfo) -> float:
    return dt.datetime(*info.date_time).timestamp()


def inspect_bundle(zip_path: Path) -> dict:
    """Inspect a sync .zip bundle without extracting it: reports included software & counts."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        manifest: dict = {}
        if "manifest.json" in names:
            try:
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            except Exception:
                manifest = {}

    has_agy = any(
        n == SUMMARIES_DB or n.startswith((f"{CONVS_DIR}/", "brain/", "annotations/", "chapter_titles/", "media_cas/"))
        for n in names
    )
    has_t3 = any(n.startswith("_t3/") for n in names)
    has_oc = any(n.startswith("_opencode/") for n in names)

    extra_group_prefixes = {
        "rules": ("_extra/gemini/GEMINI.md", "_extra/gemini/config/rules/"),
        "skills": ("_extra/gemini/config/skills/",),
        "agents_skills": ("_extra/agents/skills/",),
        "mcp": ("_extra/antigravity/mcp_config.json", "_extra/gemini/config/mcp_config.json"),
        "plugins": ("_extra/gemini/config/plugins/", "_extra/antigravity/plugin_data/"),
        "env": ("_extra/antigravity/scripts/", "_extra/gemini/config/hooks.json", "_extra/codex/", "_extra/home/gitconfig"),
        "ssh": ("_extra/home/ssh/",),
    }
    present_extras: list[str] = []
    for grp, prefs in extra_group_prefixes.items():
        if any(n == p or n.startswith(p) for n in names for p in prefs):
            present_extras.append(grp)

    return {
        "machine": str(manifest.get("machine") or ""),
        "created_at": str(manifest.get("created_at") or ""),
        "zip_size_mb": round(zip_path.stat().st_size / (1024 * 1024), 2) if zip_path.exists() else 0.0,
        "has_agy": has_agy,
        "conversations_count": int(manifest.get("conversations_count") or 0),
        "annotations_count": int(manifest.get("annotations_count") or 0),
        "has_t3": has_t3,
        "t3_projects_count": int(manifest.get("t3_projects_count") or 0),
        "t3_threads_count": int(manifest.get("t3_threads_count") or 0),
        "has_opencode": has_oc,
        "opencode_sessions_count": int(manifest.get("opencode_sessions_count") or 0),
        "opencode_keys_count": int(manifest.get("opencode_keys_count") or 0),
        "present_extras": present_extras,
    }


def _extra_group_for_key(key: str) -> str:
    if key in ("rules", "rules_dir"):
        return "rules"
    if key == "skills":
        return "skills"
    if key == "agents_skills":
        return "agents_skills"
    if key in ("mcp", "mcp_global"):
        return "mcp"
    if key in ("plugins", "powertools_settings"):
        return "plugins"
    if key in ("scripts", "hooks", "codex_config", "codex_auth", "codex_skills", "gitconfig"):
        return "env"
    if key == "ssh":
        return "ssh"
    return key


def apply_bundle(
    zip_path: Path,
    agy_dir: Path,
    force: bool = False,
    mirror: bool = False,
    log: LogFn | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    oc_config_dir: Path | None = None,
    selected_items: dict[str, bool] | None = None,
    codex_dir: Path | None = None,
    oc_desktop_dir: Path | None = None,
) -> dict:
    with zipfile.ZipFile(zip_path, "r") as zf_probe:
        names = zf_probe.namelist()
    has_agy = any(
        n == SUMMARIES_DB or n.startswith((f"{CONVS_DIR}/", "brain/", "annotations/", "chapter_titles/", "media_cas/"))
        for n in names
    )
    has_t3 = any(n.startswith("_t3/") for n in names)
    has_oc = any(n.startswith("_opencode/") for n in names)

    want_agy = True if selected_items is None else bool(selected_items.get("core_agy", False))
    want_t3 = True if selected_items is None else bool(selected_items.get("t3", False))
    want_oc = True if selected_items is None else bool(selected_items.get("opencode", False))

    will_agy = has_agy and want_agy
    will_t3 = has_t3 and want_t3
    will_oc = has_oc and want_oc

    if selected_items is not None:
        any_wanted_extra = any(
            any(n == p or n.startswith(p) for n in names)
            for k, (arc_p, _) in EXTRA_ITEMS.items()
            for p in (arc_p,)
            if selected_items.get(_extra_group_for_key(k), False)
        )
        if not (will_agy or will_t3 or will_oc or any_wanted_extra):
            raise RuntimeError("数据包中不包含当前已勾选的任何软件或部署项，未修改本机数据。")

    if will_agy:
        running = is_antigravity_running()
        if running and not force:
            raise RuntimeError(
                f"检测到 Antigravity 正在运行（{', '.join(running)}）。\n"
                "请先完全退出 Antigravity 再同步（避免 SQLite WAL 写入冲突），或勾选「忽略运行中检查」。"
            )
    if will_t3:
        t3_running = is_t3_running()
        if t3_running and not force:
            hint = "请先执行 `systemctl --user stop t3code.service`（或 `t3 service stop`）" if sys.platform.startswith("linux") else "请先完全退出 T3 Code"
            raise RuntimeError(
                f"检测到 T3 Code 正在运行（{', '.join(t3_running)}）。\n"
                f"{hint}后再恢复 T3 数据（避免 SQLite WAL 写入冲突），或勾选「忽略运行中检查」。"
            )
    if will_oc:
        oc_running = is_opencode_running()
        if oc_running and not force:
            raise RuntimeError(
                f"检测到 OpenCode 正在运行（{', '.join(oc_running)}）。\n"
                "请先完全退出 OpenCode（含 opencode-cli serve）后再恢复数据，或勾选「忽略运行中检查」。"
            )

    target_t3_dir = t3_dir or default_t3_dir()
    target_oc_data_dir = oc_data_dir or default_opencode_data_dir()
    target_oc_config_dir = oc_config_dir or default_opencode_config_dir()
    if will_agy:
        agy_dir.mkdir(parents=True, exist_ok=True)
        backup_dir = backup_local_state(agy_dir)
    else:
        backup_dir = BACKUP_ROOT / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_dir.mkdir(parents=True, exist_ok=True)
    if log:
        log(f"已自动备份将要变更的本机数据到：{backup_dir}")

    stats = {
        "conv_written": 0,
        "ann_written": 0,
        "brain_written": 0,
        "chapter_written": 0,
        "extra_written": 0,
        "mirror": mirror,
        "applied_extras": [],
        "pruned_extras": 0,
        "plugin_enabled_updated": 0,
        "t3_restored": False,
        "t3_projects": 0,
        "t3_threads": 0,
        "t3_files": 0,
        "t3_dir": str(target_t3_dir),
        "oc_restored": False,
        "oc_sessions": 0,
        "oc_keys": 0,
        "oc_files": 0,
        "oc_config_dir": str(target_oc_config_dir),
        "oc_data_dir": str(target_oc_data_dir),
        "checklist_path": "",
        "manual_logs": [],
        "manual_commands": [],
    }
    t3_restore_stats: dict[str, object] = {}
    oc_restore_stats: dict[str, object] = {}
    with tempfile.TemporaryDirectory(prefix="ai_sync_pull_") as tmp:
        extract_dir = Path(tmp) / "extracted"
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(extract_dir)
            infos = {i.filename: i for i in zf.infolist()}

        if will_agy:
            if mirror:
                if log:
                    log("同步模式：完全镜像覆盖本地 Antigravity（以远端为准）...")
                for sub in (CONVS_DIR, *SYNC_DIRS):
                    target = agy_dir / sub
                    if target.exists():
                        shutil.rmtree(target)
                    src_sub = extract_dir / sub
                    if src_sub.exists():
                        shutil.copytree(src_sub, target)
                stats["conv_written"] = len(list((agy_dir / CONVS_DIR).glob("*.db"))) if (agy_dir / CONVS_DIR).exists() else 0
                stats["ann_written"] = len(list((agy_dir / "annotations").glob("*.pbtxt"))) if (agy_dir / "annotations").exists() else 0

                remote_sum = extract_dir / SUMMARIES_DB
                if remote_sum.exists():
                    local_sum = agy_dir / SUMMARIES_DB
                    for suffix in ("-wal", "-shm", "-journal"):
                        side = local_sum.with_name(local_sum.name + suffix)
                        if side.exists():
                            side.unlink()
                    shutil.copy2(remote_sum, local_sum)
                    with contextlib.closing(sqlite3.connect(local_sum)) as con:
                        cols = {r[1] for r in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
                        if "app_data_dir" in cols:
                            con.execute("UPDATE conversation_summaries SET app_data_dir = ?", (agy_dir.name,))
                            con.commit()
                        stats["summary_inserted"] = con.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0]
                        stats["summary_updated"] = 0
            else:
                for rel_str, info in infos.items():
                    if rel_str in ("manifest.json", SUMMARIES_DB) or rel_str.startswith(("_extra/", "_t3/", "_opencode/")) or info.is_dir():
                        continue
                    src = extract_dir / rel_str
                    dst = agy_dir / rel_str
                    r_mtime = _zip_info_mtime(info)
                    should_copy = (not dst.exists()) or (r_mtime > dst.stat().st_mtime + 1.0)
                    if not should_copy:
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if rel_str.startswith(f"{CONVS_DIR}/") and dst.suffix == ".db":
                        for suffix in ("-wal", "-shm", "-journal"):
                            side = dst.with_name(dst.name + suffix)
                            if side.exists():
                                side.unlink()
                        stats["conv_written"] += 1
                    elif rel_str.startswith("annotations/"):
                        stats["ann_written"] += 1
                    elif rel_str.startswith("brain/"):
                        stats["brain_written"] += 1
                    elif rel_str.startswith("chapter_titles/"):
                        stats["chapter_written"] += 1
                    shutil.copy2(src, dst)
                    os.utime(dst, (r_mtime, r_mtime))

                remote_sum = extract_dir / SUMMARIES_DB
                if remote_sum.exists():
                    ins, upd = merge_summaries_db(remote_sum, agy_dir / SUMMARIES_DB, target_app_data_dir=agy_dir.name)
                    stats["summary_inserted"] = ins
                    stats["summary_updated"] = upd

        # Apply optional _extra & _t3 items if present in bundle
        manifest_data: dict = {}
        manifest_path = extract_dir / "manifest.json"
        if manifest_path.exists():
            try:
                manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                manifest_data = {}
        source_home = str(manifest_data.get("source_home") or "")
        source_t3_dir = str(manifest_data.get("source_t3_dir") or "")
        external_mcp_deps = manifest_data.get("external_mcp_deps") or _detect_external_mcp_deps(extract_dir)
        rewritten_mcp_files: list[str] = []
        node_env = _probe_node_env() if os.name != "nt" else {}
        target_home = str(Path.home())

        applied_extras: list[str] = []
        if will_t3:
            t3_restore_stats = _restore_t3_dir(
                extract_dir / "_t3",
                target_t3_dir,
                backup_dir=backup_dir,
                mirror=mirror,
                source_home=source_home,
                target_home=target_home,
                source_t3_dir=source_t3_dir,
                node_env=node_env,
                log=log,
                codex_dir=codex_dir,
            )
            if t3_restore_stats.get("restored"):
                applied_extras.append("t3")
                stats["t3_restored"] = True
                stats["t3_projects"] = int(t3_restore_stats.get("projects") or 0)
                stats["t3_threads"] = int(t3_restore_stats.get("threads") or 0)
                stats["t3_files"] = int(t3_restore_stats.get("files") or 0)
        if will_oc:
            oc_restore_stats = _restore_opencode_dir(
                extract_dir / "_opencode",
                target_oc_data_dir,
                target_oc_config_dir,
                backup_dir=backup_dir,
                mirror=mirror,
                source_home=source_home,
                target_home=target_home,
                log=log,
                codex_dir=codex_dir,
                oc_desktop_dir=oc_desktop_dir,
            )
            if oc_restore_stats.get("restored"):
                applied_extras.append("opencode")
                stats["oc_restored"] = True
                stats["oc_sessions"] = int(oc_restore_stats.get("sessions") or 0)
                stats["oc_keys"] = int(oc_restore_stats.get("keys") or 0)
                stats["oc_files"] = int(oc_restore_stats.get("files") or 0)
        plugin_names: list[str] = []
        skipped_links: set[str] = set()
        skipped_errors: list[str] = []
        for k, (arc_prefix, host_path) in EXTRA_ITEMS.items():
            if selected_items is not None and not selected_items.get(_extra_group_for_key(k), False):
                continue
            src_extra = extract_dir / arc_prefix
            if not src_extra.exists():
                continue
            applied_extras.append(k)
            if k == "plugins" and src_extra.is_dir():
                plugin_names = sorted(d.name for d in src_extra.iterdir() if d.is_dir())
            if src_extra.is_dir():
                if mirror and k in ("skills", "agents_skills", "plugins") and host_path.exists():
                    src_top_names = {p.name for p in src_extra.iterdir()}
                    pruned_here: list[str] = []
                    for child in list(host_path.iterdir()):
                        if child.name in src_top_names:
                            continue
                        if _is_link_or_junction(child):
                            skipped_links.add(f"{host_path.name}/{child.name}")
                            continue
                        dst_prune = backup_dir / "_pruned_extras" / k / child.name
                        try:
                            dst_prune.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(child), str(dst_prune))
                            stats["pruned_extras"] += 1
                            pruned_here.append(child.name)
                        except OSError as exc:
                            skipped_errors.append(f"{child}: {exc}")
                    if log and pruned_here:
                        sample_p = ", ".join(pruned_here[:6])
                        more_p = f" 等 {len(pruned_here)} 项" if len(pruned_here) > 6 else ""
                        log(f"[镜像精简] 已将 {host_path.name} 中多余的 {sample_p}{more_p} 移至备份目录。")
                for root, _, files in os.walk(src_extra):
                    rel_root = Path(root).relative_to(src_extra)
                    for fn in files:
                        sf = Path(root) / fn
                        df = host_path / rel_root / fn
                        if _has_link_inside(df, host_path):
                            top = rel_root.parts[0] if rel_root.parts else fn
                            skipped_links.add(f"{host_path.name}/{top}")
                            continue
                        try:
                            df.parent.mkdir(parents=True, exist_ok=True)
                            if df.exists():
                                try:
                                    os.chmod(df, stat.S_IWRITE | stat.S_IREAD)
                                except OSError:
                                    pass
                            shutil.copy2(sf, df)
                            stats["extra_written"] += 1
                        except OSError as exc:
                            skipped_errors.append(f"{df}: {exc}")
                # Fix SSH permissions on POSIX systems
                if k == "ssh" and os.name != "nt":
                    try:
                        os.chmod(host_path, 0o700)
                        for p in host_path.iterdir():
                            if p.is_file() and (p.name.startswith("id_") and not p.name.endswith(".pub")):
                                os.chmod(p, 0o600)
                            elif p.is_file() and p.name in ("config", "known_hosts"):
                                os.chmod(p, 0o600)
                    except OSError:
                        pass
            else:
                if _is_link_or_junction(host_path):
                    skipped_links.add(str(host_path))
                    continue
                try:
                    host_path.parent.mkdir(parents=True, exist_ok=True)
                    if host_path.exists():
                        try:
                            os.chmod(host_path, stat.S_IWRITE | stat.S_IREAD)
                        except OSError:
                            pass
                    shutil.copy2(src_extra, host_path)
                    stats["extra_written"] += 1
                except OSError as exc:
                    skipped_errors.append(f"{host_path}: {exc}")

        if "scripts" in applied_extras and os.name != "nt":
            sh_fixed = _normalize_shell_scripts_posix(EXTRA_ITEMS["scripts"][1])
            if log and sh_fixed:
                log(f"[POSIX 脚本适配] 已修正 {sh_fixed} 个 .sh 脚本为 LF 换行并添加可执行权限。")
        if "hooks" in applied_extras:
            _rewrite_home_in_text_file(EXTRA_ITEMS["hooks"][1], source_home, target_home)
        if "codex_auth" in applied_extras and os.name != "nt":
            try:
                os.chmod(EXTRA_ITEMS["codex_auth"][1], 0o600)
            except OSError:
                pass

        mcp_targets = _collect_all_local_mcp_files() if (
            "mcp" in applied_extras or "mcp_global" in applied_extras or "plugins" in applied_extras
        ) else []
        created_data_dirs: list[str] = []
        for mp in mcp_targets:
            modified, cdirs = _rewrite_home_in_mcp_file(mp, source_home, target_home, node_env=node_env)
            if modified:
                rewritten_mcp_files.append(str(mp))
            created_data_dirs.extend(cdirs)
        created_data_dirs = sorted(set(created_data_dirs))

        daemon_dropin_updated = False
        if sys.platform.startswith("linux") and (will_agy or "mcp" in applied_extras or "mcp_global" in applied_extras or "plugins" in applied_extras):
            _, daemon_dropin_updated = _ensure_linux_daemon_dropin(
                npm_prefix=str(node_env.get("npm_prefix") or ""), log=log
            )

        if log and skipped_links:
            log(f"已跳过本机符号链接/目录联接（避免覆盖受保护目录）：{', '.join(sorted(skipped_links))}")
        if log and skipped_errors:
            sample = "; ".join(skipped_errors[:3])
            more = f" 等共 {len(skipped_errors)} 处" if len(skipped_errors) > 3 else ""
            log(f"[警告] 部分附加文件无写入权限已跳过：{sample}{more}")

        if log and ("skills" in applied_extras or "agents_skills" in applied_extras):
            for sk in ("skills", "agents_skills"):
                if sk in applied_extras:
                    sk_dir = EXTRA_ITEMS[sk][1]
                    local_cnt = sum(1 for p in sk_dir.iterdir() if p.is_dir()) if sk_dir.exists() else 0
                    src_cnt = manifest_data.get(f"{sk}_count")
                    cnt_note = f"（源包 {src_cnt} 个 → 本机共 {local_cnt} 个，保留本机独有技能）" if src_cnt is not None else f"（本机共 {local_cnt} 个）"
                    log(f"[Skills 增量合并] {sk_dir} {cnt_note}")

        pm_src = extract_dir / "plugins-manifest.txt"
        if pm_src.exists() and "plugins" in applied_extras:
            agy_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(pm_src, agy_dir / "plugins-manifest.txt")

        plugin_enabled = manifest_data.get("plugin_enabled")
        if isinstance(plugin_enabled, dict) and plugin_enabled and "plugins" in applied_extras:
            upd_cnt, _ = _apply_plugin_enabled_states(plugin_enabled, backup_dir=backup_dir, log=log)
            stats["plugin_enabled_updated"] = upd_cnt

    mcp_verify = _verify_mcp_configs_after_import(mcp_targets, log=log) if (
        "mcp" in applied_extras or "mcp_global" in applied_extras or "plugins" in applied_extras or rewritten_mcp_files
    ) else {}

    need_agy_env_checks = will_agy or any(
        k in applied_extras for k in ("rules", "rules_dir", "skills", "agents_skills", "mcp", "mcp_global", "plugins")
    )
    missing_runtimes, present_runtimes = _check_missing_runtimes() if need_agy_env_checks else ([], [])
    source_plugins = manifest_data.get("source_plugins") if isinstance(manifest_data.get("source_plugins"), dict) else {}
    missing_plugins = _detect_missing_plugins(source_plugins) if "plugins" in applied_extras or will_agy else []
    stats["missing_runtimes"] = [r["cmd"] for r in missing_runtimes]
    stats["missing_plugins"] = [str(p["name"]) for p in missing_plugins if p.get("enabled", True)]
    stats["applied_extras"] = applied_extras
    stats["rewritten_mcp_files"] = rewritten_mcp_files
    stats["created_data_dirs"] = created_data_dirs
    stats["mcp_verify"] = mcp_verify
    if log:
        mode_lbl = "镜像覆盖" if mirror else "增量合并"
        extra_str = f"，附加项文件 {stats['extra_written']}" if stats["extra_written"] else ""
        t3_str = f"，T3 线程 {stats['t3_threads']}（{stats['t3_files']} 文件）" if stats["t3_restored"] else ""
        oc_str = f"，OpenCode 会话 {stats['oc_sessions']} / 密钥 {stats['oc_keys']}（{stats['oc_files']} 文件）" if stats["oc_restored"] else ""
        prune_str = f"，精简移除 {stats['pruned_extras']} 项" if stats["pruned_extras"] else ""
        log(
            f"{mode_lbl}完成：AGY 会话库 {stats['conv_written']}，标题注解 {stats['ann_written']}，"
            f"附件 {stats['brain_written']}，索引新增/总数 {stats.get('summary_inserted', 0)} / 更新 {stats.get('summary_updated', 0)}{t3_str}{oc_str}{extra_str}{prune_str}。"
        )
    rules_platform_warning = ""
    if "rules" in applied_extras and os.name != "nt":
        rules_path = EXTRA_ITEMS["rules"][1]
        src_is_win = bool(source_home and re.match(r"^[A-Za-z]:", source_home.strip()))
        has_win_rules = False
        if rules_path.exists():
            try:
                rtxt = rules_path.read_text(encoding="utf-8", errors="replace")
                has_win_rules = any(tok in rtxt for tok in ("PowerShell 5.1", "C:\\", "scoop\\apps"))
            except OSError:
                pass
        if src_is_win or has_win_rules:
            rules_platform_warning = (
                f"已从 Windows 同步全局规则到 {rules_path}，其中可能包含 PowerShell 或 Windows 路径约束，请按当前系统核对调整。"
            )
            if log:
                log(f"[跨平台提醒] {rules_platform_warning}")
            stats["manual_logs"].append(rules_platform_warning)
    if applied_extras or missing_runtimes or missing_plugins or rewritten_mcp_files or daemon_dropin_updated:
        checklist_path, manual_logs, manual_commands = _write_migration_checklist(
            agy_dir,
            applied_extras,
            plugin_names,
            log,
            external_mcp_deps=external_mcp_deps,
            source_home=source_home,
            rewritten_mcp_files=rewritten_mcp_files,
            created_data_dirs=created_data_dirs,
            node_env=node_env,
            daemon_dropin_updated=daemon_dropin_updated,
            mcp_verify=mcp_verify,
            missing_runtimes=missing_runtimes,
            present_runtimes=present_runtimes,
            missing_plugins=missing_plugins,
            t3_stats=t3_restore_stats,
            oc_stats=oc_restore_stats,
        )
        stats["checklist_path"] = str(checklist_path)
        if rules_platform_warning and rules_platform_warning not in manual_logs:
            manual_logs = [rules_platform_warning, *manual_logs]
        stats["manual_logs"] = manual_logs
        stats["manual_commands"] = manual_commands
    if not applied_extras and log:
        log("提示：本次仅同步了 Antigravity 核心会话数据；如需同步 T3 Code / 插件 / Skills / MCP / 规则，请在界面勾选对应项后再同步。")
    if not applied_extras and not missing_runtimes and not missing_plugins and log:
        log("请重启 Antigravity / T3 Code 以加载同步后的会话与配置。")
    return stats


# ---------------------------------------------------------------------------
# LAN / Tailscale HTTP server & client
# ---------------------------------------------------------------------------

class _ReusableTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class SyncShareServer:
    def __init__(
        self,
        agy_dir: Path,
        machine: str,
        port: int = DEFAULT_PORT,
        token: str = "",
        log: LogFn | None = None,
        t3_dir: Path | None = None,
        oc_data_dir: Path | None = None,
        oc_config_dir: Path | None = None,
    ):
        self.agy_dir = agy_dir
        self.t3_dir = t3_dir
        self.oc_data_dir = oc_data_dir
        self.oc_config_dir = oc_config_dir
        self.machine = machine
        self.port = port
        self.token = token.strip()
        self.log = log
        self._httpd: _ReusableTCPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._httpd is not None

    def start(self) -> None:
        if self._httpd is not None:
            return
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _check_auth(self) -> bool:
                if not parent.token:
                    return True
                got = self.headers.get("X-AiSync-Token") or self.headers.get("X-Agy-Token", "")
                if not got:
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    got = qs.get("token", [""])[0]
                if got != parent.token:
                    self.send_error(403, "Invalid sync token")
                    return False
                return True

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if not self._check_auth():
                    return
                if parsed.path == "/api/info":
                    info = inspect_agy_dir(parent.agy_dir)
                    info["app"] = APP_NAME
                    info["machine"] = parent.machine
                    info["ips"] = get_local_ips()
                    info["port"] = parent.port
                    info["t3"] = inspect_t3_dir(parent.t3_dir)
                    info["opencode"] = inspect_opencode_dir(
                        parent.oc_data_dir or default_opencode_data_dir(),
                        parent.oc_config_dir or default_opencode_config_dir(),
                    )
                    body = json.dumps(info, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif parsed.path == "/api/bundle":
                    qs = urllib.parse.parse_qs(parsed.query)
                    if "extras" in qs:
                        raw_extras = qs.get("extras", [""])[0]
                        req_extras = {k: True for k in raw_extras.split(",") if k.strip()}
                        req_extras["core_agy"] = req_extras.get("core_agy", False)
                    else:
                        req_extras = {}
                    if parent.log:
                        sel_list = [k for k, v in req_extras.items() if v] if "extras" in qs else ["core_agy(legacy)"]
                        parent.log(f"[局域网服务] 收到来自 {self.client_address[0]} 的请求，同步范围：{', '.join(sel_list) or '空'}")
                    with tempfile.TemporaryDirectory(prefix="ai_sync_srv_") as tmp:
                        zp = Path(tmp) / f"{BUNDLE_PREFIX}-{parent.machine}.zip"
                        build_bundle(
                            parent.agy_dir,
                            zp,
                            parent.machine,
                            extras=req_extras,
                            log=parent.log,
                            t3_dir=parent.t3_dir,
                            oc_data_dir=parent.oc_data_dir,
                            oc_config_dir=parent.oc_config_dir,
                        )
                        size = zp.stat().st_size
                        self.send_response(200)
                        self.send_header("Content-Type", "application/zip")
                        self.send_header("Content-Length", str(size))
                        self.send_header("Content-Disposition", f'attachment; filename="{zp.name}"')
                        self.end_headers()
                        with zp.open("rb") as f:
                            shutil.copyfileobj(f, self.wfile, length=1024 * 1024)
                    if parent.log:
                        parent.log(f"[局域网服务] 已发送给 {self.client_address[0]}。")
                else:
                    self.send_error(404, "Not found")

            def log_message(self, format: str, *args) -> None:
                return  # Silence stdout logs

        self._httpd = _ReusableTCPServer(("0.0.0.0", self.port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        if self.log:
            self.log(f"局域网/Tailscale 共享服务已启动：端口 {self.port}")

    def stop(self, wait_timeout: float = 2.0) -> None:
        httpd = self._httpd
        self._httpd = None
        self._thread = None
        if httpd is None:
            return

        def _do_stop() -> None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass

        stopper = threading.Thread(target=_do_stop, daemon=True)
        stopper.start()
        stopper.join(timeout=max(0.1, wait_timeout))
        if stopper.is_alive():
            try:
                httpd.server_close()
            except Exception:
                pass
        if self.log:
            self.log("局域网/Tailscale 共享服务已停止。")


def normalize_peer_url(peer: str, default_port: int = DEFAULT_PORT) -> str:
    s = peer.strip().rstrip("/")
    if not s:
        raise ValueError("请输入对方 IP 地址（Tailscale 或局域网 IP）")
    if not s.startswith(("http://", "https://")):
        if ":" not in s:
            s = f"{s}:{default_port}"
        s = f"http://{s}"
    return s


def fetch_peer_info(peer: str, token: str = "", timeout: int = 8) -> dict:
    base = normalize_peer_url(peer)
    req = urllib.request.Request(f"{base}/api/info")
    if token.strip():
        req.add_header("X-AiSync-Token", token.strip())
        req.add_header("X-Agy-Token", token.strip())
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_and_apply_from_peer(
    peer: str,
    agy_dir: Path,
    token: str = "",
    force: bool = False,
    mirror: bool = False,
    extras: dict[str, bool] | None = None,
    log: LogFn | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    oc_config_dir: Path | None = None,
) -> dict:
    base = normalize_peer_url(peer)
    extra_keys = [k for k, v in (extras or {}).items() if v]
    url = f"{base}/api/bundle?extras={urllib.parse.quote(','.join(extra_keys))}"
    if log:
        log(f"正在从 {base} 下载数据包（请求项：{', '.join(extra_keys) or '无'}）...")
    req = urllib.request.Request(url)
    if token.strip():
        req.add_header("X-AiSync-Token", token.strip())
        req.add_header("X-Agy-Token", token.strip())

    with tempfile.TemporaryDirectory(prefix="ai_sync_dl_") as tmp:
        zp = Path(tmp) / "peer-bundle.zip"
        with urllib.request.urlopen(req, timeout=180) as resp:
            total = int(resp.headers.get("Content-Length", "0") or 0)
            read_bytes = 0
            with zp.open("wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    read_bytes += len(chunk)
            if log:
                mb = round(read_bytes / (1024 * 1024), 2)
                if total:
                    log(f"下载完成：{mb} MB / {round(total / (1024 * 1024), 2)} MB")
                else:
                    log(f"下载完成：{mb} MB")
        return apply_bundle(
            zp,
            agy_dir,
            force=force,
            mirror=mirror,
            log=log,
            t3_dir=t3_dir,
            oc_data_dir=oc_data_dir,
            oc_config_dir=oc_config_dir,
            selected_items=extras,
        )
