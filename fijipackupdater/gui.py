"""Tkinter 图形界面。"""

from __future__ import annotations

import ctypes
import logging
import logging.handlers
import os
import queue
import sys
import threading
import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path
from typing import Optional
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from . import __version__, config
from .downloader import DownloadCancelled
from .service import UpdaterService, UpdateCheck, UpdateResult
from .util import format_bytes, format_datetime, format_duration, format_speed
from .version import validate_install_dir

log = logging.getLogger(__name__)

MIRROR_CHOICES = [
    ("auto", "自动（测速选择最快）"),
    ("pasteur", "法国巴斯德镜像"),
    ("official", "官方源（美国）"),
    ("custom", "自定义…"),
]

UPDATE_MODE_CHOICES = [
    ("incremental", "增量更新：只替换变化的文件（推荐）"),
    ("full", "下载完整包（约 673 MB）"),
]

COLOR_OK = "#1a7f37"
COLOR_UPDATE = "#bf6a02"
COLOR_UNKNOWN = "#57606a"
COLOR_ERROR = "#b42318"


class QueueLogHandler(logging.Handler):
    def __init__(self, q: queue.Queue):
        super().__init__()
        self.q = q

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.q.put(("log", record.levelno, self.format(record)))
        except Exception:
            pass


class UpdaterApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.settings = config.load_settings()
        self.cancel_event = threading.Event()
        self.q: queue.Queue = queue.Queue()
        self.busy = False
        self.current_task = ""
        self.current_stage = ""
        self.check_result: Optional[UpdateCheck] = None
        self.last_backup: Optional[Path] = None
        self._auto_checking = False
        self._bar_mode = "determinate"
        self._last_check_time = 0.0

        self.title(f"{config.APP_TITLE} {__version__}（非官方）")
        screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
        win_w = min(980, max(860, screen_w - 160))
        win_h = min(920, max(760, screen_h - 120))
        self.geometry(f"{win_w}x{win_h}")
        self.minsize(820, 760)
        self._log_height = 8 if win_h >= 800 else 3
        try:
            self.iconbitmap(str(config.assets_dir() / "fijipack.ico"))
        except Exception:
            pass

        self._setup_fonts()
        self._setup_logging()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.after(80, self._poll_queue)
        if os.environ.get("FIJI_UPDATER_SMOKE_TEST"):
            self.after(900, self.destroy)
        else:
            self.after(600, self._auto_check)

    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------
    def _setup_fonts(self) -> None:
        families = set(tkfont.families(self))
        family = "Microsoft YaHei UI" if "Microsoft YaHei UI" in families else "Segoe UI"
        self._family = family
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family=family, size=10)
            except tk.TclError:
                pass
        try:
            self.tk.call("tk", "scaling", self.winfo_fpixels("1i") / 72.0)
        except tk.TclError:
            pass
        style = ttk.Style(self)
        try:
            if "vista" in style.theme_names():
                style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure("Title.TLabel", font=(family, 18, "bold"))
        style.configure("Subtitle.TLabel", foreground="#57606a")
        style.configure("Field.TLabel", foreground="#57606a")
        style.configure("Value.TLabel", font=(family, 10, "bold"))
        style.configure("Stage.TLabel", font=(family, 10, "bold"))
        style.configure("Accent.TButton", font=(family, 10, "bold"))
        style.configure("TLabelframe.Label", font=(family, 10, "bold"))

    def _setup_logging(self) -> None:
        logger = logging.getLogger("fijipackupdater")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        for handler in list(logger.handlers):
            logger.removeHandler(handler)

        gui_handler = QueueLogHandler(self.q)
        gui_handler.setLevel(logging.INFO)
        gui_handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        logger.addHandler(gui_handler)

        try:
            config.logs_dir().mkdir(parents=True, exist_ok=True)
            file_handler = logging.handlers.RotatingFileHandler(
                config.logs_dir() / "fijipack-updater.log", maxBytes=2 * 1024 * 1024,
                backupCount=3, encoding="utf-8")
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
            logger.addHandler(file_handler)
        except OSError:
            pass

        if sys.stderr is not None:
            stream = logging.StreamHandler()
            stream.setLevel(logging.INFO)
            stream.setFormatter(logging.Formatter("%(message)s"))
            logger.addHandler(stream)

    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=(14, 10, 14, 10))
        root.grid(row=0, column=0, sticky="nsew")
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        root.grid_columnconfigure(0, weight=1)

        header = ttk.Frame(root)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(0, weight=1)
        ttk.Label(header, text=config.APP_TITLE, style="Title.TLabel").grid(
            row=0, column=0, sticky="w")
        tk.Label(header, text="非官方", bg="#eaeef2", fg="#57606a",
                 padx=8, pady=2, font=(self._family, 9, "bold")).grid(
            row=0, column=1, sticky="w", padx=(8, 0))
        ttk.Label(header, text="非官方第三方工具 · 官方完整包 · 增量替换变化的文件 · 完整性校验",
                  style="Subtitle.TLabel").grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self.badge = tk.Label(header, text="尚未检查", bg=COLOR_UNKNOWN, fg="white",
                              padx=10, pady=3, font=(self._family, 9, "bold"))
        self.badge.grid(row=0, column=2, rowspan=2, sticky="e", padx=(12, 0))

        # 安装位置
        path_frame = ttk.LabelFrame(root, text="安装位置", padding=10)
        path_frame.grid(row=1, column=0, sticky="ew", pady=(12, 0))
        path_frame.grid_columnconfigure(1, weight=1)
        ttk.Label(path_frame, text="Fiji 目录", style="Field.TLabel").grid(
            row=0, column=0, sticky="w")
        self.install_var = tk.StringVar(value=self.settings.install_dir)
        self.install_entry = ttk.Entry(path_frame, textvariable=self.install_var)
        self.install_entry.grid(row=0, column=1, sticky="ew", padx=(8, 8))
        self.browse_btn = ttk.Button(path_frame, text="浏览…", command=self._browse)
        self.browse_btn.grid(row=0, column=2)
        self.open_btn = ttk.Button(path_frame, text="打开", width=6, command=self._open_install)
        self.open_btn.grid(row=0, column=3, padx=(6, 0))

        # 版本状态
        status_frame = ttk.LabelFrame(root, text="版本状态", padding=10)
        status_frame.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        status_frame.grid_columnconfigure(1, weight=1)
        ttk.Label(status_frame, text="本地版本", style="Field.TLabel").grid(row=0, column=0, sticky="w")
        self.local_label = ttk.Label(status_frame, text="—", style="Value.TLabel")
        self.local_label.grid(row=0, column=1, sticky="w", padx=(10, 0))
        ttk.Label(status_frame, text="最新完整包", style="Field.TLabel").grid(
            row=1, column=0, sticky="w", pady=(4, 0))
        self.remote_label = ttk.Label(status_frame, text="尚未检查", style="Value.TLabel")
        self.remote_label.grid(row=1, column=1, sticky="w", padx=(10, 0), pady=(4, 0))
        ttk.Label(status_frame, text="下载源", style="Field.TLabel").grid(
            row=2, column=0, sticky="w", pady=(4, 0))
        self.mirror_label = ttk.Label(status_frame, text="—")
        self.mirror_label.grid(row=2, column=1, sticky="w", padx=(10, 0), pady=(4, 0))
        self.message_label = ttk.Label(status_frame, text="点击“检查更新”获取最新版本信息。",
                                       wraplength=820, foreground="#57606a")
        self.message_label.grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))

        # 更新设置
        opt_frame = ttk.LabelFrame(root, text="更新设置", padding=10)
        opt_frame.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        opt_frame.grid_columnconfigure(3, weight=1)

        ttk.Label(opt_frame, text="下载源", style="Field.TLabel").grid(row=0, column=0, sticky="w")
        self.mirror_var = tk.StringVar()
        self.mirror_combo = ttk.Combobox(
            opt_frame, textvariable=self.mirror_var, state="readonly", width=24,
            values=[label for _, label in MIRROR_CHOICES])
        self.mirror_combo.grid(row=0, column=1, sticky="w", padx=(8, 18))
        self.mirror_combo.bind("<<ComboboxSelected>>", lambda _e: self._update_custom_state())

        ttk.Label(opt_frame, text="连接数", style="Field.TLabel").grid(row=0, column=2, sticky="w")
        self.conn_var = tk.IntVar(value=self.settings.connections)
        self.conn_spin = ttk.Spinbox(opt_frame, from_=config.MIN_CONNECTIONS,
                                     to=config.MAX_CONNECTIONS, width=5,
                                     textvariable=self.conn_var)
        self.conn_spin.grid(row=0, column=3, sticky="w", padx=(8, 18))
        ttk.Label(opt_frame, text="（官方源超过 16 连接会限流）",
                  style="Field.TLabel").grid(row=0, column=4, sticky="w")

        ttk.Label(opt_frame, text="自定义镜像", style="Field.TLabel").grid(
            row=1, column=0, sticky="w", pady=(8, 0))
        self.custom_var = tk.StringVar(value=self.settings.custom_mirror)
        self.custom_entry = ttk.Entry(opt_frame, textvariable=self.custom_var)
        self.custom_entry.grid(row=1, column=1, columnspan=4, sticky="ew", padx=(8, 0), pady=(8, 0))

        self.backup_var = tk.BooleanVar(value=self.settings.backup_before_update)
        self.preserve_var = tk.BooleanVar(value=self.settings.preserve_user_files)
        self.backup_check = ttk.Checkbutton(
            opt_frame, text="更新前保留旧版本备份（推荐）", variable=self.backup_var)
        self.backup_check.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.preserve_check = ttk.Checkbutton(
            opt_frame, text="完整包模式：恢复旧安装中的额外插件/脚本/jar（推荐）",
            variable=self.preserve_var)
        self.preserve_check.grid(row=2, column=2, columnspan=3, sticky="w", pady=(8, 0))

        ttk.Label(opt_frame, text="更新方式", style="Field.TLabel").grid(
            row=3, column=0, sticky="w", pady=(8, 0))
        self.mode_var = tk.StringVar()
        self.mode_combo = ttk.Combobox(
            opt_frame, textvariable=self.mode_var, state="readonly", width=30,
            values=[label for _, label in UPDATE_MODE_CHOICES])
        self.mode_combo.grid(row=3, column=1, sticky="w", padx=(8, 18), pady=(8, 0))
        ttk.Label(opt_frame,
                  text="增量模式仍以官方完整包为准：只读取包内目录，下载变化的文件。",
                  style="Field.TLabel", wraplength=520).grid(
            row=3, column=2, columnspan=3, sticky="w", pady=(8, 0))

        self.preserve_modified_var = tk.BooleanVar(
            value=self.settings.preserve_modified_files)
        self.preserve_modified_check = ttk.Checkbutton(
            opt_frame, text="保留本地修改过的文件（推荐：只更新未被修改的文件）",
            variable=self.preserve_modified_var)
        self.preserve_modified_check.grid(row=4, column=0, columnspan=5,
                                          sticky="w", pady=(8, 0))

        self.only_site_var = tk.BooleanVar(value=self.settings.only_update_site_files)
        self.only_site_check = ttk.Checkbutton(
            opt_frame,
            text="只更新更新站文件（跳过 Java 运行时/启动器等未跟踪文件）",
            variable=self.only_site_var)
        self.only_site_check.grid(row=5, column=0, columnspan=5,
                                  sticky="w", pady=(8, 0))

        # 按钮
        buttons = ttk.Frame(root)
        buttons.grid(row=4, column=0, sticky="ew", pady=(12, 0))
        self.check_btn = ttk.Button(buttons, text="检查更新", command=self._start_check)
        self.check_btn.grid(row=0, column=0)
        self.update_btn = ttk.Button(buttons, text="下载并更新", style="Accent.TButton",
                                     command=self._start_update)
        self.update_btn.grid(row=0, column=1, padx=(8, 0))
        self.diag_btn = ttk.Button(buttons, text="网络诊断", command=self._start_diagnose)
        self.diag_btn.grid(row=0, column=2, padx=(8, 0))
        self.cancel_btn = ttk.Button(buttons, text="取消", command=self._cancel, state="disabled")
        self.cancel_btn.grid(row=0, column=3, padx=(8, 0))
        self.backup_btn = ttk.Button(buttons, text="打开旧版本备份", command=self._open_backup,
                                     state="disabled")
        self.backup_btn.grid(row=0, column=4, padx=(8, 0))

        # 进度
        prog_frame = ttk.Frame(root)
        prog_frame.grid(row=5, column=0, sticky="ew", pady=(12, 0))
        prog_frame.grid_columnconfigure(1, weight=1)
        self.stage_label = ttk.Label(prog_frame, text="就绪", style="Stage.TLabel")
        self.stage_label.grid(row=0, column=0, sticky="w")
        self.pct_label = ttk.Label(prog_frame, text="", style="Field.TLabel")
        self.pct_label.grid(row=0, column=1, sticky="w", padx=(10, 0))
        self.speed_label = ttk.Label(prog_frame, text="", style="Field.TLabel")
        self.speed_label.grid(row=0, column=2, sticky="e")
        self.progressbar = ttk.Progressbar(prog_frame, mode="determinate", maximum=100)
        self.progressbar.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(6, 0))

        # 日志
        log_frame = ttk.LabelFrame(root, text="日志", padding=8)
        log_frame.grid(row=6, column=0, sticky="nsew", pady=(12, 0))
        log_frame.grid_rowconfigure(0, weight=1)
        log_frame.grid_columnconfigure(0, weight=1)
        root.grid_rowconfigure(6, weight=1)
        self.log_text = ScrolledText(log_frame, height=self._log_height, wrap="word", state="disabled",
                                     font=("Consolas", 9), borderwidth=1, relief="solid")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        self.log_text.tag_configure("WARNING", foreground="#9a6700")
        self.log_text.tag_configure("ERROR", foreground="#b42318")
        self.log_text.tag_configure("INFO", foreground="#24292f")
        log_buttons = ttk.Frame(log_frame)
        log_buttons.grid(row=1, column=0, sticky="e", pady=(6, 0))
        ttk.Button(log_buttons, text="复制日志", command=self._copy_log).grid(row=0, column=0)
        ttk.Button(log_buttons, text="打开日志目录", command=self._open_logs).grid(
            row=0, column=1, padx=(6, 0))

        footer = ttk.Label(root, text="提示：更新前请完全退出 Fiji；失败会自动重试并回滚，"
                                      "被替换的文件可在备份中找回。FijiPack Updater 与 Fiji/ImageJ 官方项目无关。",
                           style="Subtitle.TLabel")
        footer.grid(row=7, column=0, sticky="w", pady=(8, 0))

        self._apply_settings_to_ui()

    def _apply_settings_to_ui(self) -> None:
        labels = {key: label for key, label in MIRROR_CHOICES}
        self.mirror_var.set(labels.get(self.settings.mirror_mode, MIRROR_CHOICES[0][1]))
        mode_labels = {key: label for key, label in UPDATE_MODE_CHOICES}
        self.mode_var.set(mode_labels.get(self.settings.update_mode,
                                          UPDATE_MODE_CHOICES[0][1]))
        self.conn_var.set(self.settings.connections)
        self.backup_var.set(self.settings.backup_before_update)
        self.preserve_var.set(self.settings.preserve_user_files)
        self.preserve_modified_var.set(self.settings.preserve_modified_files)
        self.only_site_var.set(self.settings.only_update_site_files)
        self.custom_var.set(self.settings.custom_mirror)
        self.install_var.set(self.settings.install_dir)
        self._update_custom_state()

    def _update_custom_state(self) -> None:
        mode = self._selected_mode()
        usable = (mode == "custom") and not self.busy
        self.custom_entry.configure(state="normal" if usable else "disabled")

    def _selected_mode(self) -> str:
        current = self.mirror_var.get()
        for key, label in MIRROR_CHOICES:
            if label == current:
                return key
        return "auto"

    def _selected_update_mode(self) -> str:
        current = self.mode_var.get()
        for key, label in UPDATE_MODE_CHOICES:
            if label == current:
                return key
        return "incremental"

    # ------------------------------------------------------------------
    # 设置
    # ------------------------------------------------------------------
    def _collect_settings(self) -> bool:
        mode = self._selected_mode()
        custom = self.custom_var.get().strip().rstrip("/")
        if mode == "custom":
            if not custom:
                messagebox.showwarning("自定义镜像", "请填写自定义镜像地址。")
                return False
            if not (custom.startswith("http://") or custom.startswith("https://")):
                messagebox.showwarning("自定义镜像", "镜像地址需要以 http:// 或 https:// 开头。")
                return False
        install_dir = self.install_var.get().strip()
        if not install_dir:
            messagebox.showwarning("安装位置", "请选择 Fiji 安装目录。")
            return False
        try:
            connections = int(self.conn_var.get())
        except (tk.TclError, ValueError):
            connections = config.DEFAULT_CONNECTIONS
        self.settings.install_dir = os.path.abspath(os.path.expanduser(install_dir))
        self.settings.update_mode = self._selected_update_mode()
        self.settings.mirror_mode = mode
        self.settings.custom_mirror = custom
        self.settings.connections = max(config.MIN_CONNECTIONS,
                                        min(config.MAX_CONNECTIONS, connections))
        self.settings.backup_before_update = bool(self.backup_var.get())
        self.settings.preserve_user_files = bool(self.preserve_var.get())
        self.settings.preserve_modified_files = bool(self.preserve_modified_var.get())
        self.settings.only_update_site_files = bool(self.only_site_var.get())
        config.save_settings(self.settings)
        return True

    # ------------------------------------------------------------------
    # 任务调度
    # ------------------------------------------------------------------
    def _auto_check(self) -> None:
        if self.busy or os.environ.get("FIJI_UPDATER_SMOKE_TEST"):
            return
        if self._selected_mode() == "custom" and not self.custom_var.get().strip():
            return
        self._start_check(silent=True)

    def _start_check(self, silent: bool = False) -> None:
        if self.busy:
            return
        if not self._collect_settings():
            return
        if not validate_install_dir(Path(self.settings.install_dir))[0]:
            ok, msg = validate_install_dir(Path(self.settings.install_dir))
            if not silent:
                messagebox.showerror("安装目录无效", msg)
            log.warning("安装目录无效：%s", msg)
            if not silent:
                return
        self._auto_checking = bool(silent)
        self._start_worker("检查更新", self._task_check)

    def _start_update(self) -> None:
        if self.busy:
            return
        if not self._collect_settings():
            return
        ok, msg = validate_install_dir(Path(self.settings.install_dir))
        if not ok:
            messagebox.showerror("安装目录无效", msg)
            return
        force = False
        incremental = self.settings.update_mode == "incremental"
        if self.check_result and self.check_result.needs_update is False:
            question = ("是否仍然检查完整包，并修复被修改或缺失的文件？"
                        if incremental else "是否仍然重新下载并安装最新完整包？")
            if not messagebox.askyesno("已是最新版本",
                                       f"{self.check_result.message}\n\n{question}"):
                return
            force = True
        size_text = format_bytes(self.check_result.remote_size) if (
            self.check_result and self.check_result.remote_size) else "约 673 MB"
        backup_note = ("被替换的文件会保留为备份。" if self.settings.backup_before_update
                       else "注意：已关闭备份，被替换的文件不会保留。")
        if incremental:
            if self.settings.preserve_modified_files:
                modified_note = ("本地修改过的文件会保留在原处，并复制到备份；"
                                 "只更新完整包中变化且本地未修改的文件。")
            else:
                modified_note = "注意：已关闭“保留本地修改”，本地修改过的包内文件会被官方版本覆盖。"
            scope_note = ("当前为“只更新更新站文件”模式：Java 运行时、启动器等"
                          "未跟踪文件会跳过，不会更新。\n"
                          if self.settings.only_update_site_files else "")
            detail = (f"将读取官方完整包（{size_text}）的目录清单，只下载并替换其中发生变化的文件：\n"
                      f"{self.settings.install_dir}\n\n"
                      f"通常只需下载几 MB；Java 运行时、启动器等如有变化也会自动包含。\n"
                      f"{scope_note}{modified_note}\n"
                      f"更新前请完全退出 Fiji。\n{backup_note}\n\n继续吗？")
        else:
            detail = (f"将下载官方完整包（{size_text}），校验 SHA-512 后替换安装目录：\n"
                      f"{self.settings.install_dir}\n\n"
                      f"更新前请完全退出 Fiji。\n"
                      f"{'旧版本会保留为备份。' if self.settings.backup_before_update else '注意：已关闭备份，更新后旧版本会被删除。'}\n\n"
                      f"继续吗？")
        if not messagebox.askyesno("开始更新", detail):
            return
        self._start_worker("更新", lambda: self._task_update(force))

    def _start_diagnose(self) -> None:
        if self.busy:
            return
        if not self._collect_settings():
            return
        self._start_worker("网络诊断", self._task_diagnose)

    def _start_worker(self, name: str, fn) -> None:
        self.cancel_event.clear()
        self.current_task = name
        self.current_stage = ""
        self.busy = True
        self._set_controls_enabled(False)
        self._set_stage(name, 0)
        self._set_progress_text("")
        log.info("开始%s…", name)

        def runner() -> None:
            try:
                result = fn()
                self.q.put(("result", name, result))
            except DownloadCancelled as exc:
                self.q.put(("cancelled", str(exc) or "已取消"))
            except Exception as exc:  # noqa: BLE001
                log.exception("%s失败", name)
                self.q.put(("error", name, str(exc)))
            finally:
                self.q.put(("worker_done", name))

        thread = threading.Thread(target=runner, name=f"task-{name}", daemon=True)
        thread.start()

    def _task_check(self):
        service = self._service()
        return service.check()

    def _task_update(self, force: bool):
        service = self._service()
        return service.update(force=force)

    def _task_diagnose(self) -> str:
        service = self._service()
        return service.diagnose()

    def _service(self) -> UpdaterService:
        return UpdaterService(
            self.settings,
            progress=lambda d, t, s, e: self.q.put(("progress", d, t, s, e)),
            stage=lambda text, total: self.q.put(("stage", text, total)),
            cancel=self.cancel_event,
        )

    def _cancel(self) -> None:
        if not self.busy:
            return
        self.cancel_event.set()
        self.cancel_btn.configure(state="disabled")
        self.stage_label.configure(text="正在取消…")

    # ------------------------------------------------------------------
    # 队列处理
    # ------------------------------------------------------------------
    def _poll_queue(self) -> None:
        try:
            while True:
                item = self.q.get_nowait()
                kind = item[0]
                if kind == "log":
                    self._append_log(item[1], item[2])
                elif kind == "stage":
                    self._set_stage(item[1], item[2])
                elif kind == "progress":
                    self._on_progress(item[1], item[2], item[3], item[4])
                elif kind == "result":
                    self._on_result(item[1], item[2])
                elif kind == "error":
                    self._on_error(item[1], item[2])
                elif kind == "cancelled":
                    self._on_cancelled(item[1])
                elif kind == "worker_done":
                    self._on_worker_done(item[1])
        except queue.Empty:
            pass
        self.after(80, self._poll_queue)

    def _on_progress(self, done: int, total: int, speed: float, eta) -> None:
        if total <= 0:
            return
        if self._bar_mode != "determinate":
            self.progressbar.stop()
            self.progressbar.configure(mode="determinate")
            self._bar_mode = "determinate"
        self.progressbar.configure(maximum=total, value=min(done, total))
        pct = done * 100.0 / total if total else 0
        self.pct_label.configure(text=f"{pct:5.1f}%  {format_bytes(done)} / {format_bytes(total)}")
        if speed and speed > 0:
            self.speed_label.configure(text=f"{format_speed(speed)}   剩余 {format_duration(eta)}")
        else:
            self.speed_label.configure(text="")

    def _set_stage(self, text: str, total: int) -> None:
        self.current_stage = text
        self.stage_label.configure(text=text)
        if total > 0:
            if self._bar_mode != "determinate":
                self.progressbar.stop()
                self.progressbar.configure(mode="determinate")
                self._bar_mode = "determinate"
            self.progressbar.configure(maximum=total, value=0)
            self.pct_label.configure(text=f"0.0%  {format_bytes(total)}")
        else:
            if self._bar_mode != "indeterminate":
                self.progressbar.configure(mode="indeterminate", maximum=100, value=0)
                self.progressbar.start(12)
                self._bar_mode = "indeterminate"
            self.pct_label.configure(text="")
        self.speed_label.configure(text="")

    def _on_result(self, name: str, result) -> None:
        if name == "检查更新" and isinstance(result, UpdateCheck):
            self.check_result = result
            self._apply_check(result)
        elif name == "更新" and isinstance(result, UpdateResult):
            self._apply_update(result)
        elif name == "网络诊断" and isinstance(result, str):
            log.info("网络诊断完成，结果已写入日志。")
            self._set_stage("诊断完成", 0)
            self.progressbar.stop()
            self.progressbar.configure(mode="determinate", maximum=100, value=100)
            self._bar_mode = "determinate"
            self.pct_label.configure(text="100%")

    def _apply_check(self, check: UpdateCheck) -> None:
        self.local_label.configure(text=check.local.describe())
        if check.remote_build:
            remote = format_datetime(check.remote_build)
        else:
            remote = "未知"
        if check.remote_size:
            remote += f"（{format_bytes(check.remote_size)}）"
        self.remote_label.configure(text=remote)
        host = check.remote_host
        extra = ""
        if check.selected and check.selected.sha512:
            extra = f"  SHA-512 {check.selected.sha512[:12]}…"
        self.mirror_label.configure(text=f"{host}{extra}")
        self.message_label.configure(text=check.message)
        incremental = self.settings.update_mode == "incremental"
        if check.status == "update":
            self._badge("发现新版本", COLOR_UPDATE)
            self.update_btn.configure(text="增量更新" if incremental else "下载并更新")
        elif check.status == "latest":
            self._badge("已是最新", COLOR_OK)
            self.update_btn.configure(text="检查并修复文件" if incremental else "重新安装最新版")
        else:
            self._badge("版本未知", COLOR_UNKNOWN)
            self.update_btn.configure(text="增量安装" if incremental else "下载并安装最新版")
        for warning in check.warnings:
            log.warning(warning)
        self._set_stage("检查完成", 0)
        self.progressbar.stop()
        self.progressbar.configure(mode="determinate", maximum=100, value=100)
        self._bar_mode = "determinate"
        self.pct_label.configure(text="100%")
        self.speed_label.configure(text="")

    def _apply_update(self, result: UpdateResult) -> None:
        self.check_result = result.check
        self.last_backup = result.backup
        if result.updated:
            self._badge("更新完成", COLOR_OK)
            self.local_label.configure(
                text=f"{format_datetime(result.check.remote_build)}（刚刚安装）")
            self._set_stage("更新完成", 0)
            self.progressbar.stop()
            self.progressbar.configure(mode="determinate", maximum=100, value=100)
            self._bar_mode = "determinate"
            self.pct_label.configure(text="100%")
            self.speed_label.configure(text="")
            restored_count = len(result.restored.get("copied", [])) if result.restored else 0
            summary = result.message
            if restored_count:
                summary += f"\n已恢复 {restored_count} 个额外文件。"
            if result.backup:
                summary += f"\n被替换/移除/保留文件的备份：{result.backup.name}"
                self.backup_btn.configure(state="normal")
            if messagebox.askyesno("更新完成", summary + "\n\n是否打开 Fiji 安装目录？"):
                self._open_install()
        else:
            self._badge("已是最新", COLOR_OK)
            self.message_label.configure(text=result.message)
            if result.preserved or result.preserved_metadata:
                messagebox.showinfo("已保留本地修改", result.message)
            elif result.skipped_runtime:
                messagebox.showinfo("更新站文件已是最新", result.message)
            else:
                messagebox.showinfo("无需更新", result.message)

    def _on_error(self, name: str, message: str) -> None:
        silent = self._auto_checking and name == "检查更新"
        self._badge("操作失败", COLOR_ERROR)
        if silent:
            self.message_label.configure(text=f"自动检查失败：{message[:200]}")
        self._set_stage(f"{name}失败", 0)
        self.progressbar.stop()
        self.progressbar.configure(mode="determinate", maximum=100, value=0)
        self._bar_mode = "determinate"
        self.pct_label.configure(text="")
        self.speed_label.configure(text="")
        log.error("%s：%s", name, message)
        if not silent:
            messagebox.showerror(f"{name}失败", message[:1500])
        self._auto_checking = False

    def _on_cancelled(self, message: str) -> None:
        self._badge("已取消", COLOR_UNKNOWN)
        self._set_stage("已取消", 0)
        self.progressbar.stop()
        self.progressbar.configure(mode="determinate", maximum=100, value=0)
        self._bar_mode = "determinate"
        self.pct_label.configure(text="")
        self.speed_label.configure(text="")
        log.warning("操作已取消：%s", message)

    def _on_worker_done(self, name: str) -> None:
        self.busy = False
        self.current_task = ""
        self._auto_checking = False
        self._set_controls_enabled(True)

    def _badge(self, text: str, color: str) -> None:
        self.badge.configure(text=text, bg=color)

    # ------------------------------------------------------------------
    # 日志与杂项
    # ------------------------------------------------------------------
    def _append_log(self, level: int, message: str) -> None:
        tag = "ERROR" if level >= logging.ERROR else ("WARNING" if level >= logging.WARNING else "INFO")
        self.log_text.configure(state="normal")
        at_bottom = self.log_text.yview()[1] >= 0.999
        self.log_text.insert("end", message + "\n", tag)
        lines = int(self.log_text.index("end-1c").split(".")[0])
        if lines > 3000:
            self.log_text.delete("1.0", f"{lines - 2500}.0")
        if at_bottom:
            self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _copy_log(self) -> None:
        text = self.log_text.get("1.0", "end-1c")
        self.clipboard_clear()
        self.clipboard_append(text)
        log.info("日志已复制到剪贴板。")

    def _open_logs(self) -> None:
        try:
            config.logs_dir().mkdir(parents=True, exist_ok=True)
            os.startfile(str(config.logs_dir()))
        except OSError as exc:
            messagebox.showerror("打开日志目录", str(exc))

    def _browse(self) -> None:
        initial = self.install_var.get() or str(config.default_install_dir())
        chosen = filedialog.askdirectory(title="选择 Fiji 安装目录", initialdir=initial)
        if chosen:
            self.install_var.set(os.path.normpath(chosen))
            ok, msg = validate_install_dir(Path(chosen))
            if not ok:
                messagebox.showwarning("目录检查", msg)
            self.check_result = None
            self.local_label.configure(text="—")
            self.remote_label.configure(text="尚未检查")
            self.message_label.configure(text="已更换安装目录，请重新检查更新。")

    def _open_install(self) -> None:
        path = self.install_var.get().strip()
        if path and os.path.isdir(path):
            try:
                os.startfile(os.path.abspath(path))
            except OSError as exc:
                messagebox.showerror("打开目录", str(exc))
        else:
            messagebox.showwarning("打开目录", "安装目录不存在。")

    def _open_backup(self) -> None:
        if self.last_backup and Path(self.last_backup).is_dir():
            try:
                os.startfile(str(self.last_backup))
                return
            except OSError:
                pass
        messagebox.showinfo("旧版本备份", "没有可打开的备份目录。")

    def _set_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for widget in (self.check_btn, self.update_btn, self.diag_btn,
                       self.browse_btn, self.open_btn):
            try:
                widget.configure(state=state)
            except tk.TclError:
                pass
        for widget in (self.install_entry, self.mirror_combo, self.mode_combo,
                       self.conn_spin, self.backup_check, self.preserve_check,
                       self.preserve_modified_check, self.only_site_check):
            try:
                widget.configure(state=state if widget not in (self.mirror_combo, self.mode_combo)
                                 else ("readonly" if enabled else "disabled"))
            except tk.TclError:
                pass
        self._update_custom_state()
        self.cancel_btn.configure(state="normal" if not enabled else "disabled")
        if enabled:
            self.cancel_event.clear()

    def _set_progress_text(self, text: str) -> None:
        self.pct_label.configure(text=text)

    def _on_close(self) -> None:
        if self.busy:
            if self.current_stage in ("解压", "安装（备份并替换）", "恢复用户文件"):
                messagebox.showwarning("正在安装", "正在写入安装目录，请等待完成后再关闭。")
                return
            if not messagebox.askyesno(
                    "确认退出",
                    "当前任务尚未完成。\n下载已完成的文件会保留，下次可继续续传。\n\n仍要退出吗？"):
                return
            self.cancel_event.set()
        self._collect_settings()
        self.destroy()


def run() -> int:
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass
    app = UpdaterApp()
    app.mainloop()
    return 0
