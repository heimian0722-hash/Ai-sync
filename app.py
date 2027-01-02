"""Ai Sync GUI: cross-platform Antigravity + T3 Code + OpenCode + AI environment sync."""

from __future__ import annotations

import ctypes
import os
import queue
import socket
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

import local_ops
import sync_core as core

if os.name == "nt":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def open_in_file_manager(path: Path | str) -> None:
    p = str(path)
    if os.name == "nt":
        os.startfile(p)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", p])
    else:
        subprocess.Popen(["xdg-open", p])


def _find_asset(name: str) -> Path | None:
    bases = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bases.append(Path(meipass) / "assets")
    bases.append(Path(__file__).resolve().parent / "assets")
    for base in bases:
        p = base / name
        if p.exists():
            return p
    return None


def _apply_window_icon(win: tk.Tk | tk.Toplevel) -> None:
    """Apply unified blue-cyan Ai Sync icon on Windows/Linux/macOS windows."""
    if os.name == "nt":
        ico = _find_asset("ai-sync.ico")
        if ico is not None:
            try:
                win.iconbitmap(default=str(ico))
            except Exception:
                try:
                    win.iconbitmap(str(ico))
                except Exception:
                    pass
    png = _find_asset("ai-sync.png")
    if png is not None:
        try:
            img = tk.PhotoImage(file=str(png))
            win.iconphoto(True, img)
            setattr(win, "_icon_img", img)
        except Exception:
            pass


SCOPE_LABELS: list[tuple[str, str]] = [
    ("core_agy", "Antigravity 会话"),
    ("t3", "T3 Code (.t3 含模型/Key/Codex)"),
    ("opencode", "OpenCode (含模型Key)"),
    ("rules", "全局规则"),
    ("mcp", "MCP 配置"),
    ("skills", "Skills (.gemini)"),
    ("agents_skills", "共用 Skills (.agents)"),
    ("plugins", "插件目录+清单"),
    ("env", "环境 (scripts/codex/git/hooks)"),
    ("ssh", "SSH 密钥"),
]


class AiSyncApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Ai Sync")
        self.root.geometry("940x810")
        self.root.minsize(860, 680)
        _apply_window_icon(self.root)

        self.cfg = core.load_config()
        self.log_queue: queue.Queue[str] = queue.Queue()
        self.server: core.SyncShareServer | None = None
        self._closing = False
        self._poll_after_id: str | None = None

        self.var_agy_dir = tk.StringVar()
        self.var_t3_dir = tk.StringVar()
        self.var_oc_dir = tk.StringVar()
        self.var_machine = tk.StringVar(value=self.cfg.get("machine") or core.default_machine_name())
        self.var_local_stats = tk.StringVar(value="正在检测本机 Antigravity / T3 Code / OpenCode 目录...")
        self.var_ip_hint = tk.StringVar(value="")
        self.var_scope_summary = tk.StringVar(value="")

        self.var_port = tk.StringVar(value=str(self.cfg.get("port") or core.DEFAULT_PORT))
        self.var_token = tk.StringVar(value=self.cfg.get("token") or "")
        self.var_peer_ip = tk.StringVar(value=self.cfg.get("peer_ip") or "")
        self.var_peer_summary = tk.StringVar(value="尚未连接对方设备")
        self.var_srv_status = tk.StringVar(value="共享服务：未启动")

        self.var_force = tk.BooleanVar(value=False)
        self.var_mirror = tk.BooleanVar(value=False)
        self.var_core_agy = tk.BooleanVar(value=bool(self.cfg.get("core_agy", True)))
        self.var_ext_t3 = tk.BooleanVar(value=bool(self.cfg.get("ext_t3", True)))
        self.var_ext_opencode = tk.BooleanVar(value=bool(self.cfg.get("ext_opencode", True)))
        self.var_ext_rules = tk.BooleanVar(value=bool(self.cfg.get("ext_rules", False)))
        self.var_ext_skills = tk.BooleanVar(value=bool(self.cfg.get("ext_skills", False)))
        self.var_ext_agents_skills = tk.BooleanVar(value=bool(self.cfg.get("ext_agents_skills", False)))
        self.var_ext_mcp = tk.BooleanVar(value=bool(self.cfg.get("ext_mcp", False)))
        self.var_ext_plugins = tk.BooleanVar(value=bool(self.cfg.get("ext_plugins", False)))
        self.var_ext_env = tk.BooleanVar(value=bool(self.cfg.get("ext_env", False)))
        self.var_ext_ssh = tk.BooleanVar(value=bool(self.cfg.get("ext_ssh", False)))
        self.var_orphan_summary = tk.StringVar(value="点击「扫描残留」检查已删除但未清理的记录与文件")

        self._scope_vars: dict[str, tk.BooleanVar] = {
            "core_agy": self.var_core_agy,
            "t3": self.var_ext_t3,
            "opencode": self.var_ext_opencode,
            "rules": self.var_ext_rules,
            "mcp": self.var_ext_mcp,
            "skills": self.var_ext_skills,
            "agents_skills": self.var_ext_agents_skills,
            "plugins": self.var_ext_plugins,
            "env": self.var_ext_env,
            "ssh": self.var_ext_ssh,
        }
        for v in self._scope_vars.values():
            v.trace_add("write", lambda *_a: self._update_scope_summary())

        self._build_ui()
        self._auto_detect_local()
        self._update_scope_summary()
        self._poll_logs()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 4}
        style = ttk.Style()
        try:
            style.theme_use("vista" if os.name == "nt" else "aqua" if sys.platform == "darwin" else "clam")
        except Exception:
            pass

        # --- Top-level 2-tab framework: 跨机同步 | 本机同步 ---
        self.main_nb = ttk.Notebook(self.root)
        self.main_nb.pack(fill="x", padx=10, pady=(8, 4))

        tab_cross = ttk.Frame(self.main_nb)
        tab_local = ttk.Frame(self.main_nb)
        self.main_nb.add(tab_cross, text="  跨机同步  ")
        self.main_nb.add(tab_local, text="  本机同步  ")

        # --- 1. Sync scope selection (shared across LAN & offline zip export/import) ---
        lf_scope = ttk.LabelFrame(
            tab_cross,
            text="1. 选择本次要同步的软件与环境（局域网直连拉取 / 离线导出 / 离线导入 均严格按此范围执行）",
            padding=9,
        )
        lf_scope.pack(fill="x", **pad)

        r_sw = ttk.Frame(lf_scope)
        r_sw.pack(fill="x")
        ttk.Label(r_sw, text="AI 软件：", width=9).pack(side="left")
        ttk.Checkbutton(r_sw, text="Antigravity 会话", variable=self.var_core_agy).pack(side="left", padx=(2, 10))
        ttk.Checkbutton(r_sw, text="T3 Code (.t3 含模型/Key/Codex)", variable=self.var_ext_t3).pack(side="left", padx=(2, 10))
        ttk.Checkbutton(r_sw, text="OpenCode (含模型Key)", variable=self.var_ext_opencode).pack(side="left", padx=(2, 10))

        ttk.Button(r_sw, text="清空", width=5, command=lambda: self._apply_preset([])).pack(side="right", padx=(2, 0))
        ttk.Button(r_sw, text="全选", width=5, command=self._toggle_all_extras).pack(side="right", padx=2)
        ttk.Button(
            r_sw,
            text="仅 OpenCode",
            command=lambda: self._apply_preset(["opencode", "agents_skills", "skills", "plugins"]),
        ).pack(side="right", padx=2)
        ttk.Button(
            r_sw,
            text="仅 T3",
            width=6,
            command=lambda: self._apply_preset(["t3", "agents_skills", "skills", "mcp", "rules"]),
        ).pack(side="right", padx=2)
        ttk.Button(
            r_sw,
            text="仅 AGY",
            width=7,
            command=lambda: self._apply_preset(["core_agy", "rules", "mcp", "skills", "agents_skills", "plugins"]),
        ).pack(side="right", padx=2)

        r_ext1 = ttk.Frame(lf_scope)
        r_ext1.pack(fill="x", pady=(5, 0))
        ttk.Label(r_ext1, text="配置部署：", width=9).pack(side="left")
        ttk.Checkbutton(r_ext1, text="全局规则 (GEMINI.md)", variable=self.var_ext_rules).pack(side="left", padx=(2, 8))
        ttk.Checkbutton(r_ext1, text="MCP 配置", variable=self.var_ext_mcp).pack(side="left", padx=(2, 8))
        ttk.Checkbutton(r_ext1, text="Skills (.gemini)", variable=self.var_ext_skills).pack(side="left", padx=(2, 8))
        ttk.Checkbutton(r_ext1, text="共用 Skills (.agents)", variable=self.var_ext_agents_skills).pack(side="left", padx=(2, 8))

        r_ext2 = ttk.Frame(lf_scope)
        r_ext2.pack(fill="x", pady=(3, 0))
        ttk.Label(r_ext2, text="", width=9).pack(side="left")
        ttk.Checkbutton(r_ext2, text="插件目录+清单", variable=self.var_ext_plugins).pack(side="left", padx=(2, 8))
        ttk.Checkbutton(r_ext2, text="环境 (scripts/codex/git/hooks)", variable=self.var_ext_env).pack(side="left", padx=(2, 8))
        ttk.Checkbutton(r_ext2, text="SSH 密钥 (~/.ssh)", variable=self.var_ext_ssh).pack(side="left", padx=(2, 8))

        ttk.Label(lf_scope, textvariable=self.var_scope_summary, foreground="#0b5394", wraplength=890, justify="left").pack(
            anchor="w", pady=(6, 0)
        )

        # --- 2. Local directories & cleanup ---
        lf_local = ttk.LabelFrame(tab_cross, text="2. 本机 AI 数据目录与清理", padding=9)
        lf_local.pack(fill="x", **pad)

        row1 = ttk.Frame(lf_local)
        row1.pack(fill="x")
        ttk.Label(row1, text="Antigravity：", width=11).pack(side="left")
        self.cb_dir = ttk.Combobox(row1, textvariable=self.var_agy_dir)
        self.cb_dir.pack(side="left", fill="x", expand=True, padx=6)
        self.cb_dir.bind("<<ComboboxSelected>>", lambda _e: self._refresh_local_stats())
        ttk.Button(row1, text="自动搜索", command=self._auto_detect_local).pack(side="left", padx=2)
        ttk.Button(row1, text="浏览...", command=self._browse_dir).pack(side="left", padx=2)
        ttk.Button(row1, text="打开目录", command=self._open_agy_dir).pack(side="left", padx=2)

        row_t3 = ttk.Frame(lf_local)
        row_t3.pack(fill="x", pady=(4, 0))
        ttk.Label(row_t3, text="T3 Code：", width=11).pack(side="left")
        self.cb_t3_dir = ttk.Combobox(row_t3, textvariable=self.var_t3_dir)
        self.cb_t3_dir.pack(side="left", fill="x", expand=True, padx=6)
        self.cb_t3_dir.bind("<<ComboboxSelected>>", lambda _e: self._refresh_local_stats())
        ttk.Button(row_t3, text="自动搜索", command=self._auto_detect_local).pack(side="left", padx=2)
        ttk.Button(row_t3, text="浏览...", command=self._browse_t3_dir).pack(side="left", padx=2)
        ttk.Button(row_t3, text="打开目录", command=self._open_t3_dir).pack(side="left", padx=2)

        row_oc = ttk.Frame(lf_local)
        row_oc.pack(fill="x", pady=(4, 0))
        ttk.Label(row_oc, text="OpenCode：", width=11).pack(side="left")
        self.cb_oc_dir = ttk.Combobox(row_oc, textvariable=self.var_oc_dir)
        self.cb_oc_dir.pack(side="left", fill="x", expand=True, padx=6)
        self.cb_oc_dir.bind("<<ComboboxSelected>>", lambda _e: self._refresh_local_stats())
        ttk.Button(row_oc, text="自动搜索", command=self._auto_detect_local).pack(side="left", padx=2)
        ttk.Button(row_oc, text="浏览...", command=self._browse_oc_dir).pack(side="left", padx=2)
        ttk.Button(row_oc, text="打开配置", command=self._open_oc_config_dir).pack(side="left", padx=2)

        row2 = ttk.Frame(lf_local)
        row2.pack(fill="x", pady=(5, 0))
        ttk.Label(row2, text="本机设备名：").pack(side="left")
        ttk.Entry(row2, textvariable=self.var_machine, width=18).pack(side="left", padx=(4, 12))
        ttk.Label(row2, textvariable=self.var_ip_hint, foreground="#0b5394").pack(side="left", fill="x", expand=True)
        ttk.Button(row2, text="复制 IP", command=self._copy_local_ip).pack(side="right", padx=(4, 0))
        ttk.Button(row2, text="备份目录", command=self._open_backups).pack(side="right")

        ttk.Label(lf_local, textvariable=self.var_local_stats, foreground="#333333").pack(anchor="w", pady=(5, 0))

        row3 = ttk.Frame(lf_local)
        row3.pack(fill="x", pady=(5, 0))
        ttk.Button(row3, text="扫描残留", command=self._scan_orphans).pack(side="left", padx=(0, 6))
        ttk.Button(row3, text="清理已删除会话", command=self._cleanup_local).pack(side="left", padx=(0, 6))
        self.btn_toggle_agy = ttk.Button(row3, text="停止 Antigravity", command=self._toggle_antigravity)
        self.btn_toggle_agy.pack(side="left", padx=(0, 10))
        ttk.Label(row3, textvariable=self.var_orphan_summary, foreground="#555555").pack(side="left", fill="x", expand=True)

        # --- 3. Transfer (LAN / Tailscale + Offline bundle) ---
        f_tx = ttk.LabelFrame(tab_cross, text="3. 开始传输或导入导出（仅操作第 1 步已勾选的软件）", padding=9)
        f_tx.pack(fill="x", **pad)

        r_s1 = ttk.Frame(f_tx)
        r_s1.pack(fill="x", pady=(0, 6))
        ttk.Label(r_s1, text="发送端 端口：").pack(side="left")
        ttk.Entry(r_s1, textvariable=self.var_port, width=8).pack(side="left", padx=(2, 10))
        ttk.Label(r_s1, text="口令(可选)：").pack(side="left")
        ttk.Entry(r_s1, textvariable=self.var_token, width=16, show="*").pack(side="left", padx=(2, 12))
        self.btn_srv = ttk.Button(r_s1, text="启动本机共享服务", command=self._toggle_server)
        self.btn_srv.pack(side="left")
        ttk.Label(r_s1, textvariable=self.var_srv_status, foreground="#274e13").pack(side="right")

        r_c1 = ttk.Frame(f_tx)
        r_c1.pack(fill="x")
        ttk.Label(r_c1, text="接收端 对方IP：").pack(side="left")
        ttk.Entry(r_c1, textvariable=self.var_peer_ip, width=26).pack(side="left", padx=(4, 8))
        ttk.Button(r_c1, text="连接并预览", command=self._preview_peer).pack(side="left", padx=2)
        ttk.Button(r_c1, text="下载并同步选中项到本机", command=self._pull_peer).pack(side="left", padx=6)
        ttk.Label(f_tx, textvariable=self.var_peer_summary, foreground="#444444", wraplength=880, justify="left").pack(
            anchor="w", pady=(5, 0)
        )

        ttk.Separator(f_tx, orient="horizontal").pack(fill="x", pady=(6, 6))

        r_p = ttk.Frame(f_tx)
        r_p.pack(fill="x")
        ttk.Button(r_p, text="导出选中项数据包 (.zip)", command=self._export_zip_bundle).pack(side="left", padx=(0, 8))
        ttk.Button(r_p, text="导入并恢复选中项 (.zip)", command=self._import_zip_bundle).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(
            r_p,
            text="完全镜像覆盖本地（先自动备份，仅覆盖已勾选软件）",
            variable=self.var_mirror,
        ).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(
            r_p,
            text="忽略运行中检查",
            variable=self.var_force,
        ).pack(side="left")

        # --- Tab 2: 本机同步 (Skill 同步 / 全 Agent 残留清理 / 会话跨 Agent 导出/导入) ---
        self._build_local_ops_tab(tab_local)

        # --- 4. Log (shared across both tabs) ---
        lf_log = ttk.LabelFrame(self.root, text="运行日志（传输前确认范围；导入后如需手动命令将在此及弹窗中提供复制）", padding=6)
        lf_log.pack(fill="both", expand=True, padx=10, pady=(2, 10))
        self.txt_log = scrolledtext.ScrolledText(lf_log, height=10, font=("Consolas", 9), state="disabled")
        self.txt_log.pack(fill="both", expand=True)

    # --- Helpers ---
    def log(self, msg: str) -> None:
        self.log_queue.put(msg)

    def _poll_logs(self) -> None:
        if self._closing:
            return
        try:
            while True:
                line = self.log_queue.get_nowait()
                self.txt_log.configure(state="normal")
                self.txt_log.insert("end", line + "\n")
                self.txt_log.see("end")
                self.txt_log.configure(state="disabled")
        except queue.Empty:
            pass
        if not self._closing:
            self._poll_after_id = self.root.after(120, self._poll_logs)

    def _get_extras(self) -> dict[str, bool]:
        return {k: v.get() for k, v in self._scope_vars.items()}

    def _apply_preset(self, keys: list[str]) -> None:
        want = set(keys)
        for k, var in self._scope_vars.items():
            var.set(k in want)

    def _toggle_all_extras(self) -> None:
        all_on = all(v.get() for v in self._scope_vars.values())
        val = not all_on
        for var in self._scope_vars.values():
            var.set(val)

    def _update_scope_summary(self) -> None:
        extras = self._get_extras()
        chosen = [label for key, label in SCOPE_LABELS if extras.get(key)]
        skipped_sw = [label for key, label in SCOPE_LABELS[:3] if not extras.get(key)]
        if not chosen:
            self.var_scope_summary.set("当前同步范围：未选择任何同步项（请先勾选至少 1 个软件或配置项）")
            return
        msg = f"当前生效范围：{' + '.join(chosen)}"
        if skipped_sw:
            msg += f"  |  本次不触碰：{'、'.join(skipped_sw)}"
        else:
            msg += "  |  3 款 AI 软件已全部选中"
        self.var_scope_summary.set(msg)

    def _persist_cfg(self) -> None:
        core.save_config(
            {
                "machine": self.var_machine.get().strip(),
                "port": self._get_port(),
                "token": self.var_token.get(),
                "peer_ip": self.var_peer_ip.get().strip(),
                "agy_dir": self.var_agy_dir.get().strip(),
                "t3_dir": self.var_t3_dir.get().strip(),
                "oc_dir": self.var_oc_dir.get().strip(),
                "core_agy": self.var_core_agy.get(),
                "ext_t3": self.var_ext_t3.get(),
                "ext_opencode": self.var_ext_opencode.get(),
                "ext_rules": self.var_ext_rules.get(),
                "ext_skills": self.var_ext_skills.get(),
                "ext_agents_skills": self.var_ext_agents_skills.get(),
                "ext_mcp": self.var_ext_mcp.get(),
                "ext_plugins": self.var_ext_plugins.get(),
                "ext_env": self.var_ext_env.get(),
                "ext_ssh": self.var_ext_ssh.get(),
            }
        )

    def _get_port(self) -> int:
        try:
            p = int(self.var_port.get().strip())
            if 1 <= p <= 65535:
                return p
        except ValueError:
            pass
        return core.DEFAULT_PORT

    def _get_agy_dir(self, allow_missing: bool = False) -> Path:
        raw = self.var_agy_dir.get().strip()
        p = Path(raw).expanduser() if raw else core.default_antigravity_dir()
        if not allow_missing and not p.exists():
            raise ValueError(f"目录不存在：{p}")
        return p

    def _get_t3_dir(self) -> Path:
        raw = self.var_t3_dir.get().strip()
        return Path(raw).expanduser() if raw else core.default_t3_dir()

    def _get_oc_data_dir(self) -> Path:
        raw = self.var_oc_dir.get().strip()
        return Path(raw).expanduser() if raw else core.default_opencode_data_dir()

    def _auto_detect_local(self) -> None:
        dirs = core.detect_antigravity_dirs()
        str_dirs = [str(d) for d in dirs] or [str(core.default_antigravity_dir())]
        self.cb_dir["values"] = str_dirs
        saved = self.cfg.get("agy_dir")
        if saved and saved in str_dirs:
            saved_has_db = (Path(saved) / core.SUMMARIES_DB).exists()
            first_has_db = (Path(str_dirs[0]) / core.SUMMARIES_DB).exists()
            if not saved_has_db and first_has_db:
                self.var_agy_dir.set(str_dirs[0])
            else:
                self.var_agy_dir.set(saved)
        else:
            self.var_agy_dir.set(str_dirs[0])

        t3_dirs = core.detect_t3_dirs()
        str_t3_dirs = [str(d) for d in t3_dirs] or [str(core.default_t3_dir())]
        self.cb_t3_dir["values"] = str_t3_dirs
        saved_t3 = self.cfg.get("t3_dir")
        if saved_t3 and saved_t3 in str_t3_dirs:
            self.var_t3_dir.set(saved_t3)
        else:
            self.var_t3_dir.set(str_t3_dirs[0])

        oc_dirs = core.detect_opencode_data_dirs()
        str_oc_dirs = [str(d) for d in oc_dirs] or [str(core.default_opencode_data_dir())]
        self.cb_oc_dir["values"] = str_oc_dirs
        saved_oc = self.cfg.get("oc_dir")
        if saved_oc and saved_oc in str_oc_dirs:
            self.var_oc_dir.set(saved_oc)
        else:
            self.var_oc_dir.set(str_oc_dirs[0])

        self._refresh_local_stats()
        self._refresh_agy_status()

        ips = core.get_local_ips()
        parts = []
        if ips["tailscale"]:
            parts.append("Tailscale: " + ", ".join(ips["tailscale"]))
        if ips["lan"]:
            parts.append("LAN: " + ", ".join(ips["lan"][:2]))
        self.var_ip_hint.set(" | ".join(parts) if parts else "未检测到 Tailscale/LAN IP")
        self.log(
            f"自动探测：{len(dirs)} 个 Antigravity 目录，{len(t3_dirs)} 个 T3 目录，{len(oc_dirs)} 个 OpenCode 目录；"
            f"{self.var_ip_hint.get()}"
        )

    def _browse_dir(self) -> None:
        chosen = filedialog.askdirectory(title="选择 Antigravity 数据目录")
        if chosen:
            self.var_agy_dir.set(chosen)
            self._refresh_local_stats()
        self._refresh_agy_status()

    def _browse_t3_dir(self) -> None:
        chosen = filedialog.askdirectory(title="选择 T3 Code 数据目录（如 ~/.t3）")
        if chosen:
            self.var_t3_dir.set(chosen)
            self._refresh_local_stats()
        self._refresh_agy_status()

    def _browse_oc_dir(self) -> None:
        chosen = filedialog.askdirectory(title="选择 OpenCode 数据目录（如 ~/.local/share/opencode）")
        if chosen:
            self.var_oc_dir.set(chosen)
            self._refresh_local_stats()

    def _refresh_local_stats(self) -> None:
        parts = []
        p = self.var_agy_dir.get().strip()
        if p:
            info = core.inspect_agy_dir(Path(p).expanduser())
            if info["exists"]:
                parts.append(f"AGY: {info['conversations']} 会话 / {info['annotations']} 注解 / {info['size_mb']} MB")
            else:
                parts.append("AGY: 未初始化")
        t3p = self.var_t3_dir.get().strip()
        if t3p:
            t3_info = core.inspect_t3_dir(Path(t3p).expanduser())
            if t3_info["exists"]:
                parts.append(
                    f"T3: {t3_info['projects']} 项目 / {t3_info['threads']} 线程 / {t3_info['messages']} 消息 / {t3_info['size_mb']} MB"
                )
            else:
                parts.append("T3: 未初始化")
        ocp = self.var_oc_dir.get().strip()
        if ocp:
            oc_info = core.inspect_opencode_dir(Path(ocp).expanduser(), core.default_opencode_config_dir())
            if oc_info["exists"]:
                parts.append(
                    f"OpenCode: {oc_info['sessions']} 会话 / {oc_info['keys']} 密钥 / {oc_info['size_mb']} MB"
                )
            else:
                parts.append("OpenCode: 未初始化")
        self.var_local_stats.set("  |  ".join(parts) if parts else "未找到数据目录")

    def _copy_local_ip(self) -> None:
        ips = core.get_local_ips()
        val = (ips["tailscale"] or ips["lan"] or [""])[0]
        if not val:
            messagebox.showinfo("提示", "未检测到可用的 Tailscale 或局域网 IP。")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(val)
        self.log(f"已复制本机 IP：{val}")

    def _open_agy_dir(self) -> None:
        p = self.var_agy_dir.get().strip()
        if p and Path(p).expanduser().exists():
            open_in_file_manager(Path(p).expanduser())

    def _open_t3_dir(self) -> None:
        p = self.var_t3_dir.get().strip()
        if p and Path(p).expanduser().exists():
            open_in_file_manager(Path(p).expanduser())

    def _open_oc_config_dir(self) -> None:
        cfg_d = core.default_opencode_config_dir()
        if cfg_d.exists():
            open_in_file_manager(cfg_d)
        else:
            p = self._get_oc_data_dir()
            if p.exists():
                open_in_file_manager(p)

    def _open_backups(self) -> None:
        core.BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
        open_in_file_manager(core.BACKUP_ROOT)

    def _build_local_ops_tab(self, parent: ttk.Frame) -> None:
        nb = ttk.Notebook(parent)
        nb.pack(fill="both", expand=True, padx=8, pady=8)

        # --- Tab 1: Skill 全 Agent 统一同步 ---
        t_skill = ttk.Frame(nb, padding=10)
        nb.add(t_skill, text="Skill 全 Agent 同步")

        var_skill_status = tk.StringVar(value="点击刷新查看各 Agent Skill 数量")
        ttk.Label(t_skill, textvariable=var_skill_status, foreground="#0b5394", justify="left").pack(anchor="w", pady=(0, 8))

        r_src = ttk.Frame(t_skill)
        r_src.pack(fill="x", pady=4)
        ttk.Label(r_src, text="权威源目录：", width=14).pack(side="left")
        var_src_key = tk.StringVar(value="agents")
        ttk.Combobox(
            r_src,
            textvariable=var_src_key,
            values=[k for k, _ in local_ops.SKILL_AGENT_ORDER],
            state="readonly",
            width=14,
        ).pack(side="left", padx=(0, 10))
        ttk.Label(r_src, text="同步方式：").pack(side="left")
        var_skill_mode = tk.StringVar(value="link")
        ttk.Radiobutton(r_src, text="符号链接/Junction（推荐）", variable=var_skill_mode, value="link").pack(side="left", padx=6)
        ttk.Radiobutton(r_src, text="覆盖复制（先备份）", variable=var_skill_mode, value="copy").pack(side="left", padx=6)

        lf_tgt = ttk.LabelFrame(t_skill, text="同步目标 Agent（默认取消 Antigravity 防与 ~/.agents/skills 重复）", padding=10)
        lf_tgt.pack(fill="x", pady=8)
        tgt_vars: dict[str, tk.BooleanVar] = {}
        for k, lbl in local_ops.SKILL_AGENT_ORDER:
            v = tk.BooleanVar(value=(k not in ("agents", "gemini")))
            tgt_vars[k] = v
            ttk.Checkbutton(lf_tgt, text=lbl, variable=v).pack(anchor="w", pady=2)

        def _refresh_skills() -> None:
            info = local_ops.inspect_skill_dirs()
            lines = [f"{d['label']}: {d['count']} 个" + (f"（链接 {d['links']} 个）" if d["links"] else "") for d in info.values()]
            var_skill_status.set("  |  ".join(lines[:2]) + "\n" + "  |  ".join(lines[2:]))

        def _do_skill_sync() -> None:
            src_k = var_src_key.get()
            targets = [k for k, v in tgt_vars.items() if v.get() and k != src_k]
            if not targets:
                messagebox.showinfo("提示", "请勾选至少 1 个与源不同的目标 Agent。")
                return
            mode = var_skill_mode.get()
            ok = messagebox.askyesno(
                "确认 Skill 同步",
                f"将从 [{src_k}] 同步到 [{', '.join(targets)}]\n方式：{'符号链接/Junction' if mode == 'link' else '覆盖复制'}\n\n"
                "若目标存在同名真实目录，会先自动备份到 ~/.ai-sync-backups/。",
            )
            if not ok:
                return

            def task() -> None:
                st = local_ops.sync_skills_across_agents(src_k, targets, mode=mode, log=self.log)
                self.root.after(0, _refresh_skills)
                self.root.after(
                    0,
                    lambda: messagebox.showinfo(
                        "Skill 同步完成",
                        f"源技能数：{st['source_count']}\n链接：{st['linked']}  |  复制：{st['copied']}  |  "
                        f"跳过已一致：{st['skipped_same']}  |  已备份旧目录：{st['backed_up']}"
                        + (f"\n错误：{len(st['errors'])} 项（详见运行日志）" if st["errors"] else ""),
                    ),
                )

            self._run_bg(task)

        def _preview_skill_diff() -> None:
            src_k = var_src_key.get()
            targets = [k for k, v in tgt_vars.items() if v.get() and k != src_k]
            if not targets:
                messagebox.showinfo("提示", "请勾选至少 1 个与源不同的目标 Agent。")
                return
            diff = local_ops.preview_skill_diff(src_k, targets)
            lines = []
            for tk, info in diff.items():
                lines.append(
                    f"[{tk}] 缺失 {len(info['missing'])} 个 | 已链接 {len(info['already_linked'])} 个 | "
                    f"需覆盖/备份 {len(info['conflict_real'])} 个"
                )
                if info["missing"]:
                    sample = ", ".join(info["missing"][:8])
                    more = f" 等 {len(info['missing'])} 个" if len(info["missing"]) > 8 else ""
                    lines.append(f"  + 缺失：{sample}{more}")
                if info["conflict_real"]:
                    sample = ", ".join(info["conflict_real"][:8])
                    lines.append(f"  ! 同名冲突：{sample}")
            messagebox.showinfo("Skill 差异预览（只读）", "\n".join(lines) or "无差异")

        r_sb = ttk.Frame(t_skill)
        r_sb.pack(fill="x", pady=(6, 0))
        ttk.Button(r_sb, text="刷新状态", command=_refresh_skills).pack(side="left", padx=(0, 8))
        ttk.Button(r_sb, text="预览差异", command=_preview_skill_diff).pack(side="left", padx=(0, 8))
        ttk.Button(r_sb, text="一键同步选中 Agent", command=_do_skill_sync).pack(side="left")

        # --- Tab 2: 全 Agent 残留清理 ---
        t_clean = ttk.Frame(nb, padding=10)
        nb.add(t_clean, text="全 Agent 残留清理")

        var_clean_agy = tk.StringVar(value="Antigravity：未扫描")
        var_clean_t3 = tk.StringVar(value="T3 Code：未扫描")
        var_clean_oc = tk.StringVar(value="OpenCode：未扫描")
        var_clean_claude = tk.StringVar(value="Claude：未扫描")
        var_clean_codex = tk.StringVar(value="Codex：未扫描")
        var_clean_ds = tk.StringVar(value="DeepSeek：未扫描")

        def _scan_all() -> None:
            agy_d = self._get_agy_dir(allow_missing=True)
            if agy_d.exists():
                ai = core.find_orphans(agy_d)
                var_clean_agy.set(
                    f"Antigravity：残留索引 {len(ai['orphan_summaries'])} / 孤儿子代理 {len(ai['orphan_subagents'])} / "
                    f"孤儿注解 {len(ai['orphan_anns'])} / 孤儿 brain {len(ai['orphan_brains'])}"
                )
            else:
                var_clean_agy.set("Antigravity：目录不存在")

            ti = local_ops.find_t3_orphans(self._get_t3_dir())
            if ti.get("exists"):
                var_clean_t3.set(
                    f"T3 Code：已删线程(v2) {ti['deleted_threads']} / 已删线程(v1) {ti['legacy_deleted_threads']} / "
                    f"已删项目 {ti['deleted_projects']}"
                )
            else:
                var_clean_t3.set("T3 Code：未初始化")

            oi = local_ops.find_opencode_orphans(self._get_oc_data_dir())
            if oi.get("exists"):
                var_clean_oc.set(
                    f"OpenCode：孤儿消息 {oi['orphan_messages']} / 分片 {oi['orphan_parts']} / "
                    f"无引用 blob {oi['orphan_blobs'] + oi['orphan_blobs_v2']} / 日志 {oi['log_files']} 个 ({oi['log_mb']} MB)"
                )
            else:
                var_clean_oc.set("OpenCode：未初始化")

            for ag_key, ag_lbl, ag_var in (
                ("claude", "Claude", var_clean_claude),
                ("codex", "Codex", var_clean_codex),
                ("deepseek", "DeepSeek", var_clean_ds),
            ):
                ei = local_ops.find_extra_agent_orphans(ag_key)
                if ei.get("exists"):
                    ag_var.set(
                        f"{ag_lbl}（{len(ei['dirs'])} 个目录）：空会话 {ei['empty_sessions']} 个 / "
                        f"日志 {ei['log_files']} 个 ({ei['log_mb']} MB)"
                    )
                else:
                    ag_var.set(f"{ag_lbl}：未检测到 CLI/桌面目录")

        def _clean_t3() -> None:
            t3_d = self._get_t3_dir()
            info = local_ops.find_t3_orphans(t3_d)
            if not info.get("exists"):
                return
            if info["deleted_threads"] + info["legacy_deleted_threads"] + info["deleted_projects"] == 0:
                messagebox.showinfo("无需清理", "T3 Code 没有发现已删除残留记录。")
                return
            running = core.is_t3_running()
            auto_restart = False
            force = self.var_force.get()
            if running and not force:
                ans = messagebox.askyesno(
                    "T3 Code 正在运行",
                    f"检测到 T3 Code 正在运行（{', '.join(running)}）。\n\n"
                    "是否自动执行：先关闭 T3 Code → 备份并清理残留 → 再自动重新拉起？",
                )
                if not ans:
                    return
                auto_restart = True
            elif not messagebox.askyesno(
                "确认清理 T3 Code",
                f"将清理已删除线程 {info['deleted_threads']} 个及关联记录、已删除项目 {info['deleted_projects']} 个并执行 VACUUM（先自动备份）。\n确定继续吗？",
            ):
                return

            def task() -> None:
                res = local_ops.cleanup_t3_orphans(t3_d, force=force, auto_restart=auto_restart, log=self.log)
                self.root.after(0, _scan_all)
                restart_note = "\n已尝试自动重新拉起 T3 Code。" if (auto_restart and running) else ""
                self.root.after(
                    0,
                    lambda: messagebox.showinfo(
                        "T3 清理完成",
                        f"已移除线程 {res['removed_threads']} 个（关联行 {res['removed_rows']} 条）、项目 {res['removed_projects']} 个。{restart_note}",
                    ),
                )

            self._run_bg(task)

        def _clean_oc() -> None:
            oc_d = self._get_oc_data_dir()
            info = local_ops.find_opencode_orphans(oc_d)
            total = info["orphan_messages"] + info["orphan_parts"] + info["orphan_blobs"] + info["orphan_blobs_v2"] + info["log_files"]
            if total == 0:
                messagebox.showinfo("无需清理", "OpenCode 没有发现孤儿数据或日志膨胀。")
                return
            running = core.is_opencode_running()
            auto_restart = False
            force = self.var_force.get()
            if running and not force:
                ans = messagebox.askyesno(
                    "OpenCode 正在运行",
                    f"检测到 OpenCode 正在运行（{', '.join(running)}）。\n\n"
                    "是否自动执行：先关闭 OpenCode → 备份并清理残留 → 再自动重新拉起？",
                )
                if not ans:
                    return
                auto_restart = True
            elif not messagebox.askyesno(
                "确认清理 OpenCode",
                f"将清理孤儿消息 {info['orphan_messages']} / 分片 {info['orphan_parts']} / "
                f"无引用 blob {info['orphan_blobs'] + info['orphan_blobs_v2']} / 日志 {info['log_files']} 个（先备份数据库）。\n确定继续吗？",
            ):
                return

            def task() -> None:
                res = local_ops.cleanup_opencode_orphans(oc_d, force=force, auto_restart=auto_restart, log=self.log)
                self.root.after(0, _scan_all)
                restart_note = "\n已尝试自动重新拉起 OpenCode。" if (auto_restart and running) else ""
                self.root.after(
                    0,
                    lambda: messagebox.showinfo(
                        "OpenCode 清理完成",
                        f"已清理消息 {res['removed_messages']} / 分片 {res['removed_parts']} / "
                        f"blob {res['removed_blobs']} / 日志 {res['removed_logs']} 个。{restart_note}",
                    ),
                )

            self._run_bg(task)

        def _make_extra_cleaner(ag_key: str, ag_lbl: str):
            def _clean_extra() -> None:
                info = local_ops.find_extra_agent_orphans(ag_key)
                if not info.get("exists") or (info["empty_sessions"] + info["log_files"]) == 0:
                    messagebox.showinfo("无需清理", f"{ag_lbl} 没有发现空会话文件或日志残留。")
                    return
                if not messagebox.askyesno(
                    f"确认清理 {ag_lbl}",
                    f"将清理空会话文件 {info['empty_sessions']} 个、日志 {info['log_files']} 个 ({info['log_mb']} MB)。\n确定继续吗？",
                ):
                    return

                def task() -> None:
                    res = local_ops.cleanup_extra_agent_orphans(ag_key, log=self.log)
                    self.root.after(0, _scan_all)
                    self.root.after(
                        0,
                        lambda: messagebox.showinfo(
                            f"{ag_lbl} 清理完成",
                            f"已清理空会话 {res['removed_empty']} 个 / 日志 {res['removed_logs']} 个。",
                        ),
                    )

                self._run_bg(task)

            return _clean_extra

        for lbl_var, clean_fn in (
            (var_clean_agy, lambda: self._cleanup_local(on_done=_scan_all)),
            (var_clean_t3, _clean_t3),
            (var_clean_oc, _clean_oc),
            (var_clean_claude, _make_extra_cleaner("claude", "Claude")),
            (var_clean_codex, _make_extra_cleaner("codex", "Codex")),
            (var_clean_ds, _make_extra_cleaner("deepseek", "DeepSeek")),
        ):
            row = ttk.Frame(t_clean)
            row.pack(fill="x", pady=4)
            ttk.Label(row, textvariable=lbl_var, justify="left").pack(side="left", fill="x", expand=True)
            ttk.Button(row, text="清理", width=8, command=clean_fn).pack(side="right")

        ttk.Button(t_clean, text="一键扫描全部 Agent", command=_scan_all).pack(anchor="w", pady=(10, 0))

        # --- Tab 3: 会话跨Agent同步 ---
        t_exp = ttk.Frame(nb, padding=10)
        nb.add(t_exp, text="会话跨Agent同步")

        r_e1 = ttk.Frame(t_exp)
        r_e1.pack(fill="x", pady=(0, 4))
        ttk.Label(r_e1, text="来源：").pack(side="left")
        var_exp_agent = tk.StringVar(value="agy")
        cb_exp = ttk.Combobox(
            r_e1,
            textvariable=var_exp_agent,
            values=["agy", "t3", "opencode", "claude", "codex", "deepseek"],
            state="readonly",
            width=10,
        )
        cb_exp.pack(side="left", padx=(2, 8))
        ttk.Label(r_e1, text="→ 目标：").pack(side="left")
        var_target_agent = tk.StringVar(value="opencode")
        ttk.Combobox(
            r_e1,
            textvariable=var_target_agent,
            values=["opencode", "t3", "claude", "codex", "deepseek", "agy"],
            state="readonly",
            width=10,
        ).pack(side="left", padx=(2, 10))
        var_exp_mode = tk.StringVar(value="compact")
        ttk.Radiobutton(r_e1, text="精简（省 token）", variable=var_exp_mode, value="compact").pack(side="left", padx=3)
        ttk.Radiobutton(r_e1, text="完整", variable=var_exp_mode, value="full").pack(side="left", padx=3)
        var_exp_fmt = tk.StringVar(value="md")
        ttk.Radiobutton(r_e1, text="MD", variable=var_exp_fmt, value="md").pack(side="left", padx=(8, 2))
        ttk.Radiobutton(r_e1, text="JSON", variable=var_exp_fmt, value="json").pack(side="left", padx=2)

        r_pol = ttk.Frame(t_exp)
        r_pol.pack(fill="x", pady=(0, 4))
        ttk.Label(r_pol, text="同步方式：").pack(side="left")
        var_sync_policy = tk.StringVar(value="newer")
        ttk.Radiobutton(r_pol, text="去重同步（同名留最新）", variable=var_sync_policy, value="newer").pack(side="left", padx=(2, 10))
        ttk.Radiobutton(r_pol, text="覆盖同步（强制覆盖同名）", variable=var_sync_policy, value="overwrite").pack(side="left", padx=(0, 10))
        ttk.Radiobutton(r_pol, text="仅补缺（跳过已有同名）", variable=var_sync_policy, value="skip").pack(side="left")

        r_e2 = ttk.Frame(t_exp)
        r_e2.pack(fill="x", pady=(0, 4))
        ttk.Label(r_e2, text="搜索标题：").pack(side="left")
        var_exp_filter = tk.StringVar()
        ent_filter = ttk.Entry(r_e2, textvariable=var_exp_filter, width=20)
        ent_filter.pack(side="left", padx=(2, 12))
        ttk.Label(r_e2, text="目标项目目录：").pack(side="left")
        var_oc_target_dir = tk.StringVar(value=local_ops.detect_default_opencode_project_dir())
        ttk.Entry(r_e2, textvariable=var_oc_target_dir).pack(side="left", fill="x", expand=True, padx=(2, 4))

        def _pick_oc_target() -> None:
            chosen = filedialog.askdirectory(title="选择 OpenCode 会话归属的项目目录")
            if chosen:
                var_oc_target_dir.set(chosen)

        ttk.Button(r_e2, text="浏览...", width=6, command=_pick_oc_target).pack(side="left")

        lb = tk.Listbox(t_exp, selectmode="extended", height=10)
        lb.pack(fill="both", expand=True, pady=4)
        raw_sessions: list[dict[str, object]] = []
        session_cache: list[dict[str, object]] = []

        def _render_sessions() -> None:
            kw = var_exp_filter.get().strip().lower()
            lb.delete(0, "end")
            session_cache.clear()
            for s in raw_sessions:
                title = str(s["title"])
                sid = str(s["id"])
                if kw and kw not in title.lower() and kw not in sid.lower():
                    continue
                session_cache.append(s)
                upd = str(s.get("updated_at") or "")[:19].replace("T", " ")
                lb.insert("end", f"{title}  [{sid[:8]}]  {upd}")

        def _load_sessions(_e=None) -> None:
            raw_sessions.clear()
            ag = var_exp_agent.get()
            rows = local_ops.list_agent_sessions(
                ag,
                agy_dir=self._get_agy_dir(allow_missing=True),
                t3_dir=self._get_t3_dir(),
                oc_data_dir=self._get_oc_data_dir(),
            )
            raw_sessions.extend(rows)
            _render_sessions()

        var_exp_filter.trace_add("write", lambda *_a: _render_sessions())
        cb_exp.bind("<<ComboboxSelected>>", _load_sessions)

        def _do_export(export_all: bool = False) -> None:
            ids = [str(s["id"]) for s in session_cache] if export_all else [str(session_cache[i]["id"]) for i in lb.curselection()]
            if not ids:
                messagebox.showinfo("提示", "请先在列表中选择至少 1 条会话，或点击「导出全部」。")
                return
            ag = var_exp_agent.get()
            mode = var_exp_mode.get()
            fmt = var_exp_fmt.get()
            agy_d = self._get_agy_dir(allow_missing=True)
            t3_d = self._get_t3_dir()
            oc_d = self._get_oc_data_dir()

            def task() -> None:
                res = local_ops.export_sessions_handoff(
                    ag, ids, agy_dir=agy_d, t3_dir=t3_d, oc_data_dir=oc_d, mode=mode, fmt=fmt, log=self.log
                )

                def _done() -> None:
                    self.root.clipboard_clear()
                    self.root.clipboard_append(str(res["resume_prompt"]))
                    messagebox.showinfo(
                        "导出完成（已复制交接 Prompt）",
                        f"已导出 {len(res['files'])} 个文件到：\n{res['out_dir']}\n\n"
                        f"预估总大小：约 {res['approx_tokens']} tokens\n"
                        "交接 Prompt 已自动复制到剪贴板，直接粘贴到目标 Agent 即可续聊。",
                    )

                self.root.after(0, _done)

            self._run_bg(task)

        def _do_import_target() -> None:
            ids = [str(session_cache[i]["id"]) for i in lb.curselection()]
            if not ids:
                messagebox.showinfo("提示", "请先在列表中选择至少 1 条会话。")
                return
            ag = var_exp_agent.get()
            tgt = var_target_agent.get()
            mode = var_exp_mode.get()
            policy = var_sync_policy.get()
            agy_d = self._get_agy_dir(allow_missing=True)
            t3_d = self._get_t3_dir()
            oc_d = self._get_oc_data_dir()
            tdir = var_oc_target_dir.get().strip()

            def task() -> None:
                res = local_ops.import_sessions_to_target(
                    ag,
                    tgt,
                    ids,
                    agy_dir=agy_d,
                    t3_dir=t3_d,
                    oc_data_dir=oc_d,
                    mode=mode,
                    directory=tdir,
                    sync_policy=policy,
                    log=self.log,
                )

                def _show_done() -> None:
                    if res.get("mode") == "handoff":
                        self.root.clipboard_clear()
                        self.root.clipboard_append(str(res.get("resume_prompt") or ""))
                        messagebox.showinfo(
                            f"已生成 {tgt} 交接包（已复制 Prompt）",
                            f"{tgt} 暂不支持安全的原生库直写，已生成 {res['imported']} 份精简交接包到：\n{res['directory']}\n\n"
                            f"预估约 {res.get('approx_tokens', 0)} tokens，交接 Prompt 已复制到剪贴板。",
                        )
                    else:
                        skipped = res.get("skipped") or []
                        replaced = int(res.get("replaced") or 0)
                        extra = ""
                        if replaced:
                            extra += f"\n覆盖同名旧会话：{replaced} 条"
                        if skipped:
                            extra += f"\n跳过（目标已是最新）：{len(skipped)} 条"
                        if res["errors"]:
                            extra += f"\n失败：{len(res['errors'])} 条（详见运行日志）"
                        messagebox.showinfo(
                            f"已导入到 {tgt}",
                            f"成功导入：{res['imported']} 条（保留原会话标题）\n目标目录：{res['directory']}{extra}",
                        )

                self.root.after(0, _show_done)

            self._run_bg(task)

        def _do_aggregate_sync_all() -> None:
            policy = var_sync_policy.get()
            pol_lbl = {
                "newer": "去重同步（同名留最新）",
                "overwrite": "覆盖同步（强制覆盖同名）",
                "skip": "仅补缺（跳过已有同名）",
            }.get(policy, policy)
            mode = var_exp_mode.get()
            agy_d = self._get_agy_dir(allow_missing=True)
            t3_d = self._get_t3_dir()
            oc_d = self._get_oc_data_dir()
            tdir = var_oc_target_dir.get().strip() or local_ops.detect_default_opencode_project_dir(oc_d)
            present = local_ops.detect_installed_session_targets(agy_dir=agy_d, t3_dir=t3_d, oc_data_dir=oc_d)

            dlg = tk.Toplevel(self.root)
            dlg.title("全端汇总整理并同步 — 选择来源与目标")
            dlg.geometry("640x360")
            dlg.resizable(False, False)
            _apply_window_icon(dlg)
            dlg.transient(self.root)
            dlg.grab_set()

            body = ttk.Frame(dlg, padding=14)
            body.pack(fill="both", expand=True)
            ttk.Label(
                body,
                text=f"同步方式：{pol_lbl}   |   目标项目目录：{tdir}",
                justify="left",
                wraplength=600,
                foreground="#0b5394",
            ).pack(anchor="w", pady=(0, 8))

            cols = ttk.Frame(body)
            cols.pack(fill="both", expand=True)
            lf_src = ttk.LabelFrame(cols, text="1. 汇总来源（从哪些端收集）", padding=8)
            lf_src.pack(side="left", fill="both", expand=True, padx=(0, 6))
            lf_dst = ttk.LabelFrame(cols, text="2. 同步写入目标", padding=8)
            lf_dst.pack(side="left", fill="both", expand=True, padx=(6, 0))

            src_meta = [
                ("agy", "Antigravity 主会话", True),
                ("opencode", "OpenCode", True),
                ("t3", "T3 Code", True),
                ("claude", "Claude Code", False),
                ("codex", "Codex（已过滤 T3 底层碎片）", False),
                ("deepseek", "DeepSeek", False),
            ]
            src_vars: dict[str, tk.BooleanVar] = {}
            for k, lbl, def_on in src_meta:
                is_here = True if k == "agy" else bool(present.get(k))
                suffix = "" if is_here else " [未检测到]"
                v = tk.BooleanVar(value=(def_on and is_here))
                src_vars[k] = v
                ttk.Checkbutton(lf_src, text=f"{lbl}{suffix}", variable=v).pack(anchor="w", pady=2)

            target_meta = [
                ("opencode", "OpenCode（原生 0-token）"),
                ("t3", "T3 Code（原生 0-token，自动重启）"),
                ("claude", "Claude Code（原生 0-token）"),
                ("codex", "Codex（原生 0-token）"),
                ("deepseek", "DeepSeek（原生 0-token）"),
                ("agy", "Antigravity CLI（agy -p 建壳）"),
            ]
            chk_vars: dict[str, tk.BooleanVar] = {}
            for k, lbl in target_meta:
                is_here = bool(present.get(k))
                suffix = "" if is_here else " [未检测到]"
                default_on = is_here and k in ("opencode", "t3")
                v = tk.BooleanVar(value=default_on)
                chk_vars[k] = v
                ttk.Checkbutton(lf_dst, text=f"{lbl}{suffix}", variable=v).pack(anchor="w", pady=2)

            foot = ttk.Frame(body)
            foot.pack(fill="x", pady=(10, 0))

            def _start() -> None:
                chosen_src = [k for k, v in src_vars.items() if v.get()]
                chosen = [k for k, v in chk_vars.items() if v.get()]
                if not chosen_src:
                    messagebox.showinfo("提示", "请至少勾选 1 个汇总来源。", parent=dlg)
                    return
                if not chosen:
                    messagebox.showinfo("提示", "请至少勾选 1 个目标 Agent。", parent=dlg)
                    return
                dlg.destroy()

                def task() -> None:
                    res = local_ops.aggregate_and_sync_all_agents(
                        agy_dir=agy_d,
                        t3_dir=t3_d,
                        oc_data_dir=oc_d,
                        sources=chosen_src,
                        targets=chosen,
                        mode=mode,
                        oc_directory=tdir,
                        sync_policy=policy,
                        log=self.log,
                    )
                    lines = [
                        f"扫描会话：{res['total_scanned']} 条 → 去重后唯一标题：{res['unique_titles']} 个（解决冲突 {res['dup_resolved']} 组）",
                        "",
                    ]
                    for tgt, st in res["per_target"].items():
                        tag = "原生0-token" if tgt in ("opencode", "t3", "claude", "codex", "deepseek") else "官方接口/CLI"
                        lines.append(
                            f"• {tgt} ({tag})：写入 {st['imported']} / 覆盖 {st['replaced']} / 跳过 {st['skipped']} / 异常 {st['errors']}"
                        )
                    self.root.after(0, _load_sessions)
                    self.root.after(0, lambda: messagebox.showinfo("全端汇总同步完成", "\n".join(lines)))

                self._run_bg(task)

            ttk.Button(foot, text="取消", width=9, command=dlg.destroy).pack(side="right", padx=(6, 0))
            ttk.Button(foot, text="开始汇总同步", width=14, command=_start).pack(side="right")

        r_eb = ttk.Frame(t_exp)
        r_eb.pack(fill="x", pady=(4, 0))
        ttk.Button(r_eb, text="刷新", width=5, command=_load_sessions).pack(side="left", padx=(0, 4))
        ttk.Button(r_eb, text="全选", width=5, command=lambda: lb.select_set(0, "end")).pack(side="left", padx=(0, 4))
        ttk.Button(r_eb, text="导入选中到目标", command=_do_import_target).pack(side="left", padx=(0, 4))
        ttk.Button(r_eb, text="汇总全端并同步", command=_do_aggregate_sync_all).pack(side="left", padx=(0, 4))
        ttk.Button(r_eb, text="导出交接包", command=lambda: _do_export(False)).pack(side="left", padx=(0, 4))
        ttk.Button(
            r_eb,
            text="交接目录",
            command=lambda: (local_ops.HANDOFF_DIR.mkdir(parents=True, exist_ok=True), open_in_file_manager(local_ops.HANDOFF_DIR)),
        ).pack(side="right")

        def _on_main_tab_changed(_e=None) -> None:
            if self.main_nb.select() == str(parent):
                if var_oc_target_dir.get().strip() == str(Path.home()):
                    var_oc_target_dir.set(local_ops.detect_default_opencode_project_dir(self._get_oc_data_dir()))
                _refresh_skills()
                _scan_all()
                _load_sessions()

        self.main_nb.bind("<<NotebookTabChanged>>", _on_main_tab_changed)

    def _refresh_agy_status(self) -> None:
        running = core.is_antigravity_running()
        if running:
            self.btn_toggle_agy.configure(text="停止 Antigravity")
        else:
            self.btn_toggle_agy.configure(text="启动 Antigravity")

    def _toggle_antigravity(self) -> None:
        running = core.is_antigravity_running()
        if running:
            ok = messagebox.askyesno(
                "确认停止 Antigravity",
                f"检测到 Antigravity 正在运行（{', '.join(running)}）。\n\n"
                "停止后才可安全执行「清理已删除会话」或 Antigravity 恢复同步。\n确定立即停止吗？",
            )
            if not ok:
                return

            def task() -> None:
                core.stop_antigravity(log=self.log)
                self.root.after(0, self._refresh_agy_status)

            self._run_bg(task)
        else:
            agy_raw = self.var_agy_dir.get().strip()
            agy_p = Path(agy_raw).expanduser() if agy_raw else None

            def task() -> None:
                core.start_antigravity(log=self.log, agy_dir=agy_p)
                self.root.after(500, self._refresh_agy_status)

            self._run_bg(task)

    def _scan_orphans(self) -> None:
        self._refresh_agy_status()
        try:
            agy_dir = self._get_agy_dir()
        except Exception as exc:
            messagebox.showerror("目录错误", str(exc))
            return
        info = core.find_orphans(agy_dir)
        n_sum = len(info["orphan_summaries"])
        n_sub = len(info["orphan_subagents"])
        n_ann = len(info["orphan_anns"])
        n_br = len(info["orphan_brains"])
        msg = (
            f"主会话：{info['valid_count']} 个  |  "
            f"索引残留：{n_sum} 条  |  孤儿子代理：{n_sub} 个  |  孤儿注解：{n_ann} 个  |  孤儿 brain：{n_br} 个"
        )
        self.var_orphan_summary.set(msg)
        self.log(f"[残留扫描] {msg}")

    def _cleanup_local(self, on_done=None) -> None:
        try:
            agy_dir = self._get_agy_dir()
        except Exception as exc:
            messagebox.showerror("目录错误", str(exc))
            return
        info = core.find_orphans(agy_dir)
        n_sum = len(info["orphan_summaries"])
        n_sub = len(info["orphan_subagents"])
        n_ann = len(info["orphan_anns"])
        n_br = len(info["orphan_brains"])
        if (n_sum + n_sub + n_ann + n_br) == 0:
            self.log("扫描完成：没有发现已删除或孤儿残留会话。")
            messagebox.showinfo("无需清理", f"当前 {info['valid_count']} 个主会话数据都很干净，没有发现已删除或孤儿残留。")
            return

        needs_db_write = (n_sum + n_sub) > 0
        running = core.is_antigravity_running()
        force = self.var_force.get()
        auto_restart = False

        if needs_db_write and running and not force:
            ok = messagebox.askyesno(
                "Antigravity 正在运行",
                f"检测到 Antigravity 正在运行（{', '.join(running)}），且本次需要清理数据库索引：\n\n"
                f"• conversation_summaries.db 残留索引：{n_sum} 条\n"
                f"• 父会话已删除的子代理：{n_sub} 个\n"
                f"• annotations 孤儿标题注解：{n_ann} 个\n"
                f"• brain 孤儿目录：{n_br} 个\n\n"
                "是否自动执行：先关闭 Antigravity → 备份并清理残留 → 再自动重新拉起？",
            )
            if not ok:
                return
            auto_restart = True
        else:
            online_hint = "\n（仅清理孤儿文件/目录，不写数据库，无需退出 Antigravity）" if (running and not needs_db_write) else ""
            ok = messagebox.askyesno(
                "确认清理已删除会话",
                f"检测到以下已删除/无本体的残留数据（清理前会自动备份）：\n\n"
                f"• conversation_summaries.db 残留索引：{n_sum} 条\n"
                f"• 父会话已删除的子代理：{n_sub} 个\n"
                f"• annotations 孤儿标题注解：{n_ann} 个\n"
                f"• brain 孤儿目录：{n_br} 个{online_hint}\n\n"
                f"确定立即清理吗？（不会影响现有的 {info['valid_count']} 个主会话及存活子代理）",
            )
            if not ok:
                return

        def task() -> None:
            res = core.cleanup_orphans(agy_dir, force=force, auto_restart=auto_restart, log=self.log)
            self.root.after(0, self._refresh_local_stats)
            self.root.after(0, self._scan_orphans)
            if on_done is not None:
                self.root.after(0, on_done)
            restart_note = "\n已尝试自动重新拉起 Antigravity。" if (auto_restart and running) else ""
            self.root.after(
                0,
                lambda: messagebox.showinfo(
                    "清理完成",
                    f"已移除：索引 {res['removed_summaries']} 条 / 孤儿子代理 {res['removed_subagents']} 个 / "
                    f"注解 {res['removed_anns']} 个 / 目录 {res['removed_brains']} 个。{restart_note}",
                ),
            )

        self._run_bg(task)

    def _confirm_scope_action(self, action_title: str, extras: dict[str, bool], extra_details: list[str] | None = None) -> bool:
        selected = [label for k, label in SCOPE_LABELS if extras.get(k)]
        if not selected:
            messagebox.showinfo("提示", "请先在第 1 步勾选至少 1 项要同步的软件或部署项。")
            return False
        skipped_sw = [label for k, label in SCOPE_LABELS[:3] if not extras.get(k)]
        lines = [
            f"即将执行：{action_title}",
            "",
            "本次【仅处理以下已勾选内容】：",
            *[f"  ✓ {lbl}" for lbl in selected],
        ]
        if skipped_sw:
            lines.extend(["", f"以下未勾选软件将被完全跳过（不打包、不覆盖、不检查运行状态）：", f"  ✕ {'、'.join(skipped_sw)}"])
        if self.var_mirror.get() and ("导入" in action_title or "下载" in action_title):
            lines.extend(["", "注意：已勾选「完全镜像覆盖本地」（已自动备份，仅覆盖上述已勾选软件）。"])
        if os.name != "nt" and extras.get("rules") and ("导入" in action_title or "下载" in action_title):
            lines.extend(["", "提示：已勾选「全局规则」，若发送端是 Windows，请注意核对 ~/.gemini/GEMINI.md 中的路径与 PowerShell 约束。"])
        if extra_details:
            lines.extend(["", *extra_details])
        return messagebox.askyesno("确认同步范围", "\n".join(lines))

    # --- LAN / Tailscale actions ---
    def _toggle_server(self) -> None:
        if self.server and self.server.is_running:
            self.server.stop()
            self.server = None
            self.btn_srv.configure(text="启动本机共享服务")
            self.var_srv_status.set("共享服务：未启动")
            return
        try:
            agy_dir = self._get_agy_dir(allow_missing=True)
            t3_dir = self._get_t3_dir()
            port = self._get_port()
            machine = self.var_machine.get().strip() or socket.gethostname()
            self._persist_cfg()
            self.server = core.SyncShareServer(
                agy_dir=agy_dir,
                machine=machine,
                port=port,
                token=self.var_token.get(),
                log=self.log,
                t3_dir=t3_dir,
                oc_data_dir=self._get_oc_data_dir(),
                oc_config_dir=core.default_opencode_config_dir(),
            )
            self.server.start()
            self.btn_srv.configure(text="停止共享服务")
            self.var_srv_status.set(f"监听中：0.0.0.0:{port}")
        except Exception as exc:
            messagebox.showerror("启动失败", str(exc))
            self.log(f"[错误] 启动共享服务失败：{exc}")

    def _run_bg(self, fn) -> None:
        def wrapper() -> None:
            try:
                fn()
            except Exception as exc:
                self.log(f"[错误] {exc}")
                self.root.after(0, lambda e=exc: messagebox.showerror("操作失败", str(e)))
        threading.Thread(target=wrapper, daemon=True).start()

    def _preview_peer(self) -> None:
        peer = self.var_peer_ip.get().strip()
        if not peer:
            messagebox.showinfo("提示", "请先输入对方的 Tailscale 或局域网 IP。")
            return
        self._persist_cfg()
        self.log(f"正在连接 {peer} ...")

        def task() -> None:
            info = core.fetch_peer_info(peer, token=self.var_token.get())
            titles = "、".join(info.get("titles", [])[:4])
            t3 = info.get("t3") or {}
            t3_part = (
                f"  |  T3：{t3.get('projects', 0)} 项目/{t3.get('threads', 0)} 线程 ({t3.get('size_mb', 0)} MB)"
                if t3.get("exists")
                else ""
            )
            oc = info.get("opencode") or {}
            oc_part = (
                f"  |  OpenCode：{oc.get('sessions', 0)} 会话/{oc.get('keys', 0)} 密钥 ({oc.get('size_mb', 0)} MB)"
                if oc.get("exists")
                else ""
            )
            text = (
                f"已连接：{info.get('machine', '?')}  |  AGY：{info.get('conversations', 0)} 会话/"
                f"{info.get('annotations', 0)} 注解 ({info.get('size_mb', 0)} MB){t3_part}{oc_part}\n"
                f"示例标题：{titles or '（无）'}"
            )
            self.root.after(0, lambda: self.var_peer_summary.set(text))
            self.log(
                f"对方 {info.get('machine')} 在线：AGY {info.get('conversations')} 会话 ({info.get('size_mb')} MB)"
                + (f"，T3 {t3.get('threads', 0)} 线程 ({t3.get('size_mb', 0)} MB)" if t3.get("exists") else "")
                + (f"，OpenCode {oc.get('sessions', 0)} 会话/{oc.get('keys', 0)} 密钥" if oc.get("exists") else "")
            )

        self._run_bg(task)

    def _format_sync_done_message(self, headline: str, stats: dict) -> str:
        lines = [headline]
        if stats.get("conv_written") or stats.get("ann_written") or stats.get("summary_inserted") or stats.get("summary_updated"):
            lines.append(
                f"• 已同步 Antigravity：会话库 {stats.get('conv_written', 0)}，注解 {stats.get('ann_written', 0)}，"
                f"索引 +{stats.get('summary_inserted', 0)}/{stats.get('summary_updated', 0)}"
            )
        if stats.get("t3_restored"):
            lines.append(f"• 已恢复 T3 Code：{stats.get('t3_projects', 0)} 个项目，{stats.get('t3_threads', 0)} 个线程（{stats.get('t3_dir', '')}）")
        if stats.get("oc_restored"):
            lines.append(f"• 已恢复 OpenCode：{stats.get('oc_sessions', 0)} 个会话，{stats.get('oc_keys', 0)} 组模型密钥/凭据（{stats.get('oc_config_dir', '')}）")
        if stats.get("plugin_enabled_updated"):
            lines.append(f"• 已同步插件启用/停用状态：{stats['plugin_enabled_updated']} 项")
        if stats.get("pruned_extras"):
            lines.append(f"• 已镜像精简多余目录/文件：{stats['pruned_extras']} 项（已移至备份目录）")
        if stats.get("missing_runtimes"):
            lines.append(f"• 检测到新机缺少底层工具：{', '.join(stats['missing_runtimes'])}")
        if stats.get("missing_plugins"):
            lines.append(f"• 检测到新机缺少启用插件：{', '.join(stats['missing_plugins'][:6])}" + (f" 等 {len(stats['missing_plugins'])} 个" if len(stats["missing_plugins"]) > 6 else ""))
        manual_logs = stats.get("manual_logs") or []
        if manual_logs:
            lines.append("")
            lines.append("请在底部「运行日志」查看并按需执行以下手动命令：")
            for m in manual_logs[:5]:
                lines.append("• " + (m[:120] + "..." if len(m) > 120 else m))
            if len(manual_logs) > 5:
                lines.append(f"• （共 {len(manual_logs)} 条，详见运行日志）")
            if stats.get("checklist_path"):
                lines.append(f"清单文件：{stats['checklist_path']}")
        lines.append("")
        lines.append("请重启对应软件使其加载最新数据。")
        return "\n".join(lines)

    def _show_sync_done_dialog(self, headline: str, stats: dict) -> None:
        manual_commands = stats.get("manual_commands") or []
        manual_logs = stats.get("manual_logs") or []
        checklist_path = stats.get("checklist_path") or ""

        if not manual_commands:
            msg = self._format_sync_done_message(headline, stats)
            messagebox.showinfo("同步完成", msg)
            return

        dlg = tk.Toplevel(self.root)
        dlg.title("同步完成")
        dlg.geometry("760x560")
        dlg.minsize(640, 420)
        _apply_window_icon(dlg)
        dlg.transient(self.root)
        dlg.grab_set()

        summary_lines = [headline]
        if stats.get("conv_written") or stats.get("ann_written") or stats.get("summary_inserted") or stats.get("summary_updated"):
            summary_lines.append(
                f"• 已同步 Antigravity：会话库 {stats.get('conv_written', 0)}，注解 {stats.get('ann_written', 0)}，"
                f"索引 +{stats.get('summary_inserted', 0)}/{stats.get('summary_updated', 0)}"
            )
        if stats.get("t3_restored"):
            summary_lines.append(f"• 已恢复 T3 Code：{stats.get('t3_projects', 0)} 个项目，{stats.get('t3_threads', 0)} 个线程（{stats.get('t3_dir', '')}）")
        if stats.get("oc_restored"):
            summary_lines.append(f"• 已恢复 OpenCode：{stats.get('oc_sessions', 0)} 个会话，{stats.get('oc_keys', 0)} 组模型密钥/凭据（{stats.get('oc_config_dir', '')}）")
        if stats.get("plugin_enabled_updated"):
            summary_lines.append(f"• 已同步插件启用/停用状态：{stats['plugin_enabled_updated']} 项")
        if stats.get("pruned_extras"):
            summary_lines.append(f"• 已镜像精简多余目录/文件：{stats['pruned_extras']} 项（已移至备份目录）")
        if stats.get("missing_runtimes"):
            summary_lines.append(f"• 检测到新机缺少底层工具：{', '.join(stats['missing_runtimes'])}")
        if stats.get("missing_plugins"):
            mp = stats["missing_plugins"]
            extra = f" 等 {len(mp)} 个" if len(mp) > 6 else ""
            summary_lines.append(f"• 检测到新机缺少启用插件：{', '.join(mp[:6])}{extra}")

        top_frame = ttk.Frame(dlg, padding=(14, 12, 14, 6))
        top_frame.pack(fill="x")
        ttk.Label(top_frame, text="\n".join(summary_lines), justify="left", wraplength=720).pack(anchor="w")

        hint_text = "以下命令不含标签或省略号，点击右侧「复制」即可直接粘贴到 PowerShell / 终端执行："
        ttk.Label(top_frame, text=hint_text, foreground="#0b5394").pack(anchor="w", pady=(8, 0))

        container = ttk.Frame(dlg, padding=(14, 0, 14, 6))
        container.pack(fill="both", expand=True)
        canvas = tk.Canvas(container, highlightthickness=0)
        vsb = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))
        canvas.configure(yscrollcommand=vsb.set)
        canvas.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        def _on_wheel(event) -> None:
            if getattr(event, "num", None) == 4:
                canvas.yview_scroll(-1, "units")
                return
            if getattr(event, "num", None) == 5:
                canvas.yview_scroll(1, "units")
                return
            delta = -1 * (event.delta // 120) if event.delta else 0
            if delta:
                canvas.yview_scroll(delta, "units")

        def _bind_wheel(_e) -> None:
            canvas.bind_all("<MouseWheel>", _on_wheel)
            canvas.bind_all("<Button-4>", _on_wheel)
            canvas.bind_all("<Button-5>", _on_wheel)

        def _unbind_wheel(_e=None) -> None:
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                try:
                    canvas.unbind_all(seq)
                except Exception:
                    pass

        canvas.bind("<Enter>", _bind_wheel)
        canvas.bind("<Leave>", _unbind_wheel)

        def _copy_text(text: str, btn: ttk.Button, orig_label: str) -> None:
            dlg.clipboard_clear()
            dlg.clipboard_append(text)
            btn.configure(text="已复制")
            dlg.after(1200, lambda: btn.winfo_exists() and btn.configure(text=orig_label))

        all_cmds_text = "\n".join(item["command"] for item in manual_commands if item.get("command"))

        for item in manual_commands:
            card = ttk.LabelFrame(inner, text=item["title"], padding=(8, 5))
            card.pack(fill="x", pady=(0, 6))
            if item.get("note"):
                ttk.Label(card, text=item["note"], foreground="#555555").pack(anchor="w", pady=(0, 3))
            row = ttk.Frame(card)
            row.pack(fill="x")
            cmd_str = item["command"]
            lines_est = max(1, min(4, (len(cmd_str) // 82) + 1))
            txt = tk.Text(row, height=lines_est, font=("Consolas", 9), wrap="char", relief="solid", borderwidth=1)
            txt.insert("1.0", cmd_str)
            txt.configure(state="disabled")
            txt.pack(side="left", fill="x", expand=True, padx=(0, 8))
            btn_copy = ttk.Button(row, text="复制", width=8)
            btn_copy.configure(command=lambda c=cmd_str, b=btn_copy: _copy_text(c, b, "复制"))
            btn_copy.pack(side="right", anchor="n")

        cmd_set = {item["command"] for item in manual_commands}
        title_prefixes = tuple(f"[{item['title']}]" for item in manual_commands)
        extra_notes = [
            m for m in manual_logs
            if m not in cmd_set and not m.startswith(title_prefixes)
        ]
        if extra_notes:
            note_frame = ttk.LabelFrame(inner, text="其他提醒", padding=(8, 5))
            note_frame.pack(fill="x", pady=(2, 6))
            ttk.Label(note_frame, text="\n".join(f"• {n}" for n in extra_notes), justify="left", wraplength=690).pack(anchor="w")

        foot = ttk.Frame(dlg, padding=(14, 6, 14, 12))
        foot.pack(fill="x")
        if checklist_path:
            ttk.Label(foot, text=f"清单文件：{checklist_path}", foreground="#555555").pack(anchor="w", pady=(0, 6))
        ttk.Label(foot, text="请重启对应软件使改动生效。", foreground="#274e13").pack(side="left")

        def _close_dlg() -> None:
            _unbind_wheel()
            dlg.destroy()

        dlg.protocol("WM_DELETE_WINDOW", _close_dlg)

        btn_close = ttk.Button(foot, text="确定", width=10, command=_close_dlg)
        btn_close.pack(side="right")
        if checklist_path and Path(checklist_path).exists():
            ttk.Button(foot, text="打开清单文件", command=lambda p=checklist_path: open_in_file_manager(p)).pack(side="right", padx=(0, 6))
        btn_all = ttk.Button(foot, text="一键复制全部命令")
        btn_all.configure(command=lambda: _copy_text(all_cmds_text, btn_all, "一键复制全部命令"))
        btn_all.pack(side="right", padx=(0, 6))

    def _pull_peer(self) -> None:
        peer = self.var_peer_ip.get().strip()
        if not peer:
            messagebox.showinfo("提示", "请先输入对方的 Tailscale 或局域网 IP。")
            return
        extras = self._get_extras()
        if not self._confirm_scope_action(f"从远端 {peer} 下载并同步到本机", extras):
            return
        agy_dir = self._get_agy_dir(allow_missing=True)
        t3_dir = self._get_t3_dir()
        oc_data_dir = self._get_oc_data_dir()
        self._persist_cfg()
        force = self.var_force.get()
        mirror = self.var_mirror.get()

        def task() -> None:
            stats = core.download_and_apply_from_peer(
                peer,
                agy_dir,
                token=self.var_token.get(),
                force=force,
                mirror=mirror,
                extras=extras,
                log=self.log,
                t3_dir=t3_dir,
                oc_data_dir=oc_data_dir,
                oc_config_dir=core.default_opencode_config_dir(),
            )
            self.root.after(0, self._refresh_local_stats)
            self.root.after(
                0, lambda s=stats: self._show_sync_done_dialog("已按所选范围下载并同步远端数据！", s)
            )

        self._run_bg(task)

    # --- Offline bundle (export/import clean .zip) ---
    def _export_zip_bundle(self) -> None:
        agy_dir = self._get_agy_dir(allow_missing=True)
        t3_dir = self._get_t3_dir()
        oc_data_dir = self._get_oc_data_dir()
        oc_config_dir = core.default_opencode_config_dir()
        extras = self._get_extras()
        if not any(extras.values()):
            messagebox.showinfo("提示", "请先在第 1 步勾选至少 1 项要导出的数据。")
            return
        if (
            extras.get("core_agy")
            and not agy_dir.exists()
            and not (extras.get("t3") and t3_dir.exists())
            and not (extras.get("opencode") and (oc_data_dir.exists() or oc_config_dir.exists()))
        ):
            messagebox.showerror("目录错误", f"数据目录不存在：{agy_dir}")
            return
        machine = self.var_machine.get().strip() or socket.gethostname()
        default_name = f"{core.BUNDLE_PREFIX}-{machine}.zip"
        dest = filedialog.asksaveasfilename(
            title="导出选中项数据包",
            defaultextension=".zip",
            initialfile=default_name,
            filetypes=[("ZIP 数据包", "*.zip")],
        )
        if not dest:
            return
        dest_path = Path(dest)
        self._persist_cfg()

        def task() -> None:
            manifest = core.build_bundle(
                agy_dir,
                dest_path,
                machine,
                extras=extras,
                log=self.log,
                t3_dir=t3_dir,
                oc_data_dir=oc_data_dir,
                oc_config_dir=oc_config_dir,
            )
            chosen_lbls = "、".join(lbl for k, lbl in SCOPE_LABELS if extras.get(k))
            self.root.after(
                0,
                lambda: messagebox.showinfo(
                    "导出成功",
                    f"已导出：{dest_path.name}（{manifest['zip_size_mb']} MB）\n"
                    f"包含内容：{chosen_lbls}\n\n"
                    "可在另一台机器勾选对应项后点「导入并恢复选中项」。",
                ),
            )
            if os.name == "nt" or sys.platform == "darwin":
                open_in_file_manager(dest_path.parent)

        self._run_bg(task)

    def _import_zip_bundle(self) -> None:
        extras = self._get_extras()
        if not any(extras.values()):
            messagebox.showinfo("提示", "请先在第 1 步勾选至少 1 项要恢复的软件或部署项。")
            return
        src = filedialog.askopenfilename(
            title="选择 Ai Sync 数据包 (.zip)",
            filetypes=[("ZIP 数据包", "*.zip"), ("所有文件", "*.*")],
        )
        if not src:
            return
        src_path = Path(src)
        try:
            binfo = core.inspect_bundle(src_path)
        except Exception as exc:
            messagebox.showerror("读取数据包失败", str(exc))
            return

        pkg_items: list[str] = []
        if binfo["has_agy"]:
            pkg_items.append(f"Antigravity ({binfo['conversations_count']} 会话)")
        if binfo["has_t3"]:
            pkg_items.append(f"T3 Code ({binfo['t3_threads_count']} 线程)")
        if binfo["has_opencode"]:
            pkg_items.append(f"OpenCode ({binfo['opencode_sessions_count']} 会话/{binfo['opencode_keys_count']} 密钥)")
        for ex in binfo["present_extras"]:
            lbl = dict(SCOPE_LABELS).get(ex, ex)
            pkg_items.append(lbl)

        details = [f"数据包 ({src_path.name}, {binfo['zip_size_mb']} MB) 内含：{('、'.join(pkg_items)) or '空'}"]
        missing_in_zip = []
        if extras.get("core_agy") and not binfo["has_agy"]:
            missing_in_zip.append("Antigravity 会话")
        if extras.get("t3") and not binfo["has_t3"]:
            missing_in_zip.append("T3 Code (.t3 含模型/Key/Codex)")
        if extras.get("opencode") and not binfo["has_opencode"]:
            missing_in_zip.append("OpenCode (含模型Key)")
        if missing_in_zip:
            details.append(f"提示：数据包内缺少你勾选的【{'、'.join(missing_in_zip)}】，这些缺项不会修改本机。")

        if not self._confirm_scope_action(f"从 {src_path.name} 恢复选中项", extras, extra_details=details):
            return

        agy_dir = self._get_agy_dir(allow_missing=True)
        t3_dir = self._get_t3_dir()
        oc_data_dir = self._get_oc_data_dir()
        self._persist_cfg()
        force = self.var_force.get()
        mirror = self.var_mirror.get()

        def task() -> None:
            stats = core.apply_bundle(
                src_path,
                agy_dir,
                force=force,
                mirror=mirror,
                log=self.log,
                t3_dir=t3_dir,
                oc_data_dir=oc_data_dir,
                oc_config_dir=core.default_opencode_config_dir(),
                selected_items=extras,
            )
            self.root.after(0, self._refresh_local_stats)
            self.root.after(
                0, lambda s=stats, n=src_path.name: self._show_sync_done_dialog(f"已按所选范围从 {n} 恢复！", s)
            )

        self._run_bg(task)

    def _on_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._poll_after_id is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except Exception:
                pass
            self._poll_after_id = None
        try:
            try:
                self._persist_cfg()
            except Exception:
                pass
            srv = self.server
            self.server = None
            if srv is not None:
                try:
                    srv.stop(wait_timeout=1.2)
                except Exception:
                    pass
        finally:
            try:
                self.root.quit()
            except Exception:
                pass
            try:
                self.root.destroy()
            except Exception:
                pass


def main() -> None:
    root = tk.Tk()
    AiSyncApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
