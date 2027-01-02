"""Same-host multi-agent operations: skill sync, T3/OpenCode cleanup, and lean session handoff export."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Callable

import sync_core as core

LogFn = Callable[[str], None]

HANDOFF_DIR = Path.home() / ".ai-sync" / "handoff"

SKILL_AGENT_ORDER: tuple[tuple[str, str], ...] = (
    ("agents", "共用 Skills (~/.agents/skills)"),
    ("gemini", "Antigravity (~/.gemini/config/skills)"),
    ("claude", "Claude (~/.claude/skills)"),
    ("codex", "Codex / T3 (~/.codex/skills)"),
    ("opencode", "OpenCode (~/.config/opencode/skills)"),
    ("deepseek", "DeepSeek (~/.deepseek/skills)"),
)


def _desktop_app_data_roots(home: Path) -> list[Path]:
    roots: list[Path] = []
    if os.name == "nt":
        for env_key in ("APPDATA", "LOCALAPPDATA"):
            val = os.environ.get(env_key, "").strip()
            if val:
                roots.append(Path(val))
    elif sys.platform == "darwin":
        roots.append(home / "Library" / "Application Support")
    else:
        roots.extend([home / ".config", home / ".local" / "share"])
    return roots


def detect_agent_variant_dirs(agent: str, home: Path | None = None) -> list[Path]:
    """Return existing CLI + Desktop directories for Claude, Codex, or DeepSeek."""
    h = home or Path.home()
    candidates: list[Path] = []
    if agent == "claude":
        candidates.extend([h / ".claude", h / ".config" / "claude", h / ".local" / "share" / "claude"])
        for root in _desktop_app_data_roots(h):
            candidates.extend([root / "Claude", root / "claude-desktop", root / "Claude Code"])
    elif agent == "codex":
        env_codex = os.environ.get("CODEX_HOME", "").strip()
        if env_codex:
            candidates.append(Path(env_codex).expanduser())
        candidates.extend([h / ".codex", h / ".config" / "codex", h / ".local" / "share" / "codex"])
        for root in _desktop_app_data_roots(h):
            candidates.extend([root / "Codex", root / "OpenAI Codex"])
    elif agent == "deepseek":
        candidates.extend([
            h / ".deepseek",
            h / ".config" / "deepseek",
            h / ".local" / "share" / "deepseek",
            h / ".deepseek-cli",
        ])
        for root in _desktop_app_data_roots(h):
            candidates.extend([root / "DeepSeek", root / "deepseek-desktop", root / "DeepSeek Harness"])
    seen: set[str] = set()
    existing: list[Path] = []
    for p in candidates:
        if not p.exists():
            continue
        key = os.path.normcase(str(p.resolve(strict=False)))
        if key not in seen:
            seen.add(key)
            existing.append(p)
    return existing


def get_skill_dirs(home: Path | None = None) -> dict[str, Path]:
    h = home or Path.home()
    ds_skill = h / ".deepseek" / "skills"
    if not ds_skill.exists() and (h / ".config" / "deepseek" / "skills").exists():
        ds_skill = h / ".config" / "deepseek" / "skills"
    return {
        "agents": h / ".agents" / "skills",
        "gemini": h / ".gemini" / "config" / "skills",
        "claude": h / ".claude" / "skills",
        "codex": h / ".codex" / "skills",
        "opencode": h / ".config" / "opencode" / "skills",
        "deepseek": ds_skill,
    }


def _list_skill_entries(path: Path) -> dict[str, Path]:
    """Return {name: path} for top-level skill directories/links (skipping hidden dirs like .system)."""
    if not path.exists():
        return {}
    out: dict[str, Path] = {}
    for child in sorted(path.iterdir(), key=lambda p: p.name.lower()):
        if child.name.startswith("."):
            continue
        if child.is_dir() or core._is_link_or_junction(child):
            out[child.name] = child
    return out


def inspect_skill_dirs(home: Path | None = None) -> dict[str, dict[str, object]]:
    dirs = get_skill_dirs(home)
    result: dict[str, dict[str, object]] = {}
    for key, label in SKILL_AGENT_ORDER:
        p = dirs[key]
        entries = _list_skill_entries(p)
        links = sum(1 for ep in entries.values() if core._is_link_or_junction(ep))
        result[key] = {
            "key": key,
            "label": label,
            "path": str(p),
            "exists": p.exists(),
            "count": len(entries),
            "links": links,
        }
    return result


def _remove_link_or_backup(target: Path, backup_dir: Path, key: str) -> bool:
    """Safely remove a symlink/junction, or move a real directory into backup_dir."""
    if not target.exists() and not core._is_link_or_junction(target):
        return False
    if core._is_link_or_junction(target):
        try:
            if os.name == "nt":
                os.rmdir(target)
            else:
                target.unlink()
            return True
        except OSError:
            target.unlink(missing_ok=True)
            return True
    dst_bak = backup_dir / key / target.name
    dst_bak.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(target), str(dst_bak))
    return True


def _create_dir_link(src: Path, dst: Path) -> None:
    if os.name == "nt":
        res = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(dst), str(src)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if res.returncode != 0:
            raise OSError(f"mklink /J failed: {res.stderr.strip() or res.stdout.strip()}")
    else:
        os.symlink(str(src), str(dst), target_is_directory=True)


def sync_skills_across_agents(
    source_key: str,
    target_keys: list[str],
    mode: str = "link",
    home: Path | None = None,
    log: LogFn | None = None,
) -> dict[str, object]:
    """Sync all skills from source_key directory to each target_key directory."""
    dirs = get_skill_dirs(home)
    if source_key not in dirs:
        raise ValueError(f"未知的源目录：{source_key}")
    src_root = dirs[source_key]
    if not src_root.exists():
        raise ValueError(f"源 Skills 目录不存在：{src_root}")

    src_entries = _list_skill_entries(src_root)
    if not src_entries:
        raise ValueError(f"源目录中未找到任何 Skill：{src_root}")

    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = core.BACKUP_ROOT / f"skills-{ts}"
    stats: dict[str, object] = {
        "source": str(src_root),
        "source_count": len(src_entries),
        "mode": mode,
        "linked": 0,
        "copied": 0,
        "skipped_same": 0,
        "backed_up": 0,
        "errors": [],
        "backup_dir": "",
    }

    for tk in target_keys:
        if tk == source_key or tk not in dirs:
            continue
        dst_root = dirs[tk]
        dst_root.mkdir(parents=True, exist_ok=True)
        for name, s_path in src_entries.items():
            d_path = dst_root / name
            try:
                src_real = s_path.resolve(strict=False)
                if d_path.exists() and d_path.resolve(strict=False) == src_real:
                    if mode == "link" and core._is_link_or_junction(d_path):
                        stats["skipped_same"] = int(stats["skipped_same"]) + 1
                        continue
                if d_path.exists() or core._is_link_or_junction(d_path):
                    was_real = not core._is_link_or_junction(d_path)
                    _remove_link_or_backup(d_path, backup_dir, tk)
                    if was_real:
                        stats["backed_up"] = int(stats["backed_up"]) + 1
                        stats["backup_dir"] = str(backup_dir)
                if mode == "link":
                    try:
                        _create_dir_link(src_real, d_path)
                        stats["linked"] = int(stats["linked"]) + 1
                    except OSError:
                        core._copytree_filtered(src_real, d_path, skip_dirs={".git", "__pycache__"}, skip_links=False)
                        stats["copied"] = int(stats["copied"]) + 1
                else:
                    core._copytree_filtered(src_real, d_path, skip_dirs={".git", "__pycache__"}, skip_links=False)
                    stats["copied"] = int(stats["copied"]) + 1
            except Exception as exc:
                stats["errors"].append(f"{tk}/{name}: {exc}")  # type: ignore[union-attr]
        if log:
            log(f"[Skill 同步] {source_key} → {tk} ({dst_root}) 已处理 {len(src_entries)} 个技能（模式：{mode}）")
    return stats


def preview_skill_diff(
    source_key: str,
    target_keys: list[str],
    home: Path | None = None,
) -> dict[str, dict[str, list[str]]]:
    """Read-only diff of source skills vs each target: missing, conflict_real, already_linked."""
    dirs = get_skill_dirs(home)
    if source_key not in dirs:
        return {}
    src_entries = _list_skill_entries(dirs[source_key])
    out: dict[str, dict[str, list[str]]] = {}
    for tk in target_keys:
        if tk == source_key or tk not in dirs:
            continue
        dst_root = dirs[tk]
        missing: list[str] = []
        conflict_real: list[str] = []
        already_linked: list[str] = []
        for name, s_path in src_entries.items():
            d_path = dst_root / name
            if not d_path.exists() and not core._is_link_or_junction(d_path):
                missing.append(name)
            elif core._is_link_or_junction(d_path) and d_path.resolve(strict=False) == s_path.resolve(strict=False):
                already_linked.append(name)
            else:
                conflict_real.append(name)
        out[tk] = {
            "missing": missing,
            "conflict_real": conflict_real,
            "already_linked": already_linked,
        }
    return out


# ---------------------------------------------------------------------------
# T3 Code & OpenCode orphan/deleted session cleanup
# ---------------------------------------------------------------------------

def _is_fts_shadow_or_virtual(name: str) -> bool:
    low = name.lower()
    if low == "sqlite_sequence":
        return True
    return any(
        tag in low
        for tag in ("_search_config", "_search_data", "_search_docsize", "_search_idx", "_search_content")
    )


def find_t3_orphans(t3_dir: Path) -> dict[str, object]:
    db_path = t3_dir / core.T3_DB_REL
    if not db_path.exists():
        return {"exists": False, "deleted_threads": 0, "legacy_deleted_threads": 0, "deleted_projects": 0}
    del_v2 = 0
    del_v1 = 0
    del_proj = 0
    try:
        with contextlib.closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "orchestration_v2_projection_threads" in tables:
                del_v2 = con.execute(
                    "SELECT COUNT(*) FROM orchestration_v2_projection_threads WHERE deleted_at IS NOT NULL"
                ).fetchone()[0]
            if "projection_threads" in tables:
                del_v1 = con.execute(
                    "SELECT COUNT(*) FROM projection_threads WHERE deleted_at IS NOT NULL"
                ).fetchone()[0]
            if "projection_projects" in tables:
                del_proj = con.execute(
                    "SELECT COUNT(*) FROM projection_projects WHERE deleted_at IS NOT NULL"
                ).fetchone()[0]
    except sqlite3.Error as exc:
        return {"exists": True, "error": str(exc), "deleted_threads": 0, "legacy_deleted_threads": 0, "deleted_projects": 0}
    return {
        "exists": True,
        "deleted_threads": int(del_v2),
        "legacy_deleted_threads": int(del_v1),
        "deleted_projects": int(del_proj),
    }


def cleanup_t3_orphans(
    t3_dir: Path,
    force: bool = False,
    auto_restart: bool = False,
    log: LogFn | None = None,
) -> dict[str, int]:
    running = core.is_t3_running()
    was_running = bool(running)
    if running and auto_restart:
        core.stop_t3(log=log)
    elif running and not force:
        raise RuntimeError(f"检测到 T3 Code 正在运行（{', '.join(running)}），请先停止后再清理。")
    db_path = t3_dir / core.T3_DB_REL
    if not db_path.exists():
        raise FileNotFoundError(f"未找到 T3 数据库：{db_path}")

    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = core.BACKUP_ROOT / f"t3-cleanup-{ts}"
    core.backup_t3_state(t3_dir, backup_dir)
    if log:
        log(f"[T3 清理] 已自动备份到 {backup_dir}")

    core._checkpoint_and_clean_wal(db_path)
    removed_threads = 0
    removed_rows = 0
    removed_projects = 0

    with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as con:
        all_tables = {
            r[0]: (r[1] or "")
            for r in con.execute("SELECT name, sql FROM sqlite_master WHERE type='table'").fetchall()
        }
        del_ids: set[str] = set()
        if "orchestration_v2_projection_threads" in all_tables:
            for (tid,) in con.execute(
                "SELECT thread_id FROM orchestration_v2_projection_threads WHERE deleted_at IS NOT NULL"
            ).fetchall():
                del_ids.add(str(tid))
        if "projection_threads" in all_tables:
            for (tid,) in con.execute("SELECT thread_id FROM projection_threads WHERE deleted_at IS NOT NULL").fetchall():
                del_ids.add(str(tid))

        removed_threads = len(del_ids)
        if del_ids:
            # Build ordered list of real non-FTS tables containing thread_id
            thread_tables: list[str] = []
            for tname, sql in all_tables.items():
                if _is_fts_shadow_or_virtual(tname) or sql.upper().startswith("CREATE VIRTUAL TABLE"):
                    continue
                if tname in ("orchestration_v2_projection_threads", "projection_threads"):
                    continue
                cols = {r[1] for r in con.execute(f'PRAGMA table_info("{tname}")').fetchall()}
                if "thread_id" in cols:
                    thread_tables.append(tname)

            # Delete leaf tables before aggregate/count tables to stay clean with T3 DELETE triggers
            priority_first = (
                "orchestration_v2_projection_turn_items",
                "orchestration_v2_projection_messages",
                "orchestration_v2_projection_runs",
            )
            priority_last = (
                "orchestration_v2_projection_turn_item_counts",
                "orchestration_v2_projection_thread_item_counts",
                "orchestration_v2_projection_turn_item_ordinal_buckets",
            )
            ordered_tables = (
                [t for t in priority_first if t in thread_tables]
                + [t for t in thread_tables if t not in priority_first and t not in priority_last]
                + [t for t in priority_last if t in thread_tables]
            )

            id_list = list(del_ids)
            for start in range(0, len(id_list), 200):
                chunk = id_list[start:start + 200]
                ph = ", ".join("?" for _ in chunk)
                for tname in ordered_tables:
                    cur = con.execute(f'DELETE FROM "{tname}" WHERE thread_id IN ({ph})', chunk)
                    removed_rows += max(0, cur.rowcount)
                for parent_t in ("orchestration_v2_projection_threads", "projection_threads"):
                    if parent_t in all_tables:
                        con.execute(f'DELETE FROM "{parent_t}" WHERE thread_id IN ({ph})', chunk)

        if "projection_projects" in all_tables:
            cur = con.execute("DELETE FROM projection_projects WHERE deleted_at IS NOT NULL")
            removed_projects = max(0, cur.rowcount)

        # Rebuild FTS indexes if present so deleted messages disappear from search
        for fts in ("orchestration_v2_message_search", "orchestration_v2_message_cjk_search"):
            if fts in all_tables:
                try:
                    con.execute(f'INSERT INTO "{fts}"("{fts}") VALUES(\'rebuild\')')
                except sqlite3.Error:
                    pass
        con.commit()

    with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as con:
        try:
            con.execute("VACUUM")
        except sqlite3.Error:
            pass
    core._checkpoint_and_clean_wal(db_path)

    if log:
        log(f"[T3 清理完成] 已移除已删除线程 {removed_threads} 个（关联行 {removed_rows} 条）、已删除项目 {removed_projects} 个。")
    if auto_restart and was_running:
        try:
            core.start_t3(log=log)
        except Exception as exc:
            if log:
                log(f"[警告] T3 清理完成，但自动拉起失败：{exc}")
    return {
        "removed_threads": removed_threads,
        "removed_rows": removed_rows,
        "removed_projects": removed_projects,
    }


def find_opencode_orphans(oc_data_dir: Path) -> dict[str, object]:
    db_path = oc_data_dir / core.OPENCODE_DB_NAME
    log_dir = oc_data_dir / "log"
    log_files = [p for p in log_dir.rglob("*") if p.is_file()] if log_dir.exists() else []
    log_mb = round(sum(p.stat().st_size for p in log_files) / (1024 * 1024), 2) if log_files else 0.0
    if not db_path.exists():
        return {
            "exists": False,
            "orphan_messages": 0,
            "orphan_parts": 0,
            "orphan_blobs": 0,
            "orphan_blobs_v2": 0,
            "log_files": len(log_files),
            "log_mb": log_mb,
        }
    orphan_msgs = 0
    orphan_parts = 0
    orphan_blobs = 0
    orphan_blobs_v2 = 0
    try:
        with contextlib.closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if {"session_v2", "session_message"}.issubset(tables):
                orphan_msgs = con.execute(
                    "SELECT COUNT(*) FROM session_message WHERE session_id NOT IN (SELECT id FROM session_v2)"
                ).fetchone()[0]
            if {"session_v2", "session_part"}.issubset(tables):
                orphan_parts = con.execute(
                    "SELECT COUNT(*) FROM session_part WHERE session_id NOT IN (SELECT id FROM session_v2)"
                ).fetchone()[0]
            if {"blob", "blob_ref"}.issubset(tables):
                orphan_blobs = con.execute(
                    "SELECT COUNT(*) FROM blob WHERE hash NOT IN (SELECT DISTINCT hash FROM blob_ref)"
                ).fetchone()[0]
            if {"blob_v2", "blob_ref_v2"}.issubset(tables):
                orphan_blobs_v2 = con.execute(
                    "SELECT COUNT(*) FROM blob_v2 WHERE id NOT IN (SELECT DISTINCT blob_id FROM blob_ref_v2)"
                ).fetchone()[0]
    except sqlite3.Error as exc:
        return {
            "exists": True,
            "error": str(exc),
            "orphan_messages": 0,
            "orphan_parts": 0,
            "orphan_blobs": 0,
            "orphan_blobs_v2": 0,
            "log_files": len(log_files),
            "log_mb": log_mb,
        }
    return {
        "exists": True,
        "orphan_messages": int(orphan_msgs),
        "orphan_parts": int(orphan_parts),
        "orphan_blobs": int(orphan_blobs),
        "orphan_blobs_v2": int(orphan_blobs_v2),
        "log_files": len(log_files),
        "log_mb": log_mb,
    }


def cleanup_opencode_orphans(
    oc_data_dir: Path,
    force: bool = False,
    auto_restart: bool = False,
    log: LogFn | None = None,
) -> dict[str, int]:
    running = core.is_opencode_running()
    was_running = bool(running)
    if running and auto_restart:
        core.stop_opencode(log=log)
    elif running and not force:
        raise RuntimeError(f"检测到 OpenCode 正在运行（{', '.join(running)}），请先退出后再清理。")
    db_path = oc_data_dir / core.OPENCODE_DB_NAME
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = core.BACKUP_ROOT / f"opencode-cleanup-{ts}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        core.sqlite_online_backup(db_path, backup_dir / core.OPENCODE_DB_NAME)

    removed_msgs = 0
    removed_parts = 0
    removed_blobs = 0
    removed_logs = 0

    if db_path.exists():
        core._checkpoint_and_clean_wal(db_path)
        with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if {"session_v2", "session_part"}.issubset(tables):
                removed_parts = max(
                    0, con.execute("DELETE FROM session_part WHERE session_id NOT IN (SELECT id FROM session_v2)").rowcount
                )
            if {"session_v2", "session_message"}.issubset(tables):
                removed_msgs = max(
                    0, con.execute("DELETE FROM session_message WHERE session_id NOT IN (SELECT id FROM session_v2)").rowcount
                )
            if {"blob", "blob_ref"}.issubset(tables):
                removed_blobs += max(
                    0, con.execute("DELETE FROM blob WHERE hash NOT IN (SELECT DISTINCT hash FROM blob_ref)").rowcount
                )
            if {"blob_v2", "blob_ref_v2"}.issubset(tables):
                removed_blobs += max(
                    0, con.execute("DELETE FROM blob_v2 WHERE id NOT IN (SELECT DISTINCT blob_id FROM blob_ref_v2)").rowcount
                )
            con.commit()
        with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as con:
            try:
                con.execute("VACUUM")
            except sqlite3.Error:
                pass
        core._checkpoint_and_clean_wal(db_path)

    log_dir = oc_data_dir / "log"
    if log_dir.exists():
        for p in list(log_dir.rglob("*")):
            if p.is_file():
                try:
                    p.unlink()
                    removed_logs += 1
                except OSError:
                    pass

    if log:
        log(
            f"[OpenCode 清理完成] 孤儿消息 {removed_msgs} 条 / 分片 {removed_parts} 条 / "
            f"无引用 blob {removed_blobs} 个 / 日志文件 {removed_logs} 个。"
        )
    if auto_restart and was_running:
        try:
            core.start_opencode(log=log)
        except Exception as exc:
            if log:
                log(f"[警告] OpenCode 清理完成，但自动拉起失败：{exc}")
    return {
        "removed_messages": removed_msgs,
        "removed_parts": removed_parts,
        "removed_blobs": removed_blobs,
        "removed_logs": removed_logs,
    }


# ---------------------------------------------------------------------------
# Cross-agent lean session handoff export (single / batch / all)
# ---------------------------------------------------------------------------

def _safe_slug(text: str, max_len: int = 40) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", (text or "session").strip())
    cleaned = re.sub(r"\s+", "-", cleaned).strip("-. ")
    return (cleaned[:max_len] or "session").rstrip("-. ")


def _last_jsonl_message_ts(path: Path) -> str:
    """Return the latest actual message timestamp inside a Claude/Codex/DeepSeek JSONL file."""
    best_ep = 0.0
    best_iso = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                ts = ""
                if obj.get("type") == "response_item" and isinstance(obj.get("payload"), dict):
                    if str(obj["payload"].get("role") or "").lower() in ("user", "assistant"):
                        ts = str(obj.get("timestamp") or "")
                elif isinstance(obj.get("message"), dict):
                    if str(obj["message"].get("role") or "").lower() in ("user", "assistant"):
                        ts = str(obj.get("timestamp") or "")
                elif str(obj.get("role") or "").lower() in ("user", "assistant", "human"):
                    ts = str(obj.get("timestamp") or obj.get("created_at") or "")
                if ts:
                    ep = _parse_ts_epoch(ts)
                    if ep > best_ep:
                        best_ep = ep
                        best_iso = ts
    except OSError:
        pass
    return best_iso


def _last_json_session_ts(path: Path) -> str:
    """Return the latest actual message timestamp inside a JSON session file (preferring messages[*].timestamp)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return ""
    msgs = data.get("messages") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    best_ep = 0.0
    best_iso = ""
    if isinstance(msgs, list):
        for m in msgs:
            if not isinstance(m, dict):
                continue
            ts = str(m.get("timestamp") or m.get("created_at") or "")
            if ts:
                ep = _parse_ts_epoch(ts)
                if ep > best_ep:
                    best_ep = ep
                    best_iso = ts
    if best_iso:
        return best_iso
    if isinstance(data, dict) and data.get("updated_at"):
        return str(data["updated_at"])
    return ""


def _last_agy_transcript_ts(tx_path: Path) -> str:
    """Return latest USER_INPUT / PLANNER_RESPONSE created_at from AGY transcript.jsonl."""
    if not tx_path.exists():
        return ""
    best_ep = 0.0
    best_iso = ""
    try:
        for line in tx_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            src = str(obj.get("source") or obj.get("role") or "").upper()
            typ = str(obj.get("type") or "").upper()
            if not (src in ("USER", "HUMAN", "USER_EXPLICIT") or typ == "USER_INPUT" or (src in ("MODEL", "ASSISTANT") and (not typ or typ == "PLANNER_RESPONSE"))):
                continue
            ts = str(obj.get("created_at") or "")
            if ts:
                ep = _parse_ts_epoch(ts)
                if ep > best_ep:
                    best_ep = ep
                    best_iso = ts
    except OSError:
        pass
    return best_iso


def _resolve_actual_last_ep(turns: list[dict[str, str]], fallback_meta_ts: str) -> tuple[float, str]:
    """Always prefer the actual latest dialogue turn timestamp over file/metadata updated_at."""
    best_ep = 0.0
    best_iso = ""
    for t in turns:
        ts = str(t.get("created_at") or "").strip()
        if ts:
            ep = _parse_ts_epoch(ts)
            if ep > best_ep:
                best_ep = ep
                best_iso = ts
    if best_ep > 0.0:
        return best_ep, best_iso
    fb_ep = _parse_ts_epoch(fallback_meta_ts)
    return fb_ep, fallback_meta_ts


def list_agent_sessions(
    agent: str,
    agy_dir: Path | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    home: Path | None = None,
) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    if agent == "agy":
        base = agy_dir or core.default_antigravity_dir()
        sum_db = base / core.SUMMARIES_DB
        # Only include top-level user conversations; exclude subagent internal trajectories
        cls = core._classify_conversations(base)
        top_ids = cls["top_ids"]
        titles: dict[str, tuple[str, str]] = {}
        if sum_db.exists():
            try:
                with contextlib.closing(sqlite3.connect(f"file:{sum_db.as_posix()}?mode=ro", uri=True, timeout=10)) as con:
                    for cid, title, mtime in con.execute(
                        "SELECT conversation_id, title, last_modified_time FROM conversation_summaries"
                    ).fetchall():
                        titles[str(cid)] = (str(title or ""), str(mtime or ""))
            except sqlite3.Error:
                pass
        for cid in top_ids:
            ann = base / "annotations" / f"{cid}.pbtxt"
            title, mtime = titles.get(cid, ("", ""))
            if not title and ann.exists():
                title = core.parse_pbtxt_title(ann)
            # Skip unnamed hex-only stub conversations with no title anywhere
            if not title:
                continue
            tx = base / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            actual_ts = _last_agy_transcript_ts(tx) or mtime
            items.append({
                "agent": "agy",
                "id": cid,
                "title": title,
                "updated_at": actual_ts,
                "has_transcript": tx.exists(),
            })
        items.sort(key=lambda x: _parse_ts_epoch(str(x["updated_at"])), reverse=True)
        return items

    if agent == "t3":
        base = t3_dir or core.default_t3_dir()
        db_path = base / core.T3_DB_REL
        if not db_path.exists():
            return []
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)) as con:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                msg_max: dict[str, str] = {}
                if "orchestration_v2_projection_messages" in tables:
                    for tid, mts in con.execute(
                        "SELECT thread_id, MAX(created_at) FROM orchestration_v2_projection_messages "
                        "WHERE role IN ('user', 'assistant') GROUP BY thread_id"
                    ).fetchall():
                        if mts:
                            msg_max[str(tid)] = str(mts)
                if "orchestration_v2_projection_threads" in tables:
                    for tid, title, upd in con.execute(
                        "SELECT thread_id, title, updated_at FROM orchestration_v2_projection_threads "
                        "WHERE deleted_at IS NULL"
                    ).fetchall():
                        tid_s = str(tid)
                        # Prefer actual last message time over thread metadata updated_at (immune to settle/unsettle)
                        actual_ts = msg_max.get(tid_s) or str(upd or "")
                        items.append({
                            "agent": "t3",
                            "id": tid_s,
                            "title": str(title or tid_s[:8]),
                            "updated_at": actual_ts,
                        })
        except sqlite3.Error:
            pass
        items.sort(key=lambda x: _parse_ts_epoch(str(x["updated_at"])), reverse=True)
        return items

    if agent == "opencode":
        base = oc_data_dir or core.default_opencode_data_dir()
        db_path = base / core.OPENCODE_DB_NAME
        if not db_path.exists():
            return []
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)) as con:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                msg_max_ms: dict[str, float] = {}
                if "session_message" in tables:
                    for sid, mts in con.execute(
                        "SELECT session_id, MAX(time_created) FROM session_message "
                        "WHERE type IN ('user', 'assistant') GROUP BY session_id"
                    ).fetchall():
                        if isinstance(mts, (int, float)) and mts > 0:
                            msg_max_ms[str(sid)] = float(mts)
                for sid, title, upd in con.execute(
                    "SELECT id, title, time_updated FROM session_v2"
                ).fetchall():
                    sid_s = str(sid)
                    raw_ts = msg_max_ms.get(sid_s) or (float(upd) if isinstance(upd, (int, float)) and upd > 0 else 0.0)
                    ts_str = ""
                    if raw_ts > 0:
                        sec = raw_ts / 1000.0 if raw_ts > 1e12 else raw_ts
                        ts_str = dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc).isoformat()
                    items.append({
                        "agent": "opencode",
                        "id": sid_s,
                        "title": str(title or sid_s[:8]),
                        "updated_at": ts_str,
                    })
        except sqlite3.Error:
            pass
        items.sort(key=lambda x: _parse_ts_epoch(str(x["updated_at"])), reverse=True)
        return items

    if agent == "claude":
        return _list_claude_sessions(home=home)

    if agent == "codex":
        return _list_codex_sessions(home=home)

    if agent == "deepseek":
        return _list_deepseek_sessions(home=home)

    return []


def _extract_text_blocks(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item.strip())
            elif isinstance(item, dict) and item.get("type") in ("text", "input_text", "output_text"):
                t = item.get("text")
                if isinstance(t, str) and t.strip():
                    parts.append(t.strip())
        return "\n".join(p for p in parts if p).strip()
    return ""


def _read_jsonl_first_title(path: Path, fallback: str) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i > 40:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("type") == "summary" and isinstance(obj.get("summary"), str) and obj["summary"].strip():
                    return obj["summary"].strip()[:60]
                if obj.get("type") == "session_meta" and isinstance(obj.get("payload"), dict):
                    stitle = str(obj["payload"].get("title") or "").strip()
                    if stitle:
                        return stitle[:60]
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
                role = str(msg.get("role") or obj.get("type") or "").lower()
                if role in ("user", "human"):
                    txt = _extract_text_blocks(msg.get("content"))
                    if txt:
                        return txt.splitlines()[0][:60]
                if obj.get("type") == "response_item" and isinstance(obj.get("payload"), dict):
                    pl = obj["payload"]
                    if str(pl.get("role") or "").lower() == "user":
                        txt = _extract_text_blocks(pl.get("content"))
                        if txt:
                            return txt.splitlines()[0][:60]
    except OSError:
        pass
    return fallback


def _list_claude_sessions(home: Path | None = None) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for base in detect_agent_variant_dirs("claude", home=home):
        proj_root = base / "projects"
        if not proj_root.exists():
            continue
        for jf in proj_root.rglob("*.jsonl"):
            try:
                st = jf.stat()
            except OSError:
                continue
            if st.st_size == 0:
                continue
            upd = _last_jsonl_message_ts(jf) or dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).isoformat()
            items.append({
                "agent": "claude",
                "id": str(jf),
                "title": _read_jsonl_first_title(jf, jf.stem[:12]),
                "updated_at": upd,
                "variant": base.name,
            })
    items.sort(key=lambda x: _parse_ts_epoch(str(x["updated_at"])), reverse=True)
    return items


def _extract_claude_turns(session_path: str, mode: str) -> list[dict[str, str]]:
    p = Path(session_path)
    if not p.exists():
        return []
    turns: list[dict[str, str]] = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        ts = str(obj.get("timestamp") or "")
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
        if not msg:
            continue
        role = str(msg.get("role") or "").lower()
        if role not in ("user", "assistant"):
            continue
        txt = _extract_text_blocks(msg.get("content"))
        if not txt:
            continue
        if mode == "compact" and len(txt) > 3000:
            txt = txt[:3000] + "\n...(已截断)"
        turns.append({"role": role, "text": txt, "created_at": ts})
    return turns


def _is_t3_managed_or_junk_codex(path: Path, title: str) -> bool:
    """Return True if a Codex rollout file is an internal T3 provider fragment or system preamble."""
    t_low = (title or "").strip().lower()
    if not t_low or t_low.startswith(
        ("# agents.md", "<environment_context>", "<instructions>", "<system", "[user attached", "|")
    ):
        return True
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            first_line = fh.readline().strip()
            if first_line:
                obj = json.loads(first_line)
                if obj.get("type") == "session_meta" and isinstance(obj.get("payload"), dict):
                    cwd = str(obj["payload"].get("cwd") or "").replace("\\", "/").lower()
                    if "/.t3/" in cwd or cwd.endswith("/.t3"):
                        return True
    except Exception:
        pass
    return False


def _list_codex_sessions(home: Path | None = None) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for base in detect_agent_variant_dirs("codex", home=home):
        sess_root = base / "sessions"
        if not sess_root.exists():
            continue
        for jf in sess_root.rglob("*.jsonl"):
            try:
                st = jf.stat()
            except OSError:
                continue
            if st.st_size == 0:
                continue
            title = _read_jsonl_first_title(jf, jf.stem[:16])
            if _is_t3_managed_or_junk_codex(jf, title):
                continue
            upd = _last_jsonl_message_ts(jf) or dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).isoformat()
            items.append({
                "agent": "codex",
                "id": str(jf),
                "title": title,
                "updated_at": upd,
                "variant": base.name,
            })
    items.sort(key=lambda x: _parse_ts_epoch(str(x["updated_at"])), reverse=True)
    return items


def _extract_codex_turns(session_path: str, mode: str) -> list[dict[str, str]]:
    p = Path(session_path)
    if not p.exists():
        return []
    turns: list[dict[str, str]] = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        ts = str(obj.get("timestamp") or "")
        if obj.get("type") == "response_item" and isinstance(obj.get("payload"), dict):
            pl = obj["payload"]
            role = str(pl.get("role") or "").lower()
            if role in ("user", "assistant"):
                txt = _extract_text_blocks(pl.get("content"))
                if txt:
                    if mode == "compact" and len(txt) > 3000:
                        txt = txt[:3000] + "\n...(已截断)"
                    turns.append({"role": role, "text": txt, "created_at": ts})
    return turns


def _read_json_session_title(path: Path, fallback: str) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict):
            t = str(data.get("title") or "").strip()
            if t:
                return t
    except Exception:
        pass
    return fallback


def _list_deepseek_sessions(home: Path | None = None) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for base in detect_agent_variant_dirs("deepseek", home=home):
        for pat in ("sessions/**/*.jsonl", "sessions/**/*.json", "chats/**/*.json", "conversations/**/*.json"):
            for fp in base.glob(pat):
                if not fp.is_file():
                    continue
                try:
                    st = fp.stat()
                except OSError:
                    continue
                if st.st_size == 0:
                    continue
                title = (
                    _read_jsonl_first_title(fp, fp.stem[:16])
                    if fp.suffix == ".jsonl"
                    else _read_json_session_title(fp, fp.stem[:24])
                )
                msg_ts = _last_jsonl_message_ts(fp) if fp.suffix == ".jsonl" else _last_json_session_ts(fp)
                upd = msg_ts or dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).isoformat()
                items.append({
                    "agent": "deepseek",
                    "id": str(fp),
                    "title": title,
                    "updated_at": upd,
                    "variant": base.name,
                })
    items.sort(key=lambda x: _parse_ts_epoch(str(x["updated_at"])), reverse=True)
    return items


def _extract_deepseek_turns(session_path: str, mode: str) -> list[dict[str, str]]:
    p = Path(session_path)
    if not p.exists():
        return []
    turns: list[dict[str, str]] = []
    if p.suffix == ".jsonl":
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            role = str(obj.get("role") or "").lower()
            txt = _extract_text_blocks(obj.get("content") or obj.get("text"))
            if role in ("user", "assistant", "human") and txt:
                if mode == "compact" and len(txt) > 3000:
                    txt = txt[:3000] + "\n...(已截断)"
                turns.append({"role": "user" if role == "human" else role, "text": txt, "created_at": str(obj.get("timestamp") or "")})
        return turns
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return []
    msgs = data.get("messages") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    for m in msgs:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").lower()
        txt = _extract_text_blocks(m.get("content") or m.get("text"))
        if role in ("user", "assistant", "human") and txt:
            if mode == "compact" and len(txt) > 3000:
                txt = txt[:3000] + "\n...(已截断)"
            turns.append({"role": "user" if role == "human" else role, "text": txt, "created_at": str(m.get("timestamp") or "")})
    return turns


def find_extra_agent_orphans(agent: str, home: Path | None = None) -> dict[str, object]:
    """Scan empty/zero-byte session files and bloated log folders for Claude, Codex, DeepSeek."""
    dirs = detect_agent_variant_dirs(agent, home=home)
    empty_sessions = 0
    log_files = 0
    log_bytes = 0
    for base in dirs:
        for sub in ("projects", "sessions", "chats"):
            sd = base / sub
            if sd.exists():
                for fp in sd.rglob("*.jsonl"):
                    if fp.is_file():
                        try:
                            if fp.stat().st_size == 0:
                                empty_sessions += 1
                        except OSError:
                            pass
        for lsub in ("log", "logs", "debug"):
            ld = base / lsub
            if ld.exists():
                for fp in ld.rglob("*"):
                    if fp.is_file():
                        try:
                            log_bytes += fp.stat().st_size
                            log_files += 1
                        except OSError:
                            pass
    return {
        "exists": bool(dirs),
        "dirs": [str(d) for d in dirs],
        "empty_sessions": empty_sessions,
        "log_files": log_files,
        "log_mb": round(log_bytes / (1024 * 1024), 2),
    }


def cleanup_extra_agent_orphans(agent: str, home: Path | None = None, log: LogFn | None = None) -> dict[str, int]:
    """Remove empty *.jsonl session stubs and log files for Claude, Codex, or DeepSeek."""
    dirs = detect_agent_variant_dirs(agent, home=home)
    removed_empty = 0
    removed_logs = 0
    for base in dirs:
        for sub in ("projects", "sessions", "chats"):
            sd = base / sub
            if sd.exists():
                for fp in list(sd.rglob("*.jsonl")):
                    if fp.is_file():
                        try:
                            if fp.stat().st_size == 0:
                                fp.unlink()
                                removed_empty += 1
                        except OSError:
                            pass
        for lsub in ("log", "logs", "debug"):
            ld = base / lsub
            if ld.exists():
                for fp in list(ld.rglob("*")):
                    if fp.is_file():
                        try:
                            fp.unlink()
                            removed_logs += 1
                        except OSError:
                            pass
    if log:
        log(f"[{agent} 清理完成] 空会话文件 {removed_empty} 个 / 日志文件 {removed_logs} 个。")
    return {"removed_empty": removed_empty, "removed_logs": removed_logs}


def _extract_agy_turns(agy_dir: Path, cid: str, mode: str) -> list[dict[str, str]]:
    tx = agy_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not tx.exists():
        return []
    turns: list[dict[str, str]] = []
    for line in tx.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        src = str(obj.get("source") or obj.get("role") or "").upper()
        typ = str(obj.get("type") or "").upper()
        content = obj.get("content")
        ts = str(obj.get("created_at") or "")
        is_user = src in ("USER", "HUMAN", "USER_EXPLICIT") or typ == "USER_INPUT"
        is_assistant = (src in ("MODEL", "ASSISTANT") and (not typ or typ == "PLANNER_RESPONSE"))
        if is_user and isinstance(content, str) and content.strip():
            txt = content.strip()
            if mode == "compact" and len(txt) > 3000:
                txt = txt[:3000] + "\n...(已截断)"
            turns.append({"role": "user", "text": txt, "created_at": ts})
        elif is_assistant and isinstance(content, str) and content.strip():
            txt = content.strip()
            if mode == "compact" and len(txt) > 3000:
                txt = txt[:3000] + "\n...(已截断)"
            turns.append({"role": "assistant", "text": txt, "created_at": ts})
        elif mode == "full" and obj.get("tool_calls"):
            turns.append({"role": "tool", "text": json.dumps(obj["tool_calls"], ensure_ascii=False)[:4000], "created_at": ts})
        elif mode == "full" and typ == "CHECKPOINT" and isinstance(content, str) and content.strip():
            turns.append({"role": "system", "text": content.strip()[:4000], "created_at": ts})
    return turns


def _extract_t3_turns(t3_dir: Path, tid: str, mode: str) -> list[dict[str, str]]:
    db_path = t3_dir / core.T3_DB_REL
    if not db_path.exists():
        return []
    turns: list[dict[str, str]] = []
    with contextlib.closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)) as con:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "orchestration_v2_projection_messages" in tables:
            for role, ts, payload_json, search_text in con.execute(
                "SELECT role, created_at, payload_json, search_text FROM orchestration_v2_projection_messages "
                "WHERE thread_id = ? ORDER BY created_at ASC",
                (tid,),
            ).fetchall():
                text = str(search_text or "").strip()
                if not text and payload_json:
                    try:
                        p = json.loads(payload_json)
                        if isinstance(p, dict):
                            text = str(p.get("text") or p.get("content") or "").strip()
                    except Exception:
                        pass
                if not text:
                    continue
                if mode == "compact" and len(text) > 3000:
                    text = text[:3000] + "\n...(已截断)"
                turns.append({"role": str(role or "assistant"), "text": text, "created_at": str(ts or "")})
        elif "projection_thread_messages" in tables:
            for role, text, ts in con.execute(
                "SELECT role, text, created_at FROM projection_thread_messages WHERE thread_id = ? ORDER BY created_at ASC",
                (tid,),
            ).fetchall():
                txt = str(text or "").strip()
                if not txt:
                    continue
                if mode == "compact" and len(txt) > 3000:
                    txt = txt[:3000] + "\n...(已截断)"
                turns.append({"role": str(role or "assistant"), "text": txt, "created_at": str(ts or "")})
    return turns


def _extract_opencode_turns(oc_data_dir: Path, sid: str, mode: str) -> list[dict[str, str]]:
    db_path = oc_data_dir / core.OPENCODE_DB_NAME
    if not db_path.exists():
        return []
    turns: list[dict[str, str]] = []
    with contextlib.closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)) as con:
        for msg_type, ts, data_raw in con.execute(
            "SELECT type, time_created, data FROM session_message WHERE session_id = ? ORDER BY seq ASC, time_created ASC",
            (sid,),
        ).fetchall():
            text = ""
            if isinstance(data_raw, str):
                try:
                    d = json.loads(data_raw)
                    if isinstance(d, dict):
                        raw_text = d.get("text")
                        if isinstance(raw_text, str) and raw_text.strip():
                            text = raw_text.strip()
                        raw_content = d.get("content")
                        if not text and isinstance(raw_content, str):
                            text = raw_content.strip()
                        elif not text and isinstance(raw_content, list):
                            blocks = [
                                str(b.get("text") or "").strip()
                                for b in raw_content
                                if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
                            ]
                            text = "\n".join(blocks).strip()
                        if not text and isinstance(d.get("parts"), list):
                            parts = [str(p.get("text") or "") for p in d["parts"] if isinstance(p, dict) and p.get("text")]
                            text = "\n".join(parts).strip()
                except Exception:
                    text = data_raw.strip()
            if not text:
                continue
            if mode == "compact" and (
                text.startswith("Code Mode catalog updated.")
                or "<mcp_instructions>" in text[:400]
                or "Instructions from:" in text[:400]
            ):
                continue
            if mode == "compact" and len(text) > 3000:
                text = text[:3000] + "\n...(已截断)"
            ts_str = ""
            if isinstance(ts, (int, float)) and ts > 0:
                sec = ts / 1000.0 if ts > 1e12 else ts
                ts_str = dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc).isoformat()
            turns.append({"role": str(msg_type or "assistant"), "text": text, "created_at": ts_str})
    return turns


def export_sessions_handoff(
    agent: str,
    session_ids: list[str],
    agy_dir: Path | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    mode: str = "compact",
    fmt: str = "md",
    out_dir: Path | None = None,
    log: LogFn | None = None,
) -> dict[str, object]:
    """Export selected sessions from an agent as lean Markdown/JSON handoff files."""
    if not session_ids:
        raise ValueError("请先选择至少 1 条会话。")
    dest_dir = out_dir or HANDOFF_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    all_meta = {
        str(s["id"]): s
        for s in list_agent_sessions(agent, agy_dir=agy_dir, t3_dir=t3_dir, oc_data_dir=oc_data_dir)
    }

    written: list[str] = []
    total_chars = 0
    for sid in session_ids:
        meta = all_meta.get(sid, {"id": sid, "title": sid[:8], "updated_at": ""})
        title = str(meta.get("title") or sid[:8])
        if agent == "agy":
            turns = _extract_agy_turns(agy_dir or core.default_antigravity_dir(), sid, mode)
        elif agent == "t3":
            turns = _extract_t3_turns(t3_dir or core.default_t3_dir(), sid, mode)
        elif agent == "opencode":
            turns = _extract_opencode_turns(oc_data_dir or core.default_opencode_data_dir(), sid, mode)
        elif agent == "claude":
            turns = _extract_claude_turns(sid, mode)
        elif agent == "codex":
            turns = _extract_codex_turns(sid, mode)
        elif agent == "deepseek":
            turns = _extract_deepseek_turns(sid, mode)
        else:
            raise ValueError(f"不支持的源 Agent：{agent}")

        slug = _safe_slug(title)
        fname = f"{agent}-{slug}-{sid[:8]}.{ 'json' if fmt == 'json' else 'md' }"
        fpath = dest_dir / fname
        if fmt == "json":
            payload = {
                "schema": "ai-sync-handoff-v1",
                "source_agent": agent,
                "session_id": sid,
                "title": title,
                "updated_at": meta.get("updated_at", ""),
                "mode": mode,
                "turns": turns,
            }
            content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        else:
            lines = [
                f"# {title}",
                "",
                f"- 来源 Agent：`{agent}`",
                f"- 会话 ID：`{sid}`",
                f"- 更新时间：`{meta.get('updated_at', '')}`",
                f"- 导出模式：`{mode}`",
                "",
                "---",
                "",
            ]
            for t in turns:
                role_lbl = {"user": "用户", "human": "用户", "assistant": "助手", "tool": "工具"}.get(
                    t["role"].lower(), t["role"]
                )
                lines.append(f"## {role_lbl}")
                lines.append("")
                lines.append(t["text"])
                lines.append("")
            content = "\n".join(lines)
        fpath.write_text(content, encoding="utf-8")
        written.append(str(fpath))
        total_chars += len(content)

    approx_tokens = max(1, total_chars // 4) if total_chars else 0
    file_refs = "\n".join(f"- {p}" for p in written)
    resume_prompt = (
        f"请先阅读以下会话交接文件了解历史上下文（{mode} 模式，预估约 {approx_tokens} tokens），"
        f"然后直接继续当前任务：\n{file_refs}"
    )
    if log:
        log(f"[会话交接导出] 已导出 {len(written)} 条 {agent} 会话到 {dest_dir}（{mode} / {fmt}，预估约 {approx_tokens} tokens）")
    return {
        "files": written,
        "out_dir": str(dest_dir),
        "approx_tokens": approx_tokens,
        "resume_prompt": resume_prompt,
    }


def _parse_ts_ms(ts_str: str, fallback_ms: int) -> int:
    if not ts_str:
        return fallback_ms
    try:
        s = ts_str.replace("Z", "+00:00")
        return int(dt.datetime.fromisoformat(s).timestamp() * 1000)
    except Exception:
        return fallback_ms


def detect_default_opencode_project_dir(oc_data_dir: Path | None = None) -> str:
    """Return the most recently used existing OpenCode project directory, or home fallback."""
    db_path = (oc_data_dir or core.default_opencode_data_dir()) / core.OPENCODE_DB_NAME
    if db_path.exists():
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)) as con:
                for (d,) in con.execute(
                    "SELECT directory FROM session_v2 WHERE directory IS NOT NULL AND directory != '' "
                    "ORDER BY time_updated DESC LIMIT 10"
                ).fetchall():
                    p = Path(str(d)).expanduser()
                    if p.exists():
                        return str(p)
        except sqlite3.Error:
            pass
    return str(Path.home())


def detect_installed_session_targets(
    agy_dir: Path | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    home: Path | None = None,
) -> dict[str, bool]:
    """Return presence map for each of the 6 target agents on this host."""
    h = home or Path.home()
    oc_base = oc_data_dir or core.default_opencode_data_dir()
    t3_base = t3_dir or core.default_t3_dir()
    return {
        "opencode": (oc_base / core.OPENCODE_DB_NAME).exists() or bool(_find_opencode_bin()),
        "t3": (t3_base / core.T3_DB_REL).exists(),
        "claude": bool(detect_agent_variant_dirs("claude", home=h)),
        "codex": bool(detect_agent_variant_dirs("codex", home=h)),
        "deepseek": bool(detect_agent_variant_dirs("deepseek", home=h)),
        "agy": bool(_find_agy_bin()),
    }


def _probe_opencode_defaults(oc_data_dir: Path | None, directory: str) -> tuple[str, dict[str, str]]:
    """Read an existing projectID + model tuple from opencode.db for valid v2 session imports."""
    default_model = {"id": "default", "providerID": "default", "variant": "default"}
    db_path = (oc_data_dir or core.default_opencode_data_dir()) / core.OPENCODE_DB_NAME
    if not db_path.exists():
        return "global", default_model
    try:
        with contextlib.closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)) as con:
            row = None
            if directory:
                row = con.execute(
                    "SELECT project_id, model FROM session_v2 WHERE directory = ? ORDER BY time_updated DESC LIMIT 1",
                    (directory,),
                ).fetchone()
            if not row:
                row = con.execute(
                    "SELECT project_id, model FROM session_v2 ORDER BY time_updated DESC LIMIT 1"
                ).fetchone()
            if row:
                proj_id = str(row[0] or "global")
                model_val = default_model
                if isinstance(row[1], str) and row[1].strip():
                    try:
                        parsed = json.loads(row[1])
                        if isinstance(parsed, dict) and parsed.get("id") and parsed.get("providerID"):
                            model_val = {
                                "id": str(parsed["id"]),
                                "providerID": str(parsed["providerID"]),
                                "variant": str(parsed.get("variant") or "default"),
                            }
                    except Exception:
                        pass
                return proj_id, model_val
    except sqlite3.Error:
        pass
    return "global", default_model


def build_opencode_import_payload(
    title: str,
    turns: list[dict[str, str]],
    directory: str = "",
    project_id: str = "global",
    model: dict[str, str] | None = None,
) -> dict[str, object]:
    """Build an OpenCode v2 native session import JSON payload preserving title and order."""
    import secrets
    import time

    zero_tokens = {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    use_model = model or {"id": "default", "providerID": "default", "variant": "default"}
    now_ms = int(time.time() * 1000)
    ses_id = f"ses_{secrets.token_hex(12)}"
    messages: list[dict[str, object]] = []
    created_ms = 0
    last_ms = 0
    prev_ms = now_ms - max(1, len(turns)) * 1000

    for idx, t in enumerate(turns):
        txt = str(t.get("text") or "").strip()
        if not txt:
            continue
        t_ms = _parse_ts_ms(str(t.get("created_at") or ""), prev_ms + (idx + 1) * 100)
        if created_ms == 0:
            created_ms = t_ms
        last_ms = max(last_ms, t_ms)
        msg_id = f"msg_{secrets.token_hex(12)}"
        role = str(t.get("role") or "assistant").lower()
        if role in ("user", "human"):
            messages.append({
                "id": msg_id,
                "type": "user",
                "time": {"created": t_ms},
                "text": txt,
            })
        else:
            messages.append({
                "id": msg_id,
                "type": "assistant",
                "time": {
                    "created": t_ms,
                    "firstToken": t_ms + 1,
                    "streamed": t_ms + 2,
                    "completed": t_ms + 3,
                },
                "agent": "build",
                "model": use_model,
                "content": [{"type": "text", "text": txt}],
                "finish": "stop",
                "cost": 0,
                "tokens": zero_tokens,
            })

    if created_ms == 0:
        created_ms = now_ms
    if last_ms == 0:
        last_ms = created_ms
    target_dir = directory.strip() or str(Path.home())
    return {
        "info": {
            "id": ses_id,
            "projectID": project_id or "global",
            "model": use_model,
            "cost": 0,
            "tokens": zero_tokens,
            "outcome": "succeeded",
            "time": {
                "created": created_ms,
                "updated": last_ms,
                "busy": last_ms,
                "idle": last_ms,
                "viewed": last_ms,
            },
            "title": (title or "Imported Session").strip(),
            "permissions": [],
            "location": {"directory": target_dir},
        },
        "messages": messages,
    }


def _find_opencode_bin() -> str:
    found = shutil.which("opencode")
    if found:
        return found
    for cand in (
        Path.home() / ".local" / "bin" / "opencode",
        Path.home() / ".opencode" / "bin" / "opencode",
    ):
        if cand.exists():
            return str(cand)
    return ""


def _parse_ts_epoch(ts_str: str) -> float:
    if not ts_str:
        return 0.0
    try:
        return dt.datetime.fromisoformat(str(ts_str).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _index_existing_by_title(sessions: list[dict[str, object]]) -> dict[str, tuple[str, float]]:
    """Map normalized title -> (session_id, updated_epoch), keeping the newest session per title."""
    idx: dict[str, tuple[str, float]] = {}
    for s in sessions:
        key = str(s.get("title") or "").strip().lower()
        if not key:
            continue
        ep = _parse_ts_epoch(str(s.get("updated_at") or ""))
        prev = idx.get(key)
        if prev is None or ep > prev[1]:
            idx[key] = (str(s["id"]), ep)
    return idx


def _decide_same_title_action(sync_policy: str, src_ep: float, old_ep: float) -> str:
    """Decide 'replace' vs 'skip' when a same-title session already exists in target."""
    pol = (sync_policy or "newer").strip().lower()
    if pol == "overwrite":
        return "replace"
    if pol == "skip":
        return "skip"
    # default 'newer': replace only when source actual message time is strictly newer
    return "replace" if src_ep > old_ep else "skip"


def import_sessions_to_opencode(
    source_agent: str,
    session_ids: list[str],
    agy_dir: Path | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    mode: str = "compact",
    directory: str = "",
    sync_policy: str = "newer",
    home: Path | None = None,
    log: LogFn | None = None,
) -> dict[str, object]:
    """Convert selected sessions into OpenCode v2 JSON and import via native `opencode session import`.

    Same-title sessions are replaced only when the source session is newer; older/equal ones are skipped.
    """
    if not session_ids:
        raise ValueError("请先选择至少 1 条会话。")
    oc_bin = _find_opencode_bin()
    if not oc_bin:
        raise RuntimeError("未在本机找到 `opencode` 命令，无法执行原生导入（可改用导出交接包）。")

    all_meta = {
        str(s["id"]): s
        for s in list_agent_sessions(source_agent, agy_dir=agy_dir, t3_dir=t3_dir, oc_data_dir=oc_data_dir, home=home)
    }
    existing_map = _index_existing_by_title(
        list_agent_sessions("opencode", oc_data_dir=oc_data_dir)
    )
    target_dir = directory.strip() or str(Path.home())
    proj_id, use_model = _probe_opencode_defaults(oc_data_dir, target_dir)
    imported_titles: list[str] = []
    replaced_titles: list[str] = []
    skipped_titles: list[str] = []
    errors: list[str] = []

    import tempfile
    with tempfile.TemporaryDirectory(prefix="ai_sync_oc_imp_") as tmp:
        for sid in session_ids:
            meta = all_meta.get(sid, {"id": sid, "title": sid[:8], "updated_at": ""})
            title = str(meta.get("title") or sid[:8])
            title_key = title.strip().lower()
            turns = _extract_turns_for_agent(
                source_agent, sid, mode, agy_dir=agy_dir, t3_dir=t3_dir, oc_data_dir=oc_data_dir
            )
            if not turns:
                errors.append(f"{title}: 未提取到有效对话内容")
                continue

            src_ep, _ = _resolve_actual_last_ep(turns, str(meta.get("updated_at") or ""))

            old_entry = existing_map.get(title_key)
            old_id = ""
            if old_entry is not None:
                old_id, old_ep = old_entry
                if _decide_same_title_action(sync_policy, src_ep, old_ep) == "skip":
                    skipped_titles.append(title)
                    if log:
                        log(f"[OpenCode 跳过] {title}（策略：{sync_policy}，目标已存在同名会话）")
                    continue

            payload = build_opencode_import_payload(
                title=title,
                turns=turns,
                directory=target_dir,
                project_id=proj_id,
                model=use_model,
            )
            jf = Path(tmp) / f"{_safe_slug(title)}-{sid[:8]}.json"
            jf.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            cmd = [oc_bin, "session", "import", str(jf), "--directory", target_dir]
            res = subprocess.run(
                cmd,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if res.returncode == 0:
                # Preserve exact original created/updated timestamps in opencode.db
                try:
                    oc_db = (oc_data_dir or core.default_opencode_data_dir()) / core.OPENCODE_DB_NAME
                    if oc_db.exists():
                        imp_id = str(payload["info"]["id"])
                        t_info = payload["info"]["time"]
                        with contextlib.closing(sqlite3.connect(oc_db, timeout=15)) as con:
                            con.execute(
                                "UPDATE session_v2 SET time_created=?, time_updated=?, time_idle=?, time_viewed=? WHERE id=?",
                                (t_info["created"], t_info["updated"], t_info["updated"], t_info["updated"], imp_id),
                            )
                            con.commit()
                except sqlite3.Error:
                    pass
                # Only delete the older duplicate session AFTER the new import succeeds!
                if old_id:
                    subprocess.run(
                        [oc_bin, "session", "delete", old_id],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    )
                imported_titles.append(title)
                if old_id:
                    replaced_titles.append(title)
                if log:
                    act = "覆盖更新" if old_id else "导入"
                    log(f"[OpenCode 原生{act}] 成功：{title}（{len(payload['messages'])} 条消息，{mode}）")
            else:
                err = (res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}")[:200]
                errors.append(f"{title}: {err}")
                if log:
                    log(f"[OpenCode 原生导入失败] {title}: {err}")

    return {
        "imported": len(imported_titles),
        "replaced": len(replaced_titles),
        "skipped": skipped_titles,
        "titles": imported_titles,
        "errors": errors,
        "directory": target_dir,
    }


def _extract_turns_for_agent(
    agent: str,
    sid: str,
    mode: str,
    agy_dir: Path | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
) -> list[dict[str, str]]:
    if agent == "agy":
        return _extract_agy_turns(agy_dir or core.default_antigravity_dir(), sid, mode)
    if agent == "t3":
        return _extract_t3_turns(t3_dir or core.default_t3_dir(), sid, mode)
    if agent == "opencode":
        return _extract_opencode_turns(oc_data_dir or core.default_opencode_data_dir(), sid, mode)
    if agent == "claude":
        return _extract_claude_turns(sid, mode)
    if agent == "codex":
        return _extract_codex_turns(sid, mode)
    if agent == "deepseek":
        return _extract_deepseek_turns(sid, mode)
    raise ValueError(f"不支持的源 Agent：{agent}")


def _find_t3_bin() -> str:
    found = shutil.which("t3")
    if found:
        return found
    for cand in (Path.home() / ".local" / "bin" / "t3",):
        if cand.exists():
            return str(cand)
    return ""


def _find_agy_bin() -> str:
    found = shutil.which("agy")
    if found:
        return found
    for cand in (Path.home() / ".local" / "bin" / "agy",):
        if cand.exists():
            return str(cand)
    return ""


def _get_default_t3_project_id(t3_dir: Path) -> str:
    db_path = t3_dir / core.T3_DB_REL
    if not db_path.exists():
        return ""
    try:
        with contextlib.closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)) as con:
            row = con.execute(
                "SELECT project_id FROM projection_projects WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
            if row and row[0]:
                return str(row[0])
    except sqlite3.Error:
        pass
    return ""


def _to_utc_ms_iso(ts_str: str, fallback_iso: str) -> str:
    """Format any ISO timestamp as strict `YYYY-MM-DDTHH:MM:SS.mmmZ` required by T3 mobile/server."""
    raw = (ts_str or "").strip()
    if not raw:
        return fallback_iso
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        else:
            parsed = parsed.astimezone(dt.timezone.utc)
        return parsed.strftime("%Y-%m-%dT%H:%M:%S.") + f"{parsed.microsecond // 1000:03d}Z"
    except Exception:
        return fallback_iso


def _cjk_bigrams(text: str) -> str:
    """Produce space-separated CJK bigrams matching T3 orchestration_v2_message_cjk_search."""
    runs = re.findall(r"[\u4e00-\u9fff\u3400-\u4dbf]{2,}", text or "")
    out: list[str] = []
    for r in runs:
        for i in range(len(r) - 1):
            out.append(r[i:i + 2])
    return " ".join(out)


def _delete_t3_thread_rows(con: sqlite3.Connection, thread_id: str) -> None:
    """Delete a single T3 thread and its child rows in trigger-safe order,
    and append a `thread.deleted` tombstone event to `orchestration_events` so
    connected T3 mobile/web clients drop the replaced thread from their local cache.
    """
    import uuid as _uuid

    all_tables = {
        r[0]: (r[1] or "")
        for r in con.execute("SELECT name, sql FROM sqlite_master WHERE type='table'").fetchall()
    }

    # Capture existing thread payload before deleting so we can emit a schema-valid thread.deleted event
    if "orchestration_events" in all_tables:
        try:
            now_dt = dt.datetime.now(dt.timezone.utc)
            now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now_dt.microsecond // 1000:03d}Z"
            payload: dict[str, object] | None = None
            if "orchestration_v2_projection_threads" in all_tables:
                prow = con.execute(
                    "SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id = ?",
                    (thread_id,),
                ).fetchone()
                if prow and prow[0]:
                    parsed = json.loads(prow[0])
                    if isinstance(parsed, dict):
                        payload = parsed
            ev_row = con.execute(
                "SELECT MAX(stream_version), metadata_json, application_event_version FROM orchestration_events "
                "WHERE aggregate_kind = 'thread' AND stream_id = ?",
                (thread_id,),
            ).fetchone()
            if payload is not None:
                sver = (int(ev_row[0]) + 1) if (ev_row and ev_row[0] is not None) else 1
                meta_json = (ev_row[1] if (ev_row and ev_row[1]) else None) or json.dumps(
                    {"providerInstanceId": payload.get("providerInstanceId") or "codex"},
                    separators=(",", ":"),
                )
                aev = int(ev_row[2]) if (ev_row and ev_row[2] is not None) else 2
                payload["title"] = "Deleted thread"
                payload["updatedAt"] = now_iso
                payload["deletedAt"] = now_iso
                cmd_id = str(_uuid.uuid4())
                cur = con.execute(
                    "INSERT INTO orchestration_events ("
                    "event_id, aggregate_kind, stream_id, stream_version, event_type, "
                    "occurred_at, command_id, causation_event_id, correlation_id, "
                    "actor_kind, payload_json, metadata_json, application_event_version"
                    ") VALUES (?, 'thread', ?, ?, 'thread.deleted', ?, ?, NULL, ?, 'server', ?, ?, ?)",
                    (
                        f"event:{_uuid.uuid4()}",
                        thread_id,
                        sver,
                        now_iso,
                        cmd_id,
                        cmd_id,
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                        meta_json,
                        aev,
                    ),
                )
                if "orchestration_v2_projection_metadata" in all_tables and cur.lastrowid:
                    con.execute(
                        "UPDATE orchestration_v2_projection_metadata "
                        "SET last_sequence = MAX(last_sequence, ?), updated_at = ? "
                        "WHERE projection_name = 'thread-projections'",
                        (cur.lastrowid, now_iso),
                    )
        except Exception:
            pass

    thread_tables: list[str] = []
    for tname, sql in all_tables.items():
        if _is_fts_shadow_or_virtual(tname) or sql.upper().startswith("CREATE VIRTUAL TABLE"):
            continue
        if tname in ("orchestration_v2_projection_threads", "projection_threads"):
            continue
        cols = {r[1] for r in con.execute(f'PRAGMA table_info("{tname}")').fetchall()}
        if "thread_id" in cols:
            thread_tables.append(tname)

    priority_first = (
        "orchestration_v2_projection_turn_items",
        "orchestration_v2_projection_messages",
        "orchestration_v2_projection_runs",
    )
    priority_last = (
        "orchestration_v2_projection_turn_item_counts",
        "orchestration_v2_projection_thread_item_counts",
        "orchestration_v2_projection_turn_item_ordinal_buckets",
    )
    ordered = (
        [t for t in priority_first if t in thread_tables]
        + [t for t in thread_tables if t not in priority_first and t not in priority_last]
        + [t for t in priority_last if t in thread_tables]
    )
    for tname in ordered:
        con.execute(f'DELETE FROM "{tname}" WHERE thread_id = ?', (thread_id,))
    for parent_t in ("orchestration_v2_projection_threads", "projection_threads"):
        if parent_t in all_tables:
            con.execute(f'DELETE FROM "{parent_t}" WHERE thread_id = ?', (thread_id,))


def _probe_t3_defaults(con: sqlite3.Connection) -> tuple[str, str, dict[str, object]]:
    """Read default project_id, provider_instance_id, and modelSelection from existing T3 DB."""
    project_id = ""
    provider = "codex"
    model_sel: dict[str, object] = {"instanceId": "codex", "model": "gpt-6.3-astra", "options": []}
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "projection_projects" in tables:
        row = con.execute(
            "SELECT project_id, default_model_selection_json FROM projection_projects "
            "WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        if row and row[0]:
            project_id = str(row[0])
            if isinstance(row[1], str) and row[1].strip():
                try:
                    ms = json.loads(row[1])
                    if isinstance(ms, dict) and ms.get("model"):
                        model_sel = ms
                        provider = str(ms.get("instanceId") or provider)
                except Exception:
                    pass
    if "orchestration_v2_projection_threads" in tables:
        trow = con.execute(
            "SELECT project_id, default_provider, payload_json FROM orchestration_v2_projection_threads "
            "WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 1"
        ).fetchone()
        if trow:
            if not project_id and trow[0]:
                project_id = str(trow[0])
            if trow[1]:
                provider = str(trow[1])
            if isinstance(trow[2], str) and trow[2].strip():
                try:
                    tp = json.loads(trow[2])
                    if isinstance(tp, dict) and isinstance(tp.get("modelSelection"), dict):
                        model_sel = tp["modelSelection"]
                        provider = str(tp.get("providerInstanceId") or provider)
                except Exception:
                    pass
    return project_id, provider, model_sel


def import_sessions_to_t3_native(
    source_agent: str,
    session_ids: list[str],
    agy_dir: Path | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    mode: str = "compact",
    auto_restart: bool = True,
    sync_policy: str = "newer",
    log: LogFn | None = None,
) -> dict[str, object]:
    """0-token native SQLite import into T3 Code `statev2.sqlite` (full history visible in T3 UI).

    Safely stops running T3 service -> backs up DB -> writes thread/run/node/message/turn_item rows
    (letting SQLite triggers maintain counts & FTS) -> restarts T3 service.
    """
    import uuid as _uuid

    if not session_ids:
        raise ValueError("请先选择至少 1 条会话。")
    base_t3 = t3_dir or core.default_t3_dir()
    db_path = base_t3 / core.T3_DB_REL
    if not db_path.exists():
        raise FileNotFoundError(f"未找到 T3 数据库：{db_path}")

    all_meta = {
        str(s["id"]): s
        for s in list_agent_sessions(source_agent, agy_dir=agy_dir, t3_dir=base_t3, oc_data_dir=oc_data_dir)
    }
    existing_map = _index_existing_by_title(list_agent_sessions("t3", t3_dir=base_t3))

    # Pre-extract turns and decide what actually needs writing BEFORE stopping T3
    pending: list[tuple[str, str, list[dict[str, str]], str, str]] = []  # (sid, title, turns, updated_iso, old_tid)
    skipped: list[str] = []
    errors: list[str] = []
    now_dt = dt.datetime.now(dt.timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now_dt.microsecond // 1000:03d}Z"

    for sid in session_ids:
        meta = all_meta.get(sid, {"id": sid, "title": sid[:8], "updated_at": ""})
        title = str(meta.get("title") or sid[:8])
        title_key = title.strip().lower()
        turns = _extract_turns_for_agent(
            source_agent, sid, mode, agy_dir=agy_dir, t3_dir=base_t3, oc_data_dir=oc_data_dir
        )
        if not turns:
            errors.append(f"{title}: 未提取到有效对话内容")
            continue
        src_ep, src_iso_best = _resolve_actual_last_ep(turns, str(meta.get("updated_at") or ""))
        upd_iso = src_iso_best.strip() or now_iso

        old_entry = existing_map.get(title_key)
        old_tid = ""
        if old_entry is not None:
            old_tid, old_ep = old_entry
            if _decide_same_title_action(sync_policy, src_ep, old_ep) == "skip":
                skipped.append(title)
                if log:
                    log(f"[T3 原生跳过] {title}（策略：{sync_policy}，T3 服务端已存在同名线程）")
                continue
        pending.append((sid, title, turns, upd_iso, old_tid))

    if not pending:
        return {
            "imported": 0,
            "replaced": 0,
            "skipped": skipped,
            "titles": [],
            "errors": errors,
            "directory": str(base_t3),
            "mode": "native-sqlite",
        }

    running = core.is_t3_running()
    was_running = bool(running)
    if running:
        if not auto_restart:
            raise RuntimeError(f"检测到 T3 Code 正在运行（{', '.join(running)}），请先停止后再写入。")
        core.stop_t3(log=log)

    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = core.BACKUP_ROOT / f"t3-import-{ts}"
    core.backup_t3_state(base_t3, backup_dir)
    if log:
        log(f"[T3 原生导入] 已备份 statev2.sqlite 到 {backup_dir}")

    core._checkpoint_and_clean_wal(db_path)
    imported_titles: list[str] = []
    imported_tids: list[str] = []
    replaced_titles: list[str] = []

    try:
        with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as con:
            project_id, provider, model_sel = _probe_t3_defaults(con)
            if not project_id:
                raise RuntimeError("T3 数据库中未找到可用项目（projection_projects 为空）。")

            t_cols = {r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_threads)").fetchall()}
            r_cols = {r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_runs)").fetchall()}
            n_cols = {r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_nodes)").fetchall()}
            m_cols = {r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_messages)").fetchall()}
            ti_cols = {r[1] for r in con.execute("PRAGMA table_info(orchestration_v2_projection_turn_items)").fetchall()}
            pos_exists = bool(
                con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='orchestration_v2_turn_item_positions'"
                ).fetchone()
            )

            def _insert_dict(table: str, cols_avail: set[str], values: dict[str, object]) -> None:
                filtered = {k: v for k, v in values.items() if k in cols_avail}
                ks = ", ".join(f'"{k}"' for k in filtered)
                ph = ", ".join("?" for _ in filtered)
                con.execute(f'INSERT INTO "{table}" ({ks}) VALUES ({ph})', list(filtered.values()))

            for _sid, title, turns, upd_iso, old_tid in pending:
                if old_tid:
                    _delete_t3_thread_rows(con, old_tid)

                new_tid = str(_uuid.uuid4())
                upd_iso = _to_utc_ms_iso(upd_iso, now_iso)
                first_ts = _to_utc_ms_iso(str(turns[0].get("created_at") or ""), upd_iso)
                last_ts = _to_utc_ms_iso(str(turns[-1].get("created_at") or ""), upd_iso)
                thread_payload = {
                    "createdBy": "user",
                    "creationSource": "server",
                    "id": new_tid,
                    "projectId": project_id,
                    "title": title,
                    "providerInstanceId": provider,
                    "modelSelection": model_sel,
                    "runtimeMode": "full-access",
                    "interactionMode": "default",
                    "branch": None,
                    "worktreePath": None,
                    "pullRequests": [],
                    "activeProviderThreadId": None,
                    "lineage": {"parentThreadId": None, "relationshipToParent": None, "rootThreadId": new_tid},
                    "forkedFrom": None,
                    "createdAt": first_ts,
                    "updatedAt": last_ts,
                    "archivedAt": None,
                    "settledOverride": "active",
                    "settledAt": None,
                    "unsettledAt": now_iso,
                    "snoozedUntil": None,
                    "snoozedAt": None,
                    "lastVisitedAt": last_ts,
                    "titleRegeneration": None,
                    "titleRenamed": True,
                    "deletedAt": None,
                }
                _insert_dict(
                    "orchestration_v2_projection_threads",
                    t_cols,
                    {
                        "thread_id": new_tid,
                        "project_id": project_id,
                        "title": title,
                        "default_provider": provider,
                        "runtime_mode": "full-access",
                        "interaction_mode": "default",
                        "active_provider_thread_id": None,
                        "created_at": first_ts,
                        "updated_at": last_ts,
                        "archived_at": None,
                        "deleted_at": None,
                        "payload_json": json.dumps(thread_payload, ensure_ascii=False),
                        "provider_instance_id": provider,
                        "fork_run_ids_json": None,
                    },
                )

                # Group turns into runs (each user message starts a new run)
                run_groups: list[list[dict[str, str]]] = []
                for t in turns:
                    role = "user" if str(t.get("role") or "").lower() in ("user", "human") else "assistant"
                    item = {"role": role, "text": str(t.get("text") or ""), "created_at": _to_utc_ms_iso(str(t.get("created_at") or ""), last_ts)}
                    if not run_groups or role == "user":
                        run_groups.append([item])
                    else:
                        run_groups[-1].append(item)

                for r_idx, group in enumerate(run_groups, start=1):
                    run_id = f"run:thread:{new_tid}:ordinal:{r_idx}"
                    root_node_id = f"node:run:{_uuid.uuid4().hex[:20]}"
                    r_start = group[0]["created_at"] or first_ts
                    r_end = group[-1]["created_at"] or last_ts
                    first_user_msg_id = str(_uuid.uuid4())

                    run_payload = {
                        "id": run_id,
                        "threadId": new_tid,
                        "ordinal": r_idx,
                        "providerInstanceId": provider,
                        "modelSelection": model_sel,
                        "providerThreadId": None,
                        "userMessageId": first_user_msg_id,
                        "rootNodeId": root_node_id,
                        "activeAttemptId": None,
                        "status": "completed",
                        "queuePosition": None,
                        "requestedAt": r_start,
                        "startedAt": r_start,
                        "completedAt": r_end,
                        "checkpointId": None,
                        "contextHandoffId": None,
                    }
                    _insert_dict(
                        "orchestration_v2_projection_runs",
                        r_cols,
                        {
                            "run_id": run_id,
                            "thread_id": new_tid,
                            "ordinal": r_idx,
                            "provider": provider,
                            "provider_thread_id": None,
                            "status": "completed",
                            "requested_at": r_start,
                            "completed_at": r_end,
                            "payload_json": json.dumps(run_payload, ensure_ascii=False),
                            "provider_instance_id": provider,
                            "model_anchor": 1,
                        },
                    )

                    node_payload = {
                        "id": root_node_id,
                        "threadId": new_tid,
                        "runId": run_id,
                        "parentNodeId": None,
                        "rootNodeId": root_node_id,
                        "kind": "root_turn",
                        "status": "completed",
                        "countsForRun": True,
                        "providerThreadId": None,
                        "providerTurnId": None,
                        "nativeItemRef": None,
                        "runtimeRequestId": None,
                        "checkpointScopeId": None,
                        "startedAt": r_start,
                        "completedAt": r_end,
                    }
                    _insert_dict(
                        "orchestration_v2_projection_nodes",
                        n_cols,
                        {
                            "node_id": root_node_id,
                            "thread_id": new_tid,
                            "run_id": run_id,
                            "parent_node_id": None,
                            "root_node_id": root_node_id,
                            "kind": "root_turn",
                            "status": "completed",
                            "provider_thread_id": None,
                            "provider_turn_id": None,
                            "runtime_request_id": None,
                            "checkpoint_scope_id": None,
                            "started_at": r_start,
                            "completed_at": r_end,
                            "payload_json": json.dumps(node_payload, ensure_ascii=False),
                        },
                    )

                    for m_idx, msg in enumerate(group, start=1):
                        m_role = msg["role"]
                        m_text = msg["text"]
                        m_ts = msg["created_at"] or r_start
                        msg_id = first_user_msg_id if (m_idx == 1 and m_role == "user") else str(_uuid.uuid4())
                        m_node_id = root_node_id if m_role == "user" else f"node:msg:{msg_id}"
                        if m_role == "assistant":
                            an_payload = {
                                "id": m_node_id,
                                "threadId": new_tid,
                                "runId": run_id,
                                "parentNodeId": root_node_id,
                                "rootNodeId": root_node_id,
                                "kind": "assistant_message",
                                "status": "completed",
                                "countsForRun": False,
                                "providerThreadId": None,
                                "providerTurnId": None,
                                "nativeItemRef": None,
                                "runtimeRequestId": None,
                                "checkpointScopeId": None,
                                "startedAt": m_ts,
                                "completedAt": m_ts,
                            }
                            _insert_dict(
                                "orchestration_v2_projection_nodes",
                                n_cols,
                                {
                                    "node_id": m_node_id,
                                    "thread_id": new_tid,
                                    "run_id": run_id,
                                    "parent_node_id": root_node_id,
                                    "root_node_id": root_node_id,
                                    "kind": "assistant_message",
                                    "status": "completed",
                                    "started_at": m_ts,
                                    "completed_at": m_ts,
                                    "payload_json": json.dumps(an_payload, ensure_ascii=False),
                                },
                            )

                        msg_payload = {
                            "createdBy": "user" if m_role == "user" else "agent",
                            "creationSource": "server",
                            "id": msg_id,
                            "threadId": new_tid,
                            "runId": run_id,
                            "nodeId": m_node_id,
                            "role": m_role,
                            "text": m_text,
                            "attachments": [],
                            "streaming": False,
                            "createdAt": m_ts,
                            "updatedAt": m_ts,
                        }
                        _insert_dict(
                            "orchestration_v2_projection_messages",
                            m_cols,
                            {
                                "message_id": msg_id,
                                "thread_id": new_tid,
                                "run_id": run_id,
                                "node_id": m_node_id,
                                "role": m_role,
                                "streaming": 0,
                                "created_at": m_ts,
                                "updated_at": m_ts,
                                "payload_json": json.dumps(msg_payload, ensure_ascii=False),
                                "search_text": m_text,
                                "cjk_bigrams": _cjk_bigrams(m_text),
                            },
                        )

                        ordinal = r_idx * 1_000_000 + m_idx
                        ti_id = f"turn-item:message:{msg_id}"
                        ti_type = "user_message" if m_role == "user" else "assistant_message"
                        ti_payload: dict[str, object] = {
                            "id": ti_id,
                            "threadId": new_tid,
                            "runId": run_id,
                            "nodeId": m_node_id,
                            "providerThreadId": None,
                            "providerTurnId": None,
                            "nativeItemRef": None,
                            "parentItemId": None,
                            "ordinal": ordinal,
                            "status": "completed",
                            "title": None,
                            "startedAt": m_ts,
                            "completedAt": m_ts,
                            "updatedAt": m_ts,
                            "type": ti_type,
                            "messageId": msg_id,
                            "text": m_text,
                        }
                        if m_role == "user":
                            ti_payload.update({"createdBy": "user", "creationSource": "server", "inputIntent": "turn_start", "attachments": []})
                        else:
                            ti_payload["streaming"] = False

                        _insert_dict(
                            "orchestration_v2_projection_turn_items",
                            ti_cols,
                            {
                                "turn_item_id": ti_id,
                                "thread_id": new_tid,
                                "run_id": run_id,
                                "node_id": m_node_id,
                                "provider_thread_id": None,
                                "provider_turn_id": None,
                                "parent_item_id": None,
                                "ordinal": ordinal,
                                "type": ti_type,
                                "status": "completed",
                                "updated_at": m_ts,
                                "payload_json": json.dumps(ti_payload, ensure_ascii=False),
                                "inline_work_output": 0,
                            },
                        )
                        if pos_exists:
                            con.execute(
                                "INSERT OR REPLACE INTO orchestration_v2_turn_item_positions (thread_id, turn_item_id, ordinal) "
                                "VALUES (?, ?, ?)",
                                (new_tid, ti_id, ordinal),
                            )

                imported_titles.append(title)
                imported_tids.append(new_tid)
                if old_tid:
                    replaced_titles.append(title)
                if log:
                    act = "覆盖更新" if old_tid else "写入"
                    log(f"[T3 原生 0-token {act}] 成功：{title}（{len(turns)} 条消息）")

            con.commit()
    finally:
        core._checkpoint_and_clean_wal(db_path)
        if auto_restart and was_running:
            try:
                core.start_t3(log=log)
                # Trigger T3 Connect / mobile broadcast for newly inserted threads (0-token)
                t3_bin = _find_t3_bin()
                if t3_bin and imported_tids:
                    import time
                    time.sleep(1.5)
                    for ntid in imported_tids:
                        try:
                            subprocess.run(
                                [t3_bin, "thread", "unsettle", "--base-dir", str(base_t3), ntid],
                                capture_output=True, text=True, timeout=10,
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                            )
                        except Exception:
                            pass
            except Exception as exc:
                if log:
                    log(f"[警告] T3 写入完成，但自动重启服务失败：{exc}")

    return {
        "imported": len(imported_titles),
        "replaced": len(replaced_titles),
        "skipped": skipped,
        "titles": imported_titles,
        "errors": errors,
        "directory": str(base_t3),
        "mode": "native-sqlite",
    }


def _agy_ls_call(addr: str, csrf: str, method: str, payload: dict[str, object], timeout: float = 15.0) -> dict[str, object]:
    """Call Antigravity's official local Connect HTTP+JSON ConversationService."""
    import urllib.request

    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def _discover_agy_ls(agy_dir: Path) -> tuple[str, str] | None:
    """Discover a live Antigravity Language Server (addr, csrf_token) for `agy_dir`
    (falling back to other detected Antigravity dirs if `agy_dir` has no running daemon).
    """
    candidates: list[tuple[str, str]] = []
    search_dirs: list[Path] = [agy_dir]
    try:
        for d in core.detect_antigravity_dirs():
            if d not in search_dirs:
                search_dirs.append(d)
    except Exception:
        pass

    seen_addrs: set[str] = set()
    for sdir in search_dirs:
        daemon_dir = sdir / "daemon"
        if not daemon_dir.is_dir():
            continue
        for fp in sorted(daemon_dir.glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                port = int(data.get("httpPort") or 0)
                csrf = str(data.get("csrfToken") or "").strip()
                pid = int(data.get("pid") or 0)
                if port <= 0 or not csrf:
                    continue
                if os.name != "nt" and pid > 0:
                    try:
                        os.kill(pid, 0)
                    except OSError:
                        continue
                addr = f"127.0.0.1:{port}"
                if addr not in seen_addrs:
                    seen_addrs.add(addr)
                    candidates.append((addr, csrf))
            except Exception:
                continue

    env_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    env_csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if env_addr and env_csrf and env_addr not in seen_addrs:
        candidates.append((env_addr, env_csrf))

    for addr, csrf in candidates:
        try:
            _agy_ls_call(addr, csrf, "ListConversations", {"pageSize": 1}, timeout=2.5)
            return addr, csrf
        except Exception:
            continue
    return None


def import_sessions_to_agy_cli(
    source_agent: str,
    session_ids: list[str],
    agy_dir: Path | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    mode: str = "compact",
    sync_policy: str = "newer",
    log: LogFn | None = None,
) -> dict[str, object]:
    """Import sessions into Antigravity via official ConversationService API (when App is running)
    or fallback to official `agy --print-timeout 60s -p <prompt>` CLI pointing to lean handoff files.
    """
    if not session_ids:
        raise ValueError("请先选择至少 1 条会话。")

    base_agy = agy_dir or core.default_antigravity_dir()
    ls_info = _discover_agy_ls(base_agy)
    agy_bin = "" if ls_info else _find_agy_bin()
    if not ls_info and not agy_bin:
        raise RuntimeError(
            "未检测到运行中的 Antigravity App 服务，且未在本机找到 `agy` CLI 命令，无法写入 Antigravity。"
        )

    all_meta = {
        str(s["id"]): s
        for s in list_agent_sessions(source_agent, agy_dir=base_agy, t3_dir=t3_dir, oc_data_dir=oc_data_dir)
    }
    existing_map = _index_existing_by_title(list_agent_sessions("agy", agy_dir=base_agy))
    if ls_info is not None:
        try:
            live_resp = _agy_ls_call(ls_info[0], ls_info[1], "ListConversations", {"pageSize": 100, "includeArchived": False}, timeout=5.0)
            for conv in live_resp.get("conversations") or []:
                cid = str(conv.get("id") or "")
                ann = conv.get("annotations") or {}
                st = conv.get("state") or {}
                t_live = str(ann.get("title") or st.get("summary") or "").strip().lower()
                if not cid or not t_live:
                    continue
                ep_live = _parse_ts_epoch(str(st.get("updateTime") or ""))
                prev = existing_map.get(t_live)
                if prev is None or ep_live > prev[1]:
                    existing_map[t_live] = (cid, ep_live)
        except Exception:
            pass
    out_dir = HANDOFF_DIR / "for-agy"
    out_dir.mkdir(parents=True, exist_ok=True)

    imported: list[str] = []
    replaced: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    cur_conv_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()

    for sid in session_ids:
        meta = all_meta.get(sid, {"id": sid, "title": sid[:8], "updated_at": ""})
        title = str(meta.get("title") or sid[:8])
        title_key = title.strip().lower()
        turns = _extract_turns_for_agent(
            source_agent, sid, mode, agy_dir=base_agy, t3_dir=t3_dir, oc_data_dir=oc_data_dir
        )
        if not turns:
            errors.append(f"{title}: 未提取到有效对话内容")
            continue

        src_ep, _src_iso_best = _resolve_actual_last_ep(turns, str(meta.get("updated_at") or ""))

        old_entry = existing_map.get(title_key)
        old_cid = ""
        if old_entry is not None:
            old_cid, old_ep = old_entry
            if _decide_same_title_action(sync_policy, src_ep, old_ep) == "skip":
                skipped.append(title)
                if log:
                    log(f"[AGY 跳过] {title}（策略：{sync_policy}，Antigravity 已存在同名会话）")
                continue

        exp = export_sessions_handoff(
            source_agent,
            [sid],
            agy_dir=base_agy,
            t3_dir=t3_dir,
            oc_data_dir=oc_data_dir,
            mode=mode,
            fmt="md",
            out_dir=out_dir,
            log=None,
        )
        handoff_file = exp["files"][0]
        prompt = (
            f"会话标题：{title}。来源 {source_agent} 的历史上下文（共 {len(turns)} 轮）已保存至 {handoff_file}。"
            f"不要读取文件，请直接回复 OK。"
        )

        if ls_info is not None:
            addr, csrf = ls_info
            try:
                _agy_ls_call(
                    addr,
                    csrf,
                    "CreateConversation",
                    {
                        "title": title,
                        "model": "flash_lite",
                        "prompt": [{"text": prompt}],
                    },
                    timeout=20.0,
                )
                if old_cid and old_cid != cur_conv_id:
                    try:
                        _agy_ls_call(addr, csrf, "DeleteConversation", {"conversationId": old_cid}, timeout=10.0)
                    except Exception:
                        pass
                imported.append(title)
                if old_cid:
                    replaced.append(title)
                if log:
                    act = "覆盖更新" if old_cid else "新建会话"
                    log(f"[AGY App 官方接口{act}] 成功：{title} -> {handoff_file}")
            except Exception as exc:
                err = str(exc)[:200]
                errors.append(f"{title}: {err}")
                if log:
                    log(f"[AGY App 接口写入失败] {title}: {err}")
            continue

        # Fallback: official `agy` CLI (`--print-timeout` MUST precede `-p <prompt>`;
        # omit `--model` because `agy` CLI does not accept `flash_lite` tier alias)
        cmd = [agy_bin, "--print-timeout", "60s"]
        if old_cid:
            cmd.extend(["-r", old_cid])
        cmd.extend(["-p", prompt])
        env = os.environ.copy()
        env["JETSKI_APP_DATA_DIR"] = base_agy.name

        res = subprocess.run(
            cmd,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=75,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if res.returncode == 0:
            imported.append(title)
            if old_cid:
                replaced.append(title)
            if log:
                act = "更新已有会话" if old_cid else "新建会话"
                log(f"[AGY CLI {act}] 成功：{title} -> {handoff_file}")
        else:
            err = (res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}")[:200]
            errors.append(f"{title}: {err}")
            if log:
                log(f"[AGY CLI 同步失败] {title}: {err}")

    return {
        "imported": len(imported),
        "replaced": len(replaced),
        "skipped": skipped,
        "titles": imported,
        "errors": errors,
        "directory": str(base_agy),
        "mode": "native-ls-api" if ls_info is not None else "native-cli",
    }


def import_sessions_to_target(
    source_agent: str,
    target_agent: str,
    session_ids: list[str],
    agy_dir: Path | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    mode: str = "compact",
    directory: str = "",
    home: Path | None = None,
    sync_policy: str = "newer",
    log: LogFn | None = None,
) -> dict[str, object]:
    """Import selected sessions into the chosen target agent using its safest native format.

    - opencode: native `opencode session import` CLI
    - t3:       native 0-token SQLite write into `statev2.sqlite`
    - agy:      native `agy -p` CLI pointing to lean handoff file
    - claude:   native `~/.claude/projects/<slug>/<uuid>.jsonl`
    - codex:    native `~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<uuid>.jsonl`
    - deepseek: structured JSON session under `~/.deepseek/sessions/`

    sync_policy: 'newer' (default, replace only when source is newer),
                 'overwrite' (force replace same-title sessions),
                 'skip' (only add missing titles).
    """
    import uuid as _uuid

    if not session_ids:
        raise ValueError("请先选择至少 1 条会话。")

    if target_agent == "opencode":
        res = import_sessions_to_opencode(
            source_agent,
            session_ids,
            agy_dir=agy_dir,
            t3_dir=t3_dir,
            oc_data_dir=oc_data_dir,
            mode=mode,
            directory=directory,
            sync_policy=sync_policy,
            log=log,
        )
        res["mode"] = "native-cli"
        return res

    if target_agent == "t3":
        return import_sessions_to_t3_native(
            source_agent,
            session_ids,
            agy_dir=agy_dir,
            t3_dir=t3_dir,
            oc_data_dir=oc_data_dir,
            mode=mode,
            sync_policy=sync_policy,
            log=log,
        )

    if target_agent == "agy":
        return import_sessions_to_agy_cli(
            source_agent,
            session_ids,
            agy_dir=agy_dir,
            t3_dir=t3_dir,
            oc_data_dir=oc_data_dir,
            mode=mode,
            sync_policy=sync_policy,
            log=log,
        )

    h = home or Path.home()
    target_dir = directory.strip() or str(h)
    all_meta = {
        str(s["id"]): s
        for s in list_agent_sessions(source_agent, agy_dir=agy_dir, t3_dir=t3_dir, oc_data_dir=oc_data_dir, home=h)
    }
    if target_agent == "claude":
        existing_map = _index_existing_by_title(_list_claude_sessions(home=h))
    elif target_agent == "codex":
        existing_map = _index_existing_by_title(_list_codex_sessions(home=h))
    elif target_agent == "deepseek":
        existing_map = _index_existing_by_title(_list_deepseek_sessions(home=h))
    else:
        existing_map = {}

    now = dt.datetime.now(dt.timezone.utc)
    written: list[str] = []
    replaced = 0
    skipped: list[str] = []
    errors: list[str] = []

    for sid in session_ids:
        meta = all_meta.get(sid, {"id": sid, "title": sid[:8], "updated_at": ""})
        title = str(meta.get("title") or sid[:8])
        title_key = title.strip().lower()
        turns = _extract_turns_for_agent(
            source_agent, sid, mode, agy_dir=agy_dir, t3_dir=t3_dir, oc_data_dir=oc_data_dir
        )
        if not turns:
            errors.append(f"{title}: 未提取到有效对话内容")
            continue

        src_ep, src_iso_best = _resolve_actual_last_ep(turns, str(meta.get("updated_at") or ""))

        old_entry = existing_map.get(title_key)
        old_path_to_remove: Path | None = None
        if old_entry is not None:
            old_path_str, old_ep = old_entry
            if _decide_same_title_action(sync_policy, src_ep, old_ep) == "skip":
                skipped.append(title)
                if log:
                    log(f"[{target_agent} 跳过] {title}（策略：{sync_policy}，目标已存在同名会话）")
                continue
            old_path_to_remove = Path(old_path_str)

        src_dt = dt.datetime.fromtimestamp(src_ep, tz=dt.timezone.utc) if src_ep > 0 else now
        src_iso = _to_utc_ms_iso(src_iso_best, src_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"))
        new_id = str(_uuid.uuid4())
        out_path: Path | None = None

        if target_agent == "claude":
            slug = re.sub(r"[^A-Za-z0-9._-]+", "-", target_dir).strip("-") or "default"
            dest_root = h / ".claude" / "projects" / slug
            dest_root.mkdir(parents=True, exist_ok=True)
            out_path = dest_root / f"{new_id}.jsonl"
            lines = [json.dumps({"type": "summary", "summary": title}, ensure_ascii=False)]
            parent_uuid: str | None = None
            for t in turns:
                row_uuid = str(_uuid.uuid4())
                role = "user" if str(t["role"]).lower() in ("user", "human") else "assistant"
                content = t["text"] if role == "user" else [{"type": "text", "text": t["text"]}]
                rec = {
                    "type": role,
                    "uuid": row_uuid,
                    "parentUuid": parent_uuid,
                    "sessionId": new_id,
                    "cwd": target_dir,
                    "timestamp": _to_utc_ms_iso(str(t.get("created_at") or ""), src_iso),
                    "message": {"role": role, "content": content},
                }
                lines.append(json.dumps(rec, ensure_ascii=False))
                parent_uuid = row_uuid
            out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            if log:
                log(f"[Claude 导入] 已写入 {out_path.name}（标题：{title}，{len(turns)} 条）")

        elif target_agent == "codex":
            dest_root = h / ".codex" / "sessions" / src_dt.strftime("%Y") / src_dt.strftime("%m") / src_dt.strftime("%d")
            dest_root.mkdir(parents=True, exist_ok=True)
            out_path = dest_root / f"rollout-{src_dt.strftime('%Y-%m-%dT%H-%M-%S')}-{new_id}.jsonl"
            lines = [
                json.dumps(
                    {
                        "type": "session_meta",
                        "timestamp": src_iso,
                        "payload": {"id": new_id, "cwd": target_dir, "title": title, "origin": f"ai-sync:{source_agent}"},
                    },
                    ensure_ascii=False,
                )
            ]
            for t in turns:
                role = "user" if str(t["role"]).lower() in ("user", "human") else "assistant"
                ctype = "input_text" if role == "user" else "output_text"
                lines.append(
                    json.dumps(
                        {
                            "type": "response_item",
                            "timestamp": _to_utc_ms_iso(str(t.get("created_at") or ""), src_iso),
                            "payload": {"role": role, "content": [{"type": ctype, "text": t["text"]}]},
                        },
                        ensure_ascii=False,
                    )
                )
            out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            if log:
                log(f"[Codex 导入] 已写入 {out_path.name}（标题：{title}，{len(turns)} 条）")

        elif target_agent == "deepseek":
            dest_root = h / ".deepseek" / "sessions"
            dest_root.mkdir(parents=True, exist_ok=True)
            out_path = dest_root / f"{_safe_slug(title)}-{new_id[:8]}.json"
            payload = {
                "id": new_id,
                "title": title,
                "source_agent": source_agent,
                "directory": target_dir,
                "updated_at": src_iso,
                "messages": [
                    {
                        "role": "user" if str(t["role"]).lower() in ("user", "human") else "assistant",
                        "content": t["text"],
                        "timestamp": _to_utc_ms_iso(str(t.get("created_at") or ""), src_iso),
                    }
                    for t in turns
                ],
            }
            out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            if log:
                log(f"[DeepSeek 导入] 已写入 {out_path.name}（标题：{title}，{len(turns)} 条）")
        else:
            raise ValueError(f"不支持的目标 Agent：{target_agent}")

        if out_path is not None:
            if src_ep > 0:
                try:
                    os.utime(out_path, (src_ep, src_ep))
                except OSError:
                    pass
            written.append(str(out_path))
            # Delete older duplicate ONLY after the new file is safely written
            if old_path_to_remove is not None and old_path_to_remove != out_path:
                try:
                    old_path_to_remove.unlink(missing_ok=True)
                    replaced += 1
                except OSError:
                    pass

    return {
        "imported": len(written),
        "replaced": replaced,
        "skipped": skipped,
        "files": written,
        "errors": errors,
        "directory": str(Path(written[0]).parent) if written else target_dir,
        "mode": "native-file",
    }


def aggregate_and_sync_all_agents(
    agy_dir: Path | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    sources: list[str] | None = None,
    targets: list[str] | None = None,
    mode: str = "compact",
    oc_directory: str = "",
    home: Path | None = None,
    sync_policy: str = "newer",
    log: LogFn | None = None,
) -> dict[str, object]:
    """Aggregate sessions from selected source agents, keep newest per title, and sync to selected targets."""
    all_sources = tuple(sources) if sources is not None else ("agy", "opencode", "t3", "claude", "codex", "deepseek")
    target_list = targets if targets is not None else ["opencode", "claude", "codex", "deepseek", "agy", "t3"]

    collected: list[dict[str, object]] = []
    for ag in all_sources:
        if ag == "agy":
            rows = list_agent_sessions(ag, agy_dir=agy_dir, t3_dir=t3_dir, oc_data_dir=oc_data_dir)
        elif ag == "t3":
            rows = list_agent_sessions(ag, agy_dir=agy_dir, t3_dir=t3_dir, oc_data_dir=oc_data_dir)
        elif ag == "opencode":
            rows = list_agent_sessions(ag, agy_dir=agy_dir, t3_dir=t3_dir, oc_data_dir=oc_data_dir)
        elif ag == "claude":
            rows = _list_claude_sessions(home=home)
        elif ag == "codex":
            rows = _list_codex_sessions(home=home)
        else:
            rows = _list_deepseek_sessions(home=home)
        for r in rows:
            r["_epoch"] = _parse_ts_epoch(str(r.get("updated_at") or ""))
            collected.append(r)

    winners: dict[str, dict[str, object]] = {}
    dup_resolved = 0
    for r in collected:
        key = str(r.get("title") or "").strip().lower()
        if not key:
            continue
        prev = winners.get(key)
        if prev is None:
            winners[key] = r
        else:
            dup_resolved += 1
            if float(r["_epoch"]) > float(prev["_epoch"]):
                winners[key] = r

    if log:
        log(f"[全端汇总] 共扫描 {len(collected)} 条会话 → 去重后 {len(winners)} 个唯一标题（合并冲突 {dup_resolved} 组，保留最新）")

    per_target: dict[str, dict[str, object]] = {}
    for tgt in target_list:
        by_src: dict[str, list[str]] = {}
        for w in winners.values():
            if w["agent"] == tgt:
                continue
            by_src.setdefault(str(w["agent"]), []).append(str(w["id"]))
        t_imp = 0
        t_rep = 0
        t_skip = 0
        t_err = 0
        for src_ag, ids in by_src.items():
            try:
                res = import_sessions_to_target(
                    src_ag,
                    tgt,
                    ids,
                    agy_dir=agy_dir,
                    t3_dir=t3_dir,
                    oc_data_dir=oc_data_dir,
                    mode=mode,
                    directory=oc_directory,
                    home=home,
                    sync_policy=sync_policy,
                    log=log,
                )
                t_imp += int(res.get("imported") or 0)
                t_rep += int(res.get("replaced") or 0)
                t_skip += len(res.get("skipped") or [])
                t_err += len(res.get("errors") or [])
            except Exception as exc:
                t_err += 1
                if log:
                    log(f"[全端汇总警告] {src_ag} → {tgt} 失败：{exc}")
        per_target[tgt] = {"imported": t_imp, "replaced": t_rep, "skipped": t_skip, "errors": t_err}
        if log:
            tag = "原生0-token" if tgt in ("opencode", "t3", "claude", "codex", "deepseek") else "官方接口/CLI"
            log(f"[全端汇总 → {tgt} ({tag})] 写入 {t_imp} / 覆盖 {t_rep} / 跳过 {t_skip} / 异常 {t_err}")

    return {
        "total_scanned": len(collected),
        "unique_titles": len(winners),
        "dup_resolved": dup_resolved,
        "per_target": per_target,
    }
