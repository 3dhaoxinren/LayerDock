"""Tk desktop interface for printer control and watched-folder transfers."""

from __future__ import annotations

import ipaddress
import logging
from logging.handlers import RotatingFileHandler
from collections import OrderedDict
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any

from .config import AppSettings, SettingsStore, app_data_dir
from .sdcp import SDCPError, SDCPUnsupportedError, SDCPPrinterClient, PrinterInfo, discover_printers, is_printer_idle, printer_activity, local_ip_for
from .terminal_files import (TerminalFilesError, TerminalProfileStore, list_terminal_files,
                             read_preview_header, change_terminal_file, rename_target)
from .goo_preview import decode_preview
from .watcher import GooCandidate, GooFolderWatcher

logger = logging.getLogger(__name__)

COLORS = {
    "canvas": "#F3F5F4",
    "surface": "#FFFFFF",
    "surface_alt": "#F6F7F6",
    "sidebar": "#E9EEEB",
    "line": "#DDE3DF",
    "text": "#202722",
    "muted": "#59635E",
    "accent": "#B4472E",
    "accent_hover": "#963A26",
    "accent_soft": "#F5E5DF",
    "success": "#28734D",
    "warning": "#8A5A12",
    "danger": "#A63E34",
    "danger_soft": "#F8E9E6",
    "danger_pressed": "#F1D8D3",
    "disabled": "#E7ECE9",
    "disabled_text": "#87928D",
    "button_hover": "#EAF0ED",
    "button_pressed": "#E1E8E4",
    "table_hover": "#EDF2EF",
    "tab_hover": "#E6EEEA",
    "on_accent": "#FFFFFF",
}


class MarsDeskApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.store = SettingsStore()
        self.settings = self.store.load()
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.transfer_queue: queue.Queue[tuple[Path, bool, str] | None] = queue.Queue()
        self.stop_worker = threading.Event()
        self.state_condition = threading.Condition()
        self.client: SDCPPrinterClient | None = None
        self.watcher: GooFolderWatcher | None = None
        self._connected = False
        self._latest_status: dict[str, Any] = {}
        self._auto_send_enabled = False
        self._monitoring_enabled = False
        self._status_refreshing = False
        self._discovery_running = False
        self.discovery_window: tk.Toplevel | None = None
        self.discovered_printers: dict[str, PrinterInfo] = {}
        self._queued: set[str] = set()
        self._rows: dict[str, str] = {}
        self.terminal_profiles = TerminalProfileStore()
        self._files_request: object | None = None
        self._files_unsupported_client: SDCPPrinterClient | None = None
        self._file_entries: dict[str, Any] = {}
        self._file_operation: object | None = None
        self._file_io_lock = threading.Lock()
        self._preview_request: object | None = None
        self._preview_after: str | None = None
        self._preview_cache: OrderedDict[tuple, bytes] = OrderedDict()
        self._preview_queue: queue.Queue = queue.Queue(maxsize=1)
        self._preview_image: tk.PhotoImage | None = None
        self._next_event = self.root.after(120, self._drain_events)
        self._next_status = self.root.after(3500, self._refresh_status)

        self.root.title("层序 · LayerDock")
        brand_folder = Path(__file__).with_name('web') / 'brand'
        self._brand_icon = tk.PhotoImage(file=str(brand_folder / 'layerdock-256.png'))
        self._brand_avatar = tk.PhotoImage(file=str(brand_folder / 'layerdock-96.png')).subsample(2)
        self.root.iconphoto(True, self._brand_icon)
        self.root.geometry("1120x780")
        self.root.minsize(960, 680)
        self.root.configure(bg=COLORS["canvas"])
        self._setup_style()
        self._build_ui()
        self._load_settings()

        self.worker = threading.Thread(target=self._transfer_worker, name="transfer-queue", daemon=True)
        self.worker.start()
        self.preview_worker = threading.Thread(target=self._preview_worker, name="file-preview", daemon=True)
        self.preview_worker.start()
        self.root.protocol("WM_DELETE_WINDOW", self._close)

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame", background=COLORS["canvas"])
        style.configure("Panel.TFrame", background=COLORS["surface"])
        style.configure("Sidebar.TFrame", background=COLORS["sidebar"])
        style.configure("TLabel", background=COLORS["canvas"], foreground=COLORS["text"], font=("Segoe UI", 10))
        style.configure("Panel.TLabel", background=COLORS["surface"], foreground=COLORS["text"], font=("Segoe UI", 10))
        style.configure("Sidebar.TLabel", background=COLORS["sidebar"], foreground=COLORS["text"], font=("Segoe UI", 9))
        style.configure("SidebarHeading.TLabel", background=COLORS["sidebar"], foreground=COLORS["muted"], font=("Segoe UI Semibold", 9))
        style.configure("PanelMuted.TLabel", background=COLORS["surface"], foreground=COLORS["muted"], font=("Segoe UI", 9))
        style.configure("Title.TLabel", font=("Segoe UI Semibold", 18), foreground=COLORS["text"])
        style.configure("Subtitle.TLabel", font=("Segoe UI", 9), foreground=COLORS["muted"])
        style.configure(
            "Section.TLabel", background=COLORS["surface"],
            font=("Segoe UI Semibold", 11), foreground=COLORS["text"],
        )
        style.configure("Muted.TLabel", foreground=COLORS["muted"])
        style.configure("Status.TLabel", background=COLORS["surface"], font=("Segoe UI Semibold", 12), foreground=COLORS["text"])
        style.configure("Job.TLabel", background=COLORS["surface"], font=("Segoe UI Semibold", 19), foreground=COLORS["text"])
        style.configure(
            "BrandMark.TLabel", background=COLORS["accent"], foreground=COLORS["on_accent"],
            font=("Segoe UI Semibold", 11), padding=(8, 8),
        )
        style.configure(
            "Connection.TLabel", background=COLORS["surface_alt"], foreground=COLORS["muted"],
            font=("Segoe UI Semibold", 9), padding=(8, 8),
        )
        style.configure(
            "Connected.TLabel", background=COLORS["accent_soft"], foreground=COLORS["success"],
            font=("Segoe UI Semibold", 9), padding=(8, 8),
        )
        style.configure(
            "TButton",
            font=("Segoe UI Semibold", 9),
            padding=(12, 8),
            borderwidth=0,
            relief="flat",
        )
        style.map(
            "TButton",
            background=[("disabled", COLORS["disabled"]), ("pressed", COLORS["button_pressed"]), ("active", COLORS["button_hover"])],
            foreground=[("disabled", COLORS["disabled_text"]), ("!disabled", COLORS["text"])],
        )
        style.configure(
            "Accent.TButton",
            background=COLORS["accent"],
            foreground=COLORS["on_accent"],
        )
        style.map(
            "Accent.TButton",
            background=[("disabled", COLORS["disabled"]), ("pressed", COLORS["accent_hover"]), ("active", COLORS["accent_hover"])],
            foreground=[("disabled", COLORS["disabled_text"]), ("!disabled", COLORS["on_accent"])],
        )
        style.configure(
            "Danger.TButton",
            background=COLORS["danger_soft"],
            foreground=COLORS["danger"],
        )
        style.map(
            "Danger.TButton",
            background=[("disabled", COLORS["disabled"]), ("pressed", COLORS["danger_pressed"]), ("active", COLORS["danger_soft"])],
            foreground=[("disabled", COLORS["disabled_text"]), ("!disabled", COLORS["danger"])],
        )
        style.configure(
            "Nav.TButton", background=COLORS["sidebar"], foreground=COLORS["muted"],
            anchor="w", padding=(12, 10),
        )
        style.map(
            "Nav.TButton", background=[("active", COLORS["button_hover"])],
            foreground=[("!disabled", COLORS["text"])],
        )
        style.configure(
            "NavSelected.TButton", background=COLORS["accent_soft"], foreground=COLORS["accent"],
            anchor="w", padding=(12, 10),
        )
        style.map(
            "NavSelected.TButton", background=[("active", COLORS["accent_soft"])],
            foreground=[("!disabled", COLORS["accent"])],
        )
        style.configure(
            "TEntry", padding=(8, 8), fieldbackground=COLORS["surface"], foreground=COLORS["text"],
            bordercolor=COLORS["line"], lightcolor=COLORS["line"], darkcolor=COLORS["line"],
        )
        style.map(
            "TEntry",
            bordercolor=[("focus", COLORS["accent"])],
            lightcolor=[("focus", COLORS["accent"])],
            darkcolor=[("focus", COLORS["accent"])],
        )
        style.configure("Treeview", rowheight=32, font=("Segoe UI", 9), background=COLORS["surface"], fieldbackground=COLORS["surface"], foreground=COLORS["text"], borderwidth=0)
        style.configure(
            "Treeview.Heading", font=("Segoe UI Semibold", 9), background=COLORS["surface_alt"],
            foreground=COLORS["muted"], padding=(8, 8), relief="flat",
        )
        style.map("Treeview.Heading", background=[("active", COLORS["table_hover"])])
        style.map(
            "Treeview",
            background=[("selected", COLORS["accent_soft"])],
            foreground=[("selected", COLORS["text"])],
        )
        style.configure("TNotebook", background=COLORS["canvas"], borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure(
            "TNotebook.Tab", background=COLORS["canvas"], foreground=COLORS["muted"],
            padding=(16, 8), font=("Segoe UI Semibold", 9), borderwidth=0,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", COLORS["surface"]), ("active", COLORS["tab_hover"]), ("!selected", COLORS["canvas"])],
            foreground=[("selected", COLORS["accent"]), ("!selected", COLORS["muted"])],
        )
        style.configure(
            "Horizontal.TProgressbar",
            background=COLORS["accent"],
            troughcolor=COLORS["surface_alt"],
            bordercolor=COLORS["surface_alt"],
            thickness=8,
        )
        style.configure(
            "TCheckbutton",
            background=COLORS["surface"],
            foreground=COLORS["text"],
            font=("Segoe UI", 9),
            padding=(0, 3),
        )
        style.map(
            "TCheckbutton",
            background=[("active", COLORS["surface"])],
            foreground=[("disabled", COLORS["disabled_text"])],
        )

    def _build_ui(self) -> None:
        self._build_header()
        shell = ttk.Frame(self.root)
        shell.pack(fill="both", expand=True)
        self.sidebar = ttk.Frame(shell, style="Sidebar.TFrame", width=248, padding=16)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        self.workspace = ttk.Frame(shell, padding=(20, 12, 24, 8))
        self.workspace.pack(side="left", fill="both", expand=True)
        self._build_sidebar()
        self._build_transfer_status(self.workspace)
        self._build_main_tabs(self.workspace)
        self._build_footer()

    def _build_header(self) -> None:
        header = ttk.Frame(self.root, padding=(24, 24, 24, 16))
        header.pack(fill="x")
        brand = ttk.Frame(header)
        brand.pack(side="left")
        ttk.Label(brand, image=self._brand_avatar).pack(side="left", padx=(0, 8))
        identity = ttk.Frame(brand)
        identity.pack(side="left")
        ttk.Label(identity, text="层序 · LayerDock", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            identity,
            text="ELEGOO PRINTER MANAGER  ·  SDCP V1",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(4, 0))
        self.connection_text = tk.StringVar(value="未连接")
        self.connection_label = ttk.Label(header, textvariable=self.connection_text, style="Connection.TLabel")
        self.connection_label.pack(side="right")

    def _build_sidebar(self) -> None:
        ttk.Label(self.sidebar, text="打印机连接", style="SidebarHeading.TLabel").pack(anchor="w", pady=(2, 8))
        ttk.Label(self.sidebar, text="IPv4 地址", style="Sidebar.TLabel").pack(anchor="w", pady=(0, 5))
        self.ip_var = tk.StringVar()
        self.ip_entry = ttk.Entry(self.sidebar, textvariable=self.ip_var)
        self.ip_entry.pack(fill="x")
        connection_actions = ttk.Frame(self.sidebar, style="Sidebar.TFrame")
        connection_actions.pack(fill="x", pady=(8, 0))
        self.search_button = ttk.Button(connection_actions, text="搜索", command=self._search_printers)
        self.search_button.pack(side="left", fill="x", expand=True, padx=(0, 4))
        self.connect_button = ttk.Button(
            connection_actions,
            text="连接",
            style="Accent.TButton",
            command=self._connect,
        )
        self.connect_button.pack(side="left", fill="x", expand=True, padx=(4, 0))
        self.disconnect_button = ttk.Button(
            self.sidebar,
            text="断开连接",
            command=self._disconnect,
            state="disabled",
        )
        self.disconnect_button.pack(fill="x", pady=(8, 0))
        self.device_label = tk.StringVar(value="未选择设备")
        ttk.Label(
            self.sidebar,
            textvariable=self.device_label,
            style="Sidebar.TLabel",
            wraplength=212,
        ).pack(anchor="w", pady=(10, 0))
        ttk.Separator(self.sidebar).pack(fill="x", pady=(20, 16))
        ttk.Label(self.sidebar, text="工作区", style="SidebarHeading.TLabel").pack(anchor="w", pady=(0, 8))
        self.navigation_buttons: dict[str, ttk.Button] = {}
        for key, label in (
            ("device", "设备控制"),
            ("files", "打印机文件"),
            ("automation", "自动传输"),
        ):
            button = ttk.Button(
                self.sidebar,
                text=label,
                style="Nav.TButton",
                command=lambda page=key: self._show_page(page),
            )
            button.pack(fill="x", pady=2)
            self.navigation_buttons[key] = button

    def _build_transfer_status(self, parent: ttk.Frame) -> None:
        status = ttk.Frame(parent, style="Panel.TFrame", padding=12)
        status.pack(fill="x", pady=(0, 12))
        self.status_line = tk.StringVar(value="未连接到打印机")
        self.status_label = ttk.Label(status, textvariable=self.status_line, style="Status.TLabel")
        self.status_label.pack(side="left")
        transfer = ttk.Frame(status, style="Panel.TFrame")
        transfer.pack(side="right")
        self.transfer_text = tk.StringVar(value="空闲")
        ttk.Label(transfer, textvariable=self.transfer_text, style="PanelMuted.TLabel").pack(
            side="left", padx=(0, 12),
        )
        self.progress = ttk.Progressbar(transfer, mode="determinate", maximum=100, length=235)
        self.progress.pack(side="left")

    def _build_main_tabs(self, parent: ttk.Frame) -> None:
        heading = ttk.Frame(parent)
        heading.pack(fill="x", pady=(0, 12))
        self.page_title = tk.StringVar(value="设备控制")
        ttk.Label(heading, textvariable=self.page_title, style="Title.TLabel").pack(anchor="w")
        self.pages_container = ttk.Frame(parent)
        self.pages_container.pack(fill="both", expand=True)
        self.device_tab = ttk.Frame(self.pages_container, padding=0)
        self.files_tab = ttk.Frame(self.pages_container, padding=0)
        self.automation_tab = ttk.Frame(self.pages_container, padding=0)
        self._build_device_tab()
        self._build_files_tab()
        self._build_automation_tab()
        self._show_page("device")
        self._update_connection_actions()

    def _show_page(self, page: str) -> None:
        pages = {
            "device": (self.device_tab, "设备控制"),
            "files": (self.files_tab, "打印机文件"),
            "automation": (self.automation_tab, "自动传输"),
        }
        frame, title = pages[page]
        for item, _label in pages.values():
            item.pack_forget()
        frame.pack(fill="both", expand=True)
        self.page_title.set(title)
        for key, button in self.navigation_buttons.items():
            button.configure(style="NavSelected.TButton" if key == page else "Nav.TButton")
        if page == "files":
            self.root.after_idle(self._fit_file_columns)
            if self._connected:
                self._refresh_files()
        elif page == "automation":
            self.root.after_idle(self._fit_local_columns)

    def _build_footer(self) -> None:
        footer = ttk.Frame(self.root, padding=(16, 6, 16, 10))
        footer.pack(fill="x")
        self.message_var = tk.StringVar(value="就绪")
        ttk.Label(footer, textvariable=self.message_var, style="Muted.TLabel").pack(side="left")
        ttk.Label(footer, text="层序 LayerDock  ·  SDCP V1", style="Muted.TLabel").pack(side="right")

    def _build_device_tab(self) -> None:
        panel = ttk.Frame(self.device_tab, style="Panel.TFrame", padding=16)
        panel.pack(fill="x", anchor="n")
        top = ttk.Frame(panel, style="Panel.TFrame")
        top.pack(fill="x")
        ttk.Label(top, text="当前任务", style="Section.TLabel").pack(side="left")
        self.job_progress_text = tk.StringVar(value="暂无进度")
        ttk.Label(top, textvariable=self.job_progress_text, style="PanelMuted.TLabel").pack(side="right")
        self.job_name = tk.StringVar(value="暂无任务信息")
        self.job_name_label = ttk.Label(
            panel,
            textvariable=self.job_name,
            style="Job.TLabel",
            wraplength=760,
        )
        self.job_name_label.pack(anchor="w", pady=(16, 4))
        panel.bind("<Configure>", self._fit_job_name)
        self.job_detail = tk.StringVar(value="连接打印机后显示当前任务")
        ttk.Label(panel, textvariable=self.job_detail, style="PanelMuted.TLabel").pack(anchor="w")
        self.job_progress_bar = ttk.Progressbar(panel, mode="determinate", maximum=100, length=210)
        self.job_progress_bar.pack(fill="x", pady=(12, 0))
        controls = ttk.Frame(self.device_tab, padding=(0, 16, 0, 0))
        ttk.Label(self.device_tab, text="打印控制", style="Section.TLabel").pack(
            anchor="w", pady=(18, 0),
        )
        controls.pack(anchor="w")
        self.pause_button = ttk.Button(
            controls,
            text="暂停",
            command=self._run_printer_action("pause_print", "已发送暂停命令"),
        )
        self.pause_button.pack(side="left")
        self.continue_button = ttk.Button(
            controls,
            text="继续",
            command=self._run_printer_action("continue_print", "已发送继续命令"),
        )
        self.continue_button.pack(side="left", padx=(8, 0))
        self.stop_button = ttk.Button(
            controls,
            text="停止",
            style="Danger.TButton",
            command=self._stop_print,
        )
        self.stop_button.pack(side="left", padx=(8, 0))

    def _fit_job_name(self, event: tk.Event) -> None:
        self.job_name_label.configure(wraplength=max(320, event.width - 36))

    def _build_files_tab(self) -> None:
        toolbar = ttk.Frame(self.files_tab)
        toolbar.pack(fill="x", pady=(0, 10))
        self.file_refresh_button = ttk.Button(toolbar, text="刷新列表", command=self._refresh_files)
        self.file_refresh_button.pack(side="left")
        self.file_start_button = ttk.Button(
            toolbar,
            text="开始打印",
            style="Accent.TButton",
            command=self._start_selected,
        )
        self.file_start_button.pack(side="left", padx=(8, 0))
        self.file_delete_button = ttk.Button(
            toolbar,
            text="删除所选",
            style="Danger.TButton",
            command=self._delete_selected,
        )
        self.file_delete_button.pack(side="left", padx=(8, 0))
        self.file_rename_button = ttk.Button(toolbar, text="重命名", command=self._rename_selected)
        self.file_rename_button.pack(side="left", padx=(8, 0))
        self.file_settings_button = ttk.Button(toolbar, text="读取设置…", command=self._configure_terminal)
        self.file_settings_button.pack(side="left", padx=(8, 0))
        self.file_count = tk.StringVar(value="")
        ttk.Label(toolbar, textvariable=self.file_count, style="Muted.TLabel").pack(side="right")
        self.file_note = tk.StringVar(value="连接后自动读取切片列表")
        ttk.Label(self.files_tab, textvariable=self.file_note, style="Muted.TLabel").pack(anchor="w", pady=(0, 8))
        body = ttk.Frame(self.files_tab)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.columnconfigure(1, minsize=314)
        body.rowconfigure(0, weight=1)
        self.file_list_frame = ttk.Frame(body)
        self.file_list_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        preview = ttk.Frame(body, style="Panel.TFrame", padding=12, width=314)
        preview.grid(row=0, column=1, sticky="nsew")
        preview.pack_propagate(False)
        ttk.Label(preview, text="切片预览", style="Section.TLabel").pack(anchor="w", pady=(0, 12))
        self.preview_canvas = tk.Canvas(preview, width=290, height=290, background=COLORS["surface_alt"], highlightthickness=0)
        self.preview_canvas.pack(anchor="center")
        self.preview_name = tk.StringVar(value="")
        ttk.Label(preview, textvariable=self.preview_name, style="Section.TLabel", wraplength=286).pack(anchor="w", pady=(16, 8))
        self.preview_note = tk.StringVar(value="选择文件查看缩略图")
        ttk.Label(preview, textvariable=self.preview_note, style="PanelMuted.TLabel", wraplength=286).pack(anchor="w")
        self.file_tree = ttk.Treeview(self.file_list_frame, columns=("name", "size", "detail"), show="headings", selectmode="browse")
        self.file_tree.heading("name", text="文件名")
        self.file_tree.heading("size", text="大小")
        self.file_tree.heading("detail", text="来源 / 详情")
        self.file_tree.column("name", width=430, anchor="w")
        self.file_tree.column("size", width=130, anchor="e")
        self.file_tree.column("detail", width=260, anchor="w")
        file_scroll = ttk.Scrollbar(self.file_list_frame, orient="vertical", command=self.file_tree.yview)
        self.file_tree.configure(yscrollcommand=file_scroll.set)
        self.file_tree.pack(side="left", fill="both", expand=True)
        file_scroll.pack(side="right", fill="y")
        self.file_tree.bind("<<TreeviewSelect>>", self._on_file_selected)
        self.file_tree.bind("<Configure>", lambda _event: self._fit_file_columns())
        self.file_empty_text = tk.StringVar(value="连接打印机后刷新文件列表")
        self.file_empty = ttk.Label(
            self.file_list_frame,
            textvariable=self.file_empty_text,
            style="Muted.TLabel",
            wraplength=280,
            justify="center",
        )
        self.file_empty.place(relx=0.5, rely=0.55, anchor="center")
        self._update_file_actions()

    def _build_automation_tab(self) -> None:
        panel = ttk.Frame(self.automation_tab, style="Panel.TFrame", padding=(18, 16))
        panel.pack(fill="x")
        ttk.Label(panel, text="监视目录", style="Section.TLabel").grid(row=0, column=0, sticky="w")
        self.folder_var = tk.StringVar()
        ttk.Entry(panel, textvariable=self.folder_var).grid(row=1, column=0, sticky="ew", pady=(12, 0))
        ttk.Button(panel, text="浏览…", command=self._browse_folder).grid(row=1, column=1, padx=(8, 0), pady=(12, 0))
        self.monitor_var = tk.BooleanVar(value=False)
        self.auto_var = tk.BooleanVar(value=False)
        self.include_var = tk.BooleanVar(value=False)
        options = ttk.Frame(panel, style="Panel.TFrame")
        options.grid(row=2, column=0, columnspan=2, sticky="w", pady=(14, 0))
        ttk.Checkbutton(
            options, text="启用监视", variable=self.monitor_var, command=self._toggle_monitor,
        ).pack(side="left", padx=(0, 16))
        ttk.Checkbutton(
            options, text="自动上传 .goo", variable=self.auto_var, command=self._toggle_auto,
        ).pack(side="left", padx=(0, 16))
        ttk.Checkbutton(options, text="包含已有文件", variable=self.include_var, command=self._toggle_include_existing).pack(side="left")
        panel.columnconfigure(0, weight=1)

        actions = ttk.Frame(self.automation_tab, padding=(0, 12, 0, 10))
        actions.pack(fill="x")
        ttk.Button(actions, text="手动选择 .goo 上传", style="Accent.TButton", command=self._pick_upload).pack(side="left")
        ttk.Label(actions, text="上传完成不额外校验", style="Muted.TLabel").pack(side="right")

        self.local_tree = ttk.Treeview(self.automation_tab, columns=("name", "size", "state"), show="headings", selectmode="browse")
        self.local_tree.heading("name", text="本地切片")
        self.local_tree.heading("size", text="大小")
        self.local_tree.heading("state", text="状态")
        self.local_tree.column("name", width=510, anchor="w")
        self.local_tree.column("size", width=120, anchor="e")
        self.local_tree.column("state", width=250, anchor="w")
        local_scroll = ttk.Scrollbar(self.automation_tab, orient="vertical", command=self.local_tree.yview)
        self.local_tree.configure(yscrollcommand=local_scroll.set)
        self.local_tree.pack(side="left", fill="both", expand=True)
        local_scroll.pack(side="right", fill="y")
        self.local_tree.bind("<Configure>", lambda _event: self._fit_local_columns())
        self.local_empty = ttk.Label(
            self.automation_tab,
            text="切片文件进入队列后会显示在这里",
            style="Muted.TLabel",
        )
        self.local_empty.place(relx=0.5, rely=0.55, anchor="center")

    def _fit_file_columns(self) -> None:
        width = self.file_tree.winfo_width()
        if width <= 1:
            return
        usable = max(280, width - 16)
        self.file_tree.column("name", width=int(usable * 0.54))
        self.file_tree.column("size", width=int(usable * 0.16))
        self.file_tree.column("detail", width=int(usable * 0.30))

    def _fit_local_columns(self) -> None:
        width = self.local_tree.winfo_width()
        if width <= 1:
            return
        usable = max(280, width - 16)
        self.local_tree.column("name", width=int(usable * 0.54))
        self.local_tree.column("size", width=int(usable * 0.16))
        self.local_tree.column("state", width=int(usable * 0.30))

    def _load_settings(self) -> None:
        self.ip_var.set(self.settings.printer_ip)
        self.folder_var.set(self.settings.watch_folder)
        self.include_var.set(self.settings.include_existing)
        self.device_label.set(f"已保存地址  ·  {self.settings.printer_ip}")

    def _search_printers(self) -> None:
        if self._discovery_running:
            return
        self._discovery_running = True
        window = self.discovery_window
        if window is None or not window.winfo_exists():
            self._create_discovery_window()
        self.discovery_status.set("正在扫描本机连接的网络…")
        for item in self.discovery_tree.get_children():
            self.discovery_tree.delete(item)
        self._update_search_button()
        self._set_message("正在搜索局域网打印机")

        def run() -> None:
            try:
                printers = discover_printers()
                self.events.put(("discovery_results", printers))
            except Exception as exc:
                logger.exception("Printer discovery failed")
                self.events.put(("discovery_error", str(exc)))

        threading.Thread(target=run, name="printer-discovery", daemon=True).start()

    def _create_discovery_window(self) -> None:
        window = tk.Toplevel(self.root)
        self.discovery_window = window
        window.title("局域网打印机")
        window.geometry("700x420")
        window.minsize(580, 340)
        window.transient(self.root)
        window.configure(bg=COLORS["canvas"])
        body = ttk.Frame(window, padding=16)
        body.pack(fill="both", expand=True)
        heading = ttk.Frame(body)
        heading.pack(fill="x", pady=(0, 12))
        ttk.Label(heading, text="局域网设备", style="Title.TLabel").pack(side="left")
        self.discovery_status = tk.StringVar(value="正在扫描本机连接的网络…")
        ttk.Label(heading, textvariable=self.discovery_status, style="Muted.TLabel").pack(side="right")
        self._build_discovery_table(body)
        footer = ttk.Frame(body)
        footer.pack(fill="x", pady=(12, 0))
        ttk.Label(
            footer,
            text="选择设备仅填入地址；连接和打印操作仍需手动确认。",
            style="Muted.TLabel",
        ).pack(side="left")
        ttk.Button(footer, text="重新搜索", command=self._search_printers).pack(side="right", padx=(8, 0))
        ttk.Button(
            footer,
            text="使用所选设备",
            style="Accent.TButton",
            command=self._use_discovered_printer,
        ).pack(side="right")
        window.protocol("WM_DELETE_WINDOW", self._close_discovery_window)

    def _build_discovery_table(self, parent: ttk.Frame) -> None:
        results = ttk.Frame(parent)
        results.pack(fill="both", expand=True)
        columns = ("model", "ip", "version")
        self.discovery_tree = ttk.Treeview(results, columns=columns, show="headings", selectmode="browse")
        for column, label, width in (
            ("model", "设备", 300),
            ("ip", "IP 地址", 160),
            ("version", "协议", 120),
        ):
            self.discovery_tree.heading(column, text=label)
            self.discovery_tree.column(column, width=width, anchor="w")
        scrollbar = ttk.Scrollbar(results, orient="vertical", command=self.discovery_tree.yview)
        self.discovery_tree.configure(yscrollcommand=scrollbar.set)
        self.discovery_tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.discovery_tree.bind("<Double-1>", lambda _event: self._use_discovered_printer())

    def _show_discovery_results(self, printers: list[PrinterInfo]) -> None:
        self._discovery_running = False
        self._update_search_button()
        self.discovered_printers = {printer.printer_ip: printer for printer in printers}
        if not self.discovery_window or not self.discovery_window.winfo_exists():
            self.discovery_window = None
            self._set_message(f"局域网搜索完成：发现 {len(printers)} 台打印机")
            return
        for item in self.discovery_tree.get_children():
            self.discovery_tree.delete(item)
        for ip, printer in self.discovered_printers.items():
            model = printer.attributes.get("MachineName") or printer.attributes.get("Name") or "ELEGOO 打印机"
            self.discovery_tree.insert("", "end", iid=ip, values=(model, ip, printer.protocol_version or "SDCP"))
        count = len(printers)
        self.discovery_status.set(f"发现 {count} 台设备" if count else "未发现设备")
        self._set_message(f"局域网搜索完成：发现 {count} 台打印机")

    def _use_discovered_printer(self) -> None:
        selected = self.discovery_tree.selection()
        if not selected:
            self.discovery_status.set("先选择一台打印机")
            return
        ip = selected[0]
        printer = self.discovered_printers.get(ip)
        if not printer:
            return
        self.ip_var.set(ip)
        model = printer.attributes.get("MachineName") or printer.attributes.get("Name") or "ELEGOO 打印机"
        self.device_label.set(f"{model}  ·  {ip}")
        self._set_message(f"已选择 {model}；点击“连接”以建立连接")
        self._close_discovery_window()

    def _close_discovery_window(self) -> None:
        if self.discovery_window and self.discovery_window.winfo_exists():
            self.discovery_window.destroy()
        self.discovery_window = None

    def _update_search_button(self) -> None:
        state = "disabled" if self._connected or self._discovery_running else "normal"
        self.search_button.configure(state=state)

    def _save_settings(self) -> None:
        self.settings.printer_ip = self.ip_var.get().strip()
        self.settings.watch_folder = self.folder_var.get().strip()
        self.settings.include_existing = self.include_var.get()
        try:
            self.store.save(self.settings)
        except OSError as exc:
            self._set_message(f"设置保存失败：{exc}")

    def _browse_folder(self) -> None:
        was_monitoring = self._monitoring_enabled
        if was_monitoring:
            self._stop_watcher()
            self.monitor_var.set(False)
        selected = filedialog.askdirectory(initialdir=self.folder_var.get() or str(Path.home()))
        if selected:
            self.folder_var.set(selected)
            self._save_settings()
            if was_monitoring:
                self.monitor_var.set(True)
                self._toggle_monitor()
        elif was_monitoring:
            self.monitor_var.set(True)
            self._toggle_monitor()

    def _toggle_monitor(self) -> None:
        if self.monitor_var.get():
            folder = Path(self.folder_var.get().strip())
            if not folder.is_dir():
                self.monitor_var.set(False)
                messagebox.showerror("目录无效", "请选择一个已存在的切片输出目录。")
                return
            try:
                self.watcher = GooFolderWatcher(
                    folder,
                    lambda candidate: self.events.put(("candidate", candidate)),
                    include_existing=self.include_var.get(),
                    on_error=lambda text: self.events.put(("message", text)),
                )
                self.watcher.start()
                self._monitoring_enabled = True
                self._set_message("正在监视切片目录")
            except OSError as exc:
                self.monitor_var.set(False)
                messagebox.showerror("无法监视目录", str(exc))
        else:
            self._stop_watcher()
            if self.auto_var.get():
                self.auto_var.set(False)
                self._auto_send_enabled = False
            self._set_message("目录监视已停止")
        self._save_settings()

    def _toggle_include_existing(self) -> None:
        was_monitoring = self._monitoring_enabled
        if was_monitoring:
            self._stop_watcher()
            self.monitor_var.set(False)
        self._save_settings()
        if was_monitoring:
            self.monitor_var.set(True)
            self._toggle_monitor()

    def _toggle_auto(self) -> None:
        if self.auto_var.get() and not self.monitor_var.get():
            self.monitor_var.set(True)
            self._toggle_monitor()
            if not self.monitor_var.get():
                self.auto_var.set(False)
                return
        self._auto_send_enabled = self.auto_var.get()
        self._save_settings()
        self._set_message("自动上传已启用" if self._auto_send_enabled else "自动上传已关闭")

    def _stop_watcher(self) -> None:
        self._monitoring_enabled = False
        if self.watcher:
            self.watcher.stop()
            self.watcher = None

    def _connect(self) -> None:
        ip = self.ip_var.get().strip()
        try:
            ipaddress.IPv4Address(ip)
        except ipaddress.AddressValueError:
            messagebox.showerror("地址无效", "请输入打印机的 IPv4 地址。")
            return
        if self._connected:
            return
        self.connect_button.configure(state="disabled")
        self.ip_entry.configure(state="disabled")
        self.connection_text.set("正在连接")
        self.status_line.set("正在建立设备连接…")
        self._set_message("正在发现打印机并建立 SDCP 连接")
        self._save_settings()

        def run() -> None:
            try:
                local_ip = local_ip_for(ip)
                client = SDCPPrinterClient(
                    ip,
                    local_ip,
                    on_status=lambda status: self.events.put(("status", status)),
                    on_transfer=lambda progress, label: self.events.put(("transfer", (progress, label))),
                    on_connection=lambda connected: self.events.put(("connection", connected)),
                )
                self.client = client
                info = client.connect()
                self.events.put(("connected", info))
                client.request_status()
            except Exception as exc:
                logger.exception("Printer connection failed")
                self.events.put(("connect_error", str(exc)))

        threading.Thread(target=run, name="printer-connect", daemon=True).start()

    def _disconnect(self) -> None:
        client, self.client = self.client, None
        self._connected = False
        if client:
            threading.Thread(target=client.disconnect, name="printer-disconnect", daemon=True).start()
        self._set_connected_ui(False)
        self.connection_text.set("未连接")
        self.device_label.set("未选择设备")
        self._set_message("已断开连接")

    def _set_connected_ui(self, connected: bool) -> None:
        self._connected = connected
        self.connect_button.configure(state="disabled" if connected else "normal")
        self._update_search_button()
        self.disconnect_button.configure(state="normal" if connected else "disabled")
        self.ip_entry.configure(state="disabled" if connected else "normal")
        self.connection_text.set("已连接" if connected else "未连接")
        self.connection_label.configure(style="Connected.TLabel" if connected else "Connection.TLabel")
        if not connected:
            self.status_line.set("未连接到打印机")
            self._files_request = None
            self._files_unsupported_client = None
            self._set_files_placeholder("连接打印机后自动读取文件列表")
            self.file_note.set("连接后自动读取切片列表")
        self._update_connection_actions()
        with self.state_condition:
            self.state_condition.notify_all()

    def _update_connection_actions(self) -> None:
        state = "normal" if self._connected else "disabled"
        for button in (self.pause_button, self.continue_button, self.stop_button):
            button.configure(state=state)
        self._update_file_actions()

    def _update_file_actions(self) -> None:
        if not hasattr(self, "file_tree"):
            return
        available = self._connected and self._files_request is None and self._file_operation is None
        self.file_refresh_button.configure(state="normal" if available else "disabled")
        self.file_settings_button.configure(state="normal" if available else "disabled")
        selected = self.file_tree.selection()
        entry = self._file_entries.get(selected[0]) if selected else None
        enabled = available and entry is not None and not _entry_read_only(entry)
        state = "normal" if enabled else "disabled"
        self.file_start_button.configure(state=state)
        manageable = available and entry is not None and (not _entry_read_only(entry) or bool(entry.get("CanManage")))
        self.file_delete_button.configure(state="normal" if manageable else "disabled")
        self.file_rename_button.configure(state="normal" if manageable and _entry_read_only(entry) else "disabled")

    def _refresh_files(self) -> None:
        client = self.client
        if not client or not client.connected or not client.info or self._files_request is not None or self._file_operation is not None:
            return
        request = object()
        self._files_request = request
        unsupported = self._files_unsupported_client is client
        host, board_id = client.printer_ip, client.info.mainboard_id
        self._set_files_placeholder("正在读取打印机文件…")
        self.file_note.set("正在读取文件名和大小")
        self._update_file_actions()

        def run() -> None:
            compatibility = unsupported
            result = None
            error = None
            try:
                if not compatibility:
                    try:
                        result = client.list_files()
                    except SDCPUnsupportedError:
                        compatibility = True
                if compatibility:
                    profile = self.terminal_profiles.load(host, board_id)
                    if profile is None:
                        raise TerminalFilesError("此固件不支持网络文件列表。请在“读取设置…”中配置已开启的维护终端。")
                    result = list_terminal_files(host, profile)
            except Exception as exc:
                error = str(exc)
            self.events.put(("files_result", (client, request, result, error, compatibility)))

        threading.Thread(target=run, name="printer-files", daemon=True).start()

    def _finish_files(self, value: tuple) -> None:
        client, request, raw, error, compatibility = value
        if client is not self.client or request is not self._files_request or not self._connected:
            return
        self._files_request = None
        if compatibility:
            self._files_unsupported_client = client
        if error:
            self._set_files_placeholder(f"文件列表读取失败\n{error}")
            self.file_count.set("读取失败")
            self.file_note.set("文件尚未读取；可检查读取设置后重试")
            self._set_message("文件列表读取失败，请查看页面提示")
            logger.warning("File listing failed (%s)", "terminal" if compatibility else "sdcp")
        else:
            self._show_files(raw)
            self.file_note.set("支持预览、重命名与删除；开始打印请使用机器屏幕" if compatibility else "SDCP 文件列表")
            logger.info("File list rendered: %d entries, source=%s", len(self._file_entries), "terminal" if compatibility else "sdcp")
        self._update_file_actions()

    def _set_files_placeholder(self, text: str) -> None:
        self._reset_preview()
        self._preview_cache.clear()
        for item in self.file_tree.get_children():
            self.file_tree.delete(item)
        self._file_entries.clear()
        self.file_count.set("")
        self.file_empty_text.set(text)
        self.file_empty.place(relx=0.5, rely=0.55, anchor="center")

    def _configure_terminal(self) -> None:
        client = self.client
        if not client or not client.connected or not client.info:
            return
        host, board_id = client.printer_ip, client.info.mainboard_id
        try:
            profile = self.terminal_profiles.load(host, board_id) or {}
        except TerminalFilesError as exc:
            messagebox.showerror("读取设置", str(exc), parent=self.root)
            profile = {}
        window = tk.Toplevel(self.root)
        window.title("文件读取设置")
        window.resizable(False, False)
        window.transient(self.root)
        panel = ttk.Frame(window, padding=24)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="维护终端 · 文件管理", style="Title.TLabel").grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(panel, text=f"设备：{host}\n仅连接机器上已开启的维护终端。密码在本机加密保存。\n终端通信未加密，仅用于可信局域网。", style="Muted.TLabel").grid(row=1, column=0, columnspan=2, sticky="w", pady=(12, 16))
        port = tk.StringVar(value=str(profile.get("port", 2323)))
        username = tk.StringVar(value=profile.get("username", "root"))
        password = tk.StringVar(value=profile.get("password", ""))
        for row, label, variable in ((2, "端口", port), (3, "账号", username), (4, "密码", password)):
            ttk.Label(panel, text=label).grid(row=row, column=0, sticky="w", padx=(0, 16), pady=5)
            ttk.Entry(panel, textvariable=variable, show="•" if row == 4 else "", width=32).grid(row=row, column=1, sticky="ew", pady=5)

        def save() -> None:
            if client is not self.client or not client.connected:
                messagebox.showwarning("连接已变化", "请连接打印机后重新打开读取设置。", parent=window)
                return
            try:
                self.terminal_profiles.save(host, board_id, int(port.get()), username.get().strip(), password.get())
            except (ValueError, OSError, TerminalFilesError) as exc:
                messagebox.showerror("无法保存", str(exc), parent=window)
                return
            window.destroy()
            self._refresh_files()

        actions = ttk.Frame(panel)
        actions.grid(row=5, column=0, columnspan=2, sticky="e", pady=(16, 0))
        ttk.Button(actions, text="取消", command=window.destroy).pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="保存并读取", style="Accent.TButton", command=save).pack(side="left")
        window.grab_set()

    def _run_printer_action(self, method: str, success: str):
        def action() -> None:
            self._run_client_action(method, "action", success)
        return action

    def _run_client_action(self, method: str, event: str, success: str = "操作完成") -> None:
        client = self.client
        if not client or not client.connected:
            messagebox.showwarning("尚未连接", "请先连接打印机。")
            return
        self._set_message("正在与打印机通信…")

        def run() -> None:
            try:
                result = getattr(client, method)()
                self.events.put((event, result))
                self.events.put(("message", success))
            except Exception as exc:
                self.events.put(("message", f"操作失败：{exc}"))

        threading.Thread(target=run, name=f"printer-{method}", daemon=True).start()

    def _start_selected(self) -> None:
        selected = self.file_tree.selection()
        if not selected:
            messagebox.showinfo("选择文件", "请先在“打印机文件”页选择一个切片。")
            return
        if not self._selected_file_writable(selected[0]):
            return
        row = self.file_tree.item(selected[0], "values")
        filename = str(row[0])
        if not messagebox.askyesno("开始打印", f"开始打印 {filename}？"):
            return
        client = self.client
        if not client:
            messagebox.showwarning("尚未连接", "请先连接打印机。")
            return

        def run() -> None:
            try:
                client.start_print(filename)
                self.events.put(("message", f"已发送开始命令：{filename}"))
            except Exception as exc:
                self.events.put(("message", f"开始打印失败：{exc}"))

        threading.Thread(target=run, name="printer-start", daemon=True).start()

    def _stop_print(self) -> None:
        if not messagebox.askyesno("停止打印", "确定停止当前打印任务？"):
            return
        self._run_printer_action("stop_print", "已发送停止命令")()

    def _delete_selected(self) -> None:
        selected = self.file_tree.selection()
        if not selected:
            messagebox.showinfo("选择文件", "请先选择要删除的文件。")
            return
        entry = self._file_entries.get(selected[0])
        if isinstance(entry, dict) and entry.get("CanManage"):
            if messagebox.askyesno("删除切片", f"从打印机永久删除 {entry['Filename']}？\n该操作无法撤销。", default="no"):
                self._manage_terminal_file(entry)
            return
        if not self._selected_file_writable(selected[0]):
            return
        filename = str(self.file_tree.item(selected[0], "values")[0])
        if not messagebox.askyesno("删除文件", f"从打印机删除 {filename}？"):
            return
        client = self.client
        if not client:
            messagebox.showwarning("尚未连接", "请先连接打印机。")
            return

        def run() -> None:
            try:
                client.delete_file(filename)
                self.events.put(("message", f"已删除：{filename}"))
                self.events.put(("refresh_files", None))
            except Exception as exc:
                self.events.put(("message", f"删除失败：{exc}"))

        threading.Thread(target=run, name="printer-delete", daemon=True).start()

    def _selected_file_writable(self, item: str) -> bool:
        entry = self._file_entries.get(item)
        if not self._connected or self._files_request is not None or self._file_operation is not None or entry is None:
            return False
        if _entry_read_only(entry):
            self._set_message("维护终端列表仅供浏览；请在打印机屏幕上操作")
            return False
        return True

    def _rename_selected(self) -> None:
        selected = self.file_tree.selection()
        entry = self._file_entries.get(selected[0]) if selected else None
        if not isinstance(entry, dict) or not entry.get("CanManage"):
            return
        name = simpledialog.askstring("重命名切片", "输入新名称（保留 .goo 格式）：", initialvalue=entry["Filename"], parent=self.root)
        if name is None:
            return
        try:
            target = rename_target(entry["Path"], name)
        except TerminalFilesError as exc:
            messagebox.showerror("名称无效", str(exc), parent=self.root)
            return
        self._manage_terminal_file(entry, target.rsplit("/", 1)[-1])

    def _manage_terminal_file(self, entry: dict, new_name: str | None = None) -> None:
        client = self.client
        if (not client or not client.connected or not client.info or self._file_operation is not None
                or self._files_request is not None or not entry.get("CanManage")):
            return
        if not self._file_io_lock.acquire(blocking=False):
            self._set_message("切片正在传输，完成后再修改文件")
            return
        request = object()
        self._file_operation = request
        self._update_file_actions()
        self._set_message("正在检查设备状态并操作文件…")

        def run() -> None:
            error = None
            try:
                if client is not self.client or not client.connected or self.stop_worker.is_set():
                    raise TerminalFilesError("连接已变化，未执行文件操作")
                if not is_printer_idle(client.request_status(), client.info):
                    raise TerminalFilesError("打印机正在打印或传输，暂不能修改文件")
                profile = self.terminal_profiles.load(client.printer_ip, client.info.mainboard_id)
                if not profile:
                    raise TerminalFilesError("请先配置读取设置")
                if client is not self.client or not client.connected or self.stop_worker.is_set():
                    raise TerminalFilesError("连接已变化，未执行文件操作")
                change_terminal_file(client.printer_ip, profile, entry, new_name=new_name)
            except Exception as exc:
                error = str(exc)
            finally:
                self._file_io_lock.release()
            self.events.put(("file_changed", (client, request, error, new_name)))

        threading.Thread(target=run, name="file-change", daemon=True).start()

    def _on_file_selected(self, _event=None) -> None:
        self._update_file_actions()
        self._reset_preview()
        selected = self.file_tree.selection()
        entry = self._file_entries.get(selected[0]) if selected else None
        if entry is None:
            return
        self.preview_name.set(_entry_filename(entry))
        if not isinstance(entry, dict) or not entry.get("Path"):
            self.preview_note.set("此连接未提供预览读取路径")
            return
        if entry.get("Size") == 0:
            self.preview_note.set("文件大小为 0 B，没有可用缩略图")
            return
        self.preview_note.set("正在读取缩略图…")
        self._preview_after = self.root.after(200, lambda: self._request_preview(entry))

    def _reset_preview(self) -> None:
        self._preview_request = None
        if self._preview_after is not None:
            self.root.after_cancel(self._preview_after)
            self._preview_after = None
        self._preview_image = None
        self.preview_canvas.delete("all")
        self.preview_name.set("")
        self.preview_note.set("选择文件查看缩略图")

    def _request_preview(self, entry: dict) -> None:
        self._preview_after = None
        client = self.client
        if not client or not client.connected or not client.info:
            return
        key = (client.printer_ip, client.info.mainboard_id, entry["Path"], entry.get("FileToken"), entry.get("Size"))
        request = object()
        self._preview_request = request
        if key in self._preview_cache:
            self._preview_cache.move_to_end(key)
            self._finish_preview((client, request, key, self._preview_cache[key], None))
            return
        try:
            self._preview_queue.get_nowait()
        except queue.Empty:
            pass
        self._preview_queue.put_nowait((client, request, key, dict(entry)))

    def _preview_worker(self) -> None:
        while not self.stop_worker.is_set():
            try:
                client, request, key, entry = self._preview_queue.get(timeout=.5)
            except queue.Empty:
                continue
            if request is not self._preview_request or client is not self.client:
                continue
            image, error = None, None
            try:
                profile = self.terminal_profiles.load(key[0], key[1])
                if not profile:
                    raise TerminalFilesError("请在读取设置中配置维护终端以查看预览")
                image = decode_preview(read_preview_header(key[0], profile, entry))
            except Exception as exc:
                error = str(exc)
            self.events.put(("file_preview", (client, request, key, image, error)))

    def _finish_preview(self, value: tuple) -> None:
        client, request, key, image, error = value
        if client is not self.client or request is not self._preview_request or not self._connected:
            return
        if error:
            self.preview_note.set(str(error))
            return
        self._preview_cache[key] = image
        while len(self._preview_cache) > 16:
            self._preview_cache.popitem(last=False)
        self._preview_image = tk.PhotoImage(master=self.root, data=image, format="PPM")
        self.preview_canvas.delete("all")
        self.preview_canvas.create_image(145, 145, image=self._preview_image)
        self.preview_note.set("290 × 290 · 文件内嵌缩略图")
        logger.info("File preview rendered: 290x290")

    def _pick_upload(self) -> None:
        filename = filedialog.askopenfilename(
            title="选择切片文件",
            filetypes=(("ELEGOO 切片", "*.goo"), ("所有文件", "*.*")),
        )
        if filename:
            self._queue_file(Path(filename), automatic=False)

    def _queue_file(self, path: Path, automatic: bool, signature: str | None = None) -> None:
        try:
            path = path.expanduser().resolve(strict=True)
            if not path.is_file() or path.suffix.lower() != ".goo":
                raise ValueError("只支持 .goo 文件")
            stat = path.stat()
        except (OSError, ValueError) as exc:
            self._set_message(f"无法加入上传队列：{exc}")
            return
        key = signature or f"{path}|{stat.st_size}|{stat.st_mtime_ns}|{stat.st_ctime_ns}"
        if key in self._queued:
            return
        self._queued.add(key)
        self._ensure_local_row(path, stat.st_size, "等待打印机空闲")
        self.transfer_queue.put((path, automatic, key))

    def _on_candidate(self, candidate: GooCandidate) -> None:
        self.events.put(("candidate", candidate))

    def _transfer_worker(self) -> None:
        while not self.stop_worker.is_set():
            try:
                task = self.transfer_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task is None:
                return
            path, automatic, key = task
            try:
                if automatic and not self._auto_send_enabled:
                    self.events.put(("local_state", (path, "自动上传已关闭，文件保留在队列中")))
                    continue
                client = self.client
                while not self.stop_worker.is_set() and (not client or not client.connected):
                    if automatic and not self._auto_send_enabled:
                        self.events.put(("local_state", (path, "自动上传已关闭，文件保留在队列中")))
                        break
                    self.events.put(("local_state", (path, "等待打印机连接")))
                    self.stop_worker.wait(2.0)
                    client = self.client
                if automatic and not self._auto_send_enabled:
                    continue
                if self.stop_worker.is_set():
                    return
                assert client is not None
                while not self.stop_worker.is_set():
                    if automatic and not self._auto_send_enabled:
                        self.events.put(("local_state", (path, "自动上传已关闭，文件保留在队列中")))
                        break
                    try:
                        status = client.request_status()
                    except Exception as exc:
                        self.events.put(("local_state", (path, f"等待设备状态：{exc}")))
                        self.stop_worker.wait(3.0)
                        continue
                    if is_printer_idle(status, client.info):
                        break
                    self.events.put(("local_state", (path, "打印机忙，待空闲后上传")))
                    self.stop_worker.wait(4.0)
                if automatic and not self._auto_send_enabled:
                    continue
                if self.stop_worker.is_set():
                    return
                self.events.put(("local_state", (path, "正在上传")))
                with self._file_io_lock:
                    if not is_printer_idle(client.request_status(), client.info):
                        raise SDCPError("打印机状态已变化，请空闲后重试上传")
                    client.upload_file(path)
                self.events.put(("local_state", (path, "传输完成")))
                self.events.put(("refresh_files", None))
            except Exception as exc:
                logger.exception("File transfer failed for %s", path)
                self.events.put(("local_state", (path, f"上传失败：{exc}")))
            finally:
                self._queued.discard(key)
                self.transfer_queue.task_done()

    def _ensure_local_row(self, path: Path, size: int, state: str) -> None:
        key = str(path)
        self.local_empty.place_forget()
        iid = self._rows.get(key)
        values = (path.name, _format_size(size), state)
        if iid and self.local_tree.exists(iid):
            self.local_tree.item(iid, values=values)
            return
        iid = f"local-{len(self._rows) + 1}"
        self._rows[key] = iid
        self.local_tree.insert("", "end", iid=iid, values=values)

    def _update_local_state(self, path: Path, state: str) -> None:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        self._ensure_local_row(path, size, state)

    def _refresh_status(self) -> None:
        if self._connected and self.client and not self._status_refreshing:
            self._status_refreshing = True
            client = self.client

            def run() -> None:
                try:
                    client.request_status()
                except Exception as exc:
                    self.events.put(("message", f"状态读取失败：{exc}"))
                finally:
                    self.events.put(("refresh_done", None))

            threading.Thread(target=run, name="printer-status", daemon=True).start()
        self._next_status = self.root.after(5000, self._refresh_status)

    def _drain_events(self) -> None:
        while True:
            try:
                event, value = self.events.get_nowait()
            except queue.Empty:
                break
            if event == "connection":
                self._set_connected_ui(bool(value))
            elif event == "connected":
                info = value
                self._set_connected_ui(True)
                model = info.attributes.get("MachineName") or info.attributes.get("Name") or "ELEGOO 打印机"
                version = info.protocol_version or "SDCP"
                self.device_label.set(f"{model}  ·  {info.printer_ip}  ·  {version}")
                self._set_message("打印机已连接")
                self._refresh_files()
            elif event == "connect_error":
                self._set_connected_ui(False)
                self._set_message(str(value))
                messagebox.showerror("连接失败", str(value))
            elif event == "discovery_results":
                self._show_discovery_results(value)
            elif event == "discovery_error":
                self._discovery_running = False
                self._update_search_button()
                if self.discovery_window and self.discovery_window.winfo_exists():
                    self.discovery_status.set("搜索失败")
                self._set_message(f"局域网搜索失败：{value}")
                messagebox.showerror("搜索失败", str(value))
            elif event == "status":
                self._show_status(value)
            elif event == "files_result":
                self._finish_files(value)
            elif event == "file_preview":
                self._finish_preview(value)
            elif event == "file_changed":
                client, request, error, new_name = value
                if request is self._file_operation:
                    self._file_operation = None
                    self._update_file_actions()
                    if client is self.client and self._connected:
                        if error:
                            messagebox.showerror("文件操作未完成", error, parent=self.root)
                        else:
                            self._set_message("文件已重命名" if new_name is not None else "文件已删除")
                            logger.info("Terminal file %s completed", "rename" if new_name is not None else "delete")
                        self._refresh_files()
            elif event == "refresh_files":
                self._refresh_files()
            elif event == "candidate":
                candidate = value
                self._ensure_local_row(candidate.path, candidate.size, "发现稳定切片")
                self._set_message(f"发现切片：{candidate.path.name}")
                if self._auto_send_enabled:
                    self._queue_file(candidate.path, automatic=True,
                                     signature=f"{candidate.path}|{candidate.size}|{candidate.mtime_ns}|{candidate.ctime_ns}")
            elif event == "local_state":
                path, state = value
                self._update_local_state(path, state)
            elif event == "transfer":
                progress, label = value
                self.progress["value"] = max(0, min(100, int(progress * 100)))
                self.transfer_text.set(label)
            elif event == "action":
                pass
            elif event == "message":
                self._set_message(str(value))
            elif event == "refresh_done":
                self._status_refreshing = False
        self._next_event = self.root.after(120, self._drain_events)

    def _show_status(self, status: dict[str, Any]) -> None:
        self._latest_status = status
        activity = printer_activity(status, self.client.info if self.client else None)
        label = activity['label']
        info = status.get("PrintInfo") or {}
        name = info.get("Filename") or info.get("FileName") or ""
        progress = info.get("Progress", info.get("PrintProgress", ""))
        layer = info.get("CurrentLayer", info.get("Layer", ""))
        try:
            progress_value = max(0.0, min(100.0, float(progress)))
        except (TypeError, ValueError):
            progress_value = None
        self.job_progress_bar["value"] = progress_value or 0
        self.job_progress_text.set(f"打印进度  {progress_value:g}%" if progress_value is not None else "暂无进度")
        detail_parts = []
        if layer != "":
            detail_parts.append(f"层数 {layer}")
        self.status_line.set(f"设备状态：{label}")
        if name:
            self.job_name.set(str(name))
            self.job_detail.set("  ·  ".join([label, *detail_parts]))
        elif activity['idle']:
            self.job_name.set("当前没有打印任务")
            self.job_detail.set("设备空闲")
        else:
            self.job_name.set("打印机正在处理任务")
            self.job_detail.set("  ·  ".join(detail_parts) or "正在读取打印任务详情")
        with self.state_condition:
            self.state_condition.notify_all()

    def _show_files(self, raw: Any) -> None:
        for item in self.file_tree.get_children():
            self.file_tree.delete(item)
        self._file_entries.clear()
        count = 0
        for index, entry in enumerate(_flatten_file_entries(raw)):
            name = _entry_filename(entry)
            if not name:
                continue
            size = entry.get("Size", entry.get("FileSize", entry.get("usedSize", ""))) if isinstance(entry, dict) else ""
            detail = entry.get("Source") or entry.get("Date") or entry.get("Path", "") if isinstance(entry, dict) else ""
            if _entry_read_only(entry):
                detail = f"{detail} · 可管理" if entry.get("CanManage") else f"{detail} · 只读"
            if isinstance(size, (int, float)):
                size = _format_size(int(size))
            tag = "even" if count % 2 == 0 else "odd"
            self.file_tree.insert("", "end", iid=f"printer-{index}", values=(name, size, detail), tags=(tag,))
            self._file_entries[f"printer-{index}"] = entry
            count += 1
        self.file_tree.tag_configure("even", background=COLORS["surface"])
        self.file_tree.tag_configure("odd", background=COLORS["surface_alt"])
        self.file_count.set(f"{count} 个文件")
        if count:
            self.file_empty.place_forget()
        else:
            self.file_empty_text.set("此存储位置没有切片文件")
            self.file_empty.place(relx=0.5, rely=0.55, anchor="center")
        self._set_message("打印机文件列表已更新")
        self._update_file_actions()
        if count:
            first = self.file_tree.get_children()[0]
            self.file_tree.selection_set(first)

    def _set_message(self, text: str) -> None:
        self.message_var.set(text)

    def _close(self) -> None:
        if self._file_operation is not None:
            messagebox.showinfo("正在处理文件", "请等待文件操作完成后再关闭程序。", parent=self.root)
            return
        self._reset_preview()
        self._stop_watcher()
        self.stop_worker.set()
        self.transfer_queue.put(None)
        client, self.client = self.client, None
        if client:
            threading.Thread(target=client.disconnect, daemon=True).start()
        for after_id in (self._next_event, self._next_status):
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass
        self.root.destroy()


def _flatten_file_entries(raw: Any) -> list[Any]:
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        result: list[Any] = []
        for item in raw:
            result.extend(_flatten_file_entries(item))
        return result
    if isinstance(raw, dict):
        for key in ("FileList", "Files", "FileInfoList"):
            if key in raw:
                return _flatten_file_entries(raw[key])
        return [raw]
    return []


def _entry_filename(entry: Any) -> str:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return str(entry.get("Filename") or entry.get("FileName") or entry.get("Name") or entry.get("name") or "")
    return ""


def _entry_read_only(entry: Any) -> bool:
    return isinstance(entry, dict) and bool(entry.get("ReadOnly"))


def _format_size(size: int) -> str:
    value = float(size)
    units = ("B", "KB", "MB", "GB")
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="层序 · LayerDock")
    parser.add_argument("--connect", action="store_true", help="启动后连接已保存的打印机")
    parser.add_argument("--page", choices=("device", "files", "automation"), default="device")
    args = parser.parse_args()
    log_directory = app_data_dir()
    log_directory.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[RotatingFileHandler(log_directory / "marsdesk.log", maxBytes=512_000, backupCount=2, encoding="utf-8")])
    logger.info("Mars Desk started")
    root = tk.Tk()
    app = MarsDeskApp(root)
    app._show_page(args.page)
    if args.connect:
        root.after(300, app._connect)
    root.mainloop()
