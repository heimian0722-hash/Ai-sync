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


def cleanup_t3_orphans(t3_dir: Path, force: bool = False, log: LogFn | None = None) -> dict[str, int]:
    running = core.is_t3_running()
    if running and not force:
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


def cleanup_opencode_orphans(oc_data_dir: Path, force: bool = False, log: LogFn | None = None) -> dict[str, int]:
    running = core.is_opencode_running()
    if running and not force:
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


def list_agent_sessions(
    agent: str,
    agy_dir: Path | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    if agent == "agy":
        base = agy_dir or core.default_antigravity_dir()
        sum_db = base / core.SUMMARIES_DB
        valid = core.get_valid_conv_ids(base)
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
        for cid in valid:
            ann = base / "annotations" / f"{cid}.pbtxt"
            title, mtime = titles.get(cid, ("", ""))
            if not title and ann.exists():
                title = core.parse_pbtxt_title(ann)
            tx = base / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            items.append({
                "agent": "agy",
                "id": cid,
                "title": title or cid[:8],
                "updated_at": mtime,
                "has_transcript": tx.exists(),
            })
        items.sort(key=lambda x: str(x["updated_at"]), reverse=True)
        return items

    if agent == "t3":
        base = t3_dir or core.default_t3_dir()
        db_path = base / core.T3_DB_REL
        if not db_path.exists():
            return []
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)) as con:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "orchestration_v2_projection_threads" in tables:
                    for tid, title, upd in con.execute(
                        "SELECT thread_id, title, updated_at FROM orchestration_v2_projection_threads "
                        "WHERE deleted_at IS NULL ORDER BY updated_at DESC"
                    ).fetchall():
                        items.append({
                            "agent": "t3",
                            "id": str(tid),
                            "title": str(title or str(tid)[:8]),
                            "updated_at": str(upd or ""),
                        })
        except sqlite3.Error:
            pass
        return items

    if agent == "opencode":
        base = oc_data_dir or core.default_opencode_data_dir()
        db_path = base / core.OPENCODE_DB_NAME
        if not db_path.exists():
            return []
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=10)) as con:
                for sid, title, upd in con.execute(
                    "SELECT id, title, time_updated FROM session_v2 ORDER BY time_updated DESC"
                ).fetchall():
                    ts_str = ""
                    if isinstance(upd, (int, float)) and upd > 0:
                        sec = upd / 1000.0 if upd > 1e12 else upd
                        ts_str = dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc).isoformat()
                    items.append({
                        "agent": "opencode",
                        "id": str(sid),
                        "title": str(title or str(sid)[:8]),
                        "updated_at": ts_str,
                    })
        except sqlite3.Error:
            pass
        return items

    if agent == "claude":
        return _list_claude_sessions(home=None)

    if agent == "codex":
        return _list_codex_sessions(home=None)

    if agent == "deepseek":
        return _list_deepseek_sessions(home=None)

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
            upd = dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).isoformat()
            items.append({
                "agent": "claude",
                "id": str(jf),
                "title": _read_jsonl_first_title(jf, jf.stem[:12]),
                "updated_at": upd,
                "variant": base.name,
            })
    items.sort(key=lambda x: str(x["updated_at"]), reverse=True)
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
            upd = dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).isoformat()
            items.append({
                "agent": "codex",
                "id": str(jf),
                "title": _read_jsonl_first_title(jf, jf.stem[:16]),
                "updated_at": upd,
                "variant": base.name,
            })
    items.sort(key=lambda x: str(x["updated_at"]), reverse=True)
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
                title = _read_jsonl_first_title(fp, fp.stem[:16]) if fp.suffix == ".jsonl" else fp.stem[:24]
                upd = dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).isoformat()
                items.append({
                    "agent": "deepseek",
                    "id": str(fp),
                    "title": title,
                    "updated_at": upd,
                    "variant": base.name,
                })
    items.sort(key=lambda x: str(x["updated_at"]), reverse=True)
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


def build_opencode_import_payload(
    title: str,
    turns: list[dict[str, str]],
    directory: str = "",
) -> dict[str, object]:
    """Build an OpenCode v2 native session import JSON payload preserving title and order."""
    import secrets
    import time

    now_ms = int(time.time() * 1000)
    ses_id = f"ses_{secrets.token_hex(12)}"
    messages: list[dict[str, object]] = []
    created_ms = now_ms
    last_ms = now_ms
    prev_ms = now_ms - max(1, len(turns)) * 1000

    for idx, t in enumerate(turns):
        txt = str(t.get("text") or "").strip()
        if not txt:
            continue
        t_ms = _parse_ts_ms(str(t.get("created_at") or ""), prev_ms + (idx + 1) * 100)
        if idx == 0:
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
                "time": {"created": t_ms, "completed": t_ms + 1},
                "agent": "build",
                "content": [{"type": "text", "text": txt}],
                "finish": "stop",
            })

    target_dir = directory.strip() or str(Path.home())
    return {
        "info": {
            "id": ses_id,
            "projectID": "global",
            "title": (title or "Imported Session").strip(),
            "time": {"created": created_ms, "updated": last_ms},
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


def import_sessions_to_opencode(
    source_agent: str,
    session_ids: list[str],
    agy_dir: Path | None = None,
    t3_dir: Path | None = None,
    oc_data_dir: Path | None = None,
    mode: str = "compact",
    directory: str = "",
    log: LogFn | None = None,
) -> dict[str, object]:
    """Convert selected sessions into OpenCode v2 JSON and import via native `opencode session import`."""
    if not session_ids:
        raise ValueError("请先选择至少 1 条会话。")
    oc_bin = _find_opencode_bin()
    if not oc_bin:
        raise RuntimeError("未在本机找到 `opencode` 命令，无法执行原生导入（可改用导出交接包）。")

    all_meta = {
        str(s["id"]): s
        for s in list_agent_sessions(source_agent, agy_dir=agy_dir, t3_dir=t3_dir, oc_data_dir=oc_data_dir)
    }
    target_dir = directory.strip() or str(Path.home())
    imported_titles: list[str] = []
    errors: list[str] = []

    import tempfile
    with tempfile.TemporaryDirectory(prefix="ai_sync_oc_imp_") as tmp:
        for sid in session_ids:
            meta = all_meta.get(sid, {"id": sid, "title": sid[:8]})
            title = str(meta.get("title") or sid[:8])
            if source_agent == "agy":
                turns = _extract_agy_turns(agy_dir or core.default_antigravity_dir(), sid, mode)
            elif source_agent == "t3":
                turns = _extract_t3_turns(t3_dir or core.default_t3_dir(), sid, mode)
            elif source_agent == "opencode":
                turns = _extract_opencode_turns(oc_data_dir or core.default_opencode_data_dir(), sid, mode)
            elif source_agent == "claude":
                turns = _extract_claude_turns(sid, mode)
            elif source_agent == "codex":
                turns = _extract_codex_turns(sid, mode)
            elif source_agent == "deepseek":
                turns = _extract_deepseek_turns(sid, mode)
            else:
                raise ValueError(f"不支持的源 Agent：{source_agent}")
            if not turns:
                errors.append(f"{title}: 未提取到有效对话内容")
                continue

            payload = build_opencode_import_payload(title=title, turns=turns, directory=target_dir)
            jf = Path(tmp) / f"{_safe_slug(title)}-{sid[:8]}.json"
            jf.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            cmd = [oc_bin, "session", "import", str(jf), "--directory", target_dir]
            res = subprocess.run(
                cmd,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if res.returncode == 0:
                imported_titles.append(title)
                if log:
                    log(f"[OpenCode 原生导入] 成功：{title}（{len(payload['messages'])} 条消息，{mode}）")
            else:
                err = (res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}")[:200]
                errors.append(f"{title}: {err}")
                if log:
                    log(f"[OpenCode 原生导入失败] {title}: {err}")

    return {
        "imported": len(imported_titles),
        "titles": imported_titles,
        "errors": errors,
        "directory": target_dir,
    }
