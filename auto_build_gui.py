import json
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import auto_build as ab
import server_ctl as sc
import toolchains as tcs

LANGUAGE_CHOICES = ["auto", "c", "c++", "cmake", "python", "typescript", "javascript", "rust", "go", "java", "gradle", "kotlin", "csharp", "shell", "sql"]

UI_STATE_FILE = ".autobuild_ui.json"

THEME = {
    "bg": "#080c14",
    "panel": "#101726",
    "panel_alt": "#182235",
    "border": "#23304a",
    "text": "#f1f5f9",
    "muted": "#94a3b8",
    "accent": "#38bdf8",
    "accent_dark": "#0284c7",
    "ok": "#10b981",
    "warn": "#f59e0b",
    "err": "#f43f5e",
    "editor": "#060911",
}

PHASE_COLORS = {
    "idle": ("#182235", "#94a3b8"),
    "starting": ("#1e293b", "#38bdf8"),
    "prefill": ("#1e293b", "#a78bfa"),
    "thinking": ("#2e1f47", "#c084fc"),
    "coding": ("#0c2d48", "#38bdf8"),
    "compiling": ("#2d2109", "#fbbf24"),
    "ok": ("#062e24", "#34d399"),
    "error": ("#3b0d19", "#fb7185"),
}


class AutoBuildGUI(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Extensa Overnight Builder — Studio v2")
        self.geometry("1340x900")
        self.minsize(1040, 700)

        self.events: queue.Queue = queue.Queue()
        self.abort_ctrl = ab.AbortController()
        self.worker: threading.Thread | None = None
        self.busy = False
        self.tasks: list[dict] = []
        self.current_goal: str = ""
        self._run_t0: float = 0.0
        self._phase_t0: float = 0.0
        self._phase: str = ""
        self._base_status: str = "Idle"
        self._last_chars: int = 0
        self._last_stream_el: float = 0.0
        self._last_tok: str | int = "--"

        self._apply_theme()
        self._build_ui()
        self._bind_shortcuts()
        self._load_ui_state()
        self._reload_workspace()
        self.after(90, self._poll_events)
        self.after(450, self._check_server_on_startup)

    def _apply_theme(self) -> None:
        self.configure(bg=THEME["bg"])
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=THEME["bg"], foreground=THEME["text"], font=("Segoe UI", 9))
        style.configure("TFrame", background=THEME["bg"])
        style.configure("Card.TFrame", background=THEME["panel"])
        style.configure("TLabelframe", background=THEME["panel"], foreground=THEME["accent"], bordercolor=THEME["border"], relief="solid", borderwidth=1)
        style.configure("TLabelframe.Label", background=THEME["panel"], foreground=THEME["accent"], font=("Segoe UI Semibold", 9))
        style.configure("TLabel", background=THEME["panel"], foreground=THEME["text"])
        style.configure("Title.TLabel", background=THEME["bg"], foreground=THEME["text"], font=("Segoe UI Semibold", 15))
        style.configure("Subtitle.TLabel", background=THEME["bg"], foreground=THEME["muted"], font=("Segoe UI", 9))
        style.configure("Badge.TLabel", background=THEME["panel_alt"], foreground=THEME["accent"], padding=(10, 4), font=("Consolas", 9))
        style.configure("Phase.TLabel", background=THEME["panel_alt"], foreground=THEME["muted"], padding=(10, 4), font=("Segoe UI Semibold", 8))
        style.configure("Muted.TLabel", background=THEME["bg"], foreground=THEME["muted"], font=("Segoe UI", 9))
        style.configure("CardMuted.TLabel", background=THEME["panel"], foreground=THEME["muted"], font=("Segoe UI", 8))
        style.configure("Status.TLabel", background=THEME["bg"], foreground=THEME["text"], font=("Segoe UI Semibold", 9))

        style.configure("TEntry", fieldbackground=THEME["editor"], foreground=THEME["text"], insertcolor=THEME["accent"], bordercolor=THEME["border"], padding=(6, 4))
        style.configure("TSpinbox", fieldbackground=THEME["editor"], foreground=THEME["text"], arrowcolor=THEME["text"], bordercolor=THEME["border"], padding=(4, 3))
        style.configure("TCombobox", fieldbackground=THEME["editor"], foreground=THEME["text"], arrowcolor=THEME["text"], bordercolor=THEME["border"], padding=(6, 3))

        style.configure("TButton", background=THEME["panel_alt"], foreground=THEME["text"], bordercolor=THEME["border"], relief="flat", padding=(11, 5), font=("Segoe UI", 9))
        style.map("TButton", background=[("active", "#263552"), ("disabled", THEME["bg"])], foreground=[("disabled", THEME["muted"])])

        style.configure("Primary.TButton", background=THEME["accent_dark"], foreground="#ffffff", bordercolor=THEME["accent"], relief="flat", padding=(14, 5), font=("Segoe UI Semibold", 9))
        style.map("Primary.TButton", background=[("active", "#0ea5e9"), ("disabled", THEME["border"])])

        style.configure("Stop.TButton", background="#be123c", foreground="#ffffff", bordercolor=THEME["err"], relief="flat", padding=(12, 5), font=("Segoe UI Semibold", 9))
        style.map("Stop.TButton", background=[("active", THEME["err"]), ("disabled", THEME["border"])])

        style.configure("TCheckbutton", background=THEME["panel"], foreground=THEME["text"], font=("Segoe UI", 9))
        style.map("TCheckbutton", background=[("active", THEME["panel"])])
        style.configure("Horizontal.TProgressbar", troughcolor=THEME["editor"], background=THEME["accent"], bordercolor=THEME["border"], thickness=6)
        style.configure("TNotebook", background=THEME["panel"], bordercolor=THEME["border"], tabmargins=(4, 4, 0, 0))
        style.configure("TNotebook.Tab", background=THEME["panel_alt"], foreground=THEME["muted"], padding=(14, 6), font=("Segoe UI Semibold", 9))
        style.map("TNotebook.Tab", background=[("selected", THEME["editor"])], foreground=[("selected", THEME["accent"])])

        style.configure("Treeview", background=THEME["editor"], fieldbackground=THEME["editor"], foreground=THEME["text"], bordercolor=THEME["border"], rowheight=28, font=("Segoe UI", 9))
        style.configure("Treeview.Heading", background=THEME["panel_alt"], foreground=THEME["accent"], bordercolor=THEME["border"], font=("Segoe UI Semibold", 9), padding=(6, 4))
        style.map("Treeview", background=[("selected", "#1e3a8a")], foreground=[("selected", "#ffffff")])

    def _build_ui(self) -> None:
        top_bar = ttk.Frame(self, padding=(14, 10, 14, 6))
        top_bar.pack(fill="x")
        title_box = ttk.Frame(top_bar)
        title_box.pack(side="left")
        ttk.Label(title_box, text="Extensa Studio", style="Title.TLabel").pack(side="left")
        ttk.Label(title_box, text="  ·  Autonomous Zero-Intervention Builder", style="Subtitle.TLabel").pack(side="left", pady=(4, 0))
        self.telemetry_badge = ttk.Label(top_bar, text="0 chars | 0.0s | tok: --", style="Badge.TLabel")
        self.telemetry_badge.pack(side="right")
        self.phase_badge = ttk.Label(top_bar, text="IDLE", style="Phase.TLabel")
        self.phase_badge.pack(side="right", padx=(0, 8))

        cfg = ttk.LabelFrame(self, text="Endpoint, Output & Budget", padding=10)
        cfg.pack(fill="x", padx=14, pady=(0, 8))

        ttk.Label(cfg, text="API URL:").grid(row=0, column=0, sticky="w")
        self.url_var = tk.StringVar(value=ab.API_URL)
        ttk.Entry(cfg, textvariable=self.url_var, width=28).grid(row=0, column=1, padx=(4, 10), sticky="ew")

        ttk.Label(cfg, text="Model:").grid(row=0, column=2, sticky="w")
        self.model_var = tk.StringVar(value=ab.MODEL)
        ttk.Entry(cfg, textvariable=self.model_var, width=16).grid(row=0, column=3, padx=(4, 10), sticky="ew")

        ttk.Label(cfg, text="Effort:").grid(row=0, column=4, sticky="w")
        self.effort_var = tk.StringVar(value="default")
        ttk.Combobox(cfg, textvariable=self.effort_var, values=["default", "none", "low", "medium", "high"], state="readonly", width=9).grid(row=0, column=5, padx=(4, 10))

        ttk.Label(cfg, text="Max Tasks:").grid(row=0, column=6, sticky="w")
        self.max_tasks_var = tk.IntVar(value=12)
        ttk.Spinbox(cfg, from_=1, to=40, textvariable=self.max_tasks_var, width=5).grid(row=0, column=7, padx=(4, 10))

        ttk.Label(cfg, text="Base Tokens:").grid(row=0, column=8, sticky="w")
        self.max_tokens_var = tk.IntVar(value=4096)
        ttk.Spinbox(cfg, from_=512, to=32768, increment=512, textvariable=self.max_tokens_var, width=6).grid(row=0, column=9, padx=(4, 10))

        ttk.Label(cfg, text="Repairs:").grid(row=0, column=10, sticky="w")
        self.max_repairs_var = tk.IntVar(value=ab.MAX_REPAIR_PASSES)
        ttk.Spinbox(cfg, from_=0, to=50, textvariable=self.max_repairs_var, width=4).grid(row=0, column=11, padx=(4, 0))

        ttk.Label(cfg, text="Output Dir:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.out_dir_var = tk.StringVar(value=os.path.abspath(ab.DEFAULT_OUTPUT_DIR))
        ttk.Entry(cfg, textvariable=self.out_dir_var).grid(row=1, column=1, columnspan=7, padx=(4, 6), pady=(8, 0), sticky="ew")
        ttk.Button(cfg, text="Browse...", command=self._choose_output_dir).grid(row=1, column=8, pady=(8, 0))
        ttk.Button(cfg, text="Load Dir", command=self._reload_workspace).grid(row=1, column=9, padx=(6, 0), pady=(8, 0))
        ttk.Button(cfg, text="Open Dir", command=self._open_output_dir).grid(row=1, column=10, columnspan=2, padx=(6, 0), pady=(8, 0))

        ttk.Label(cfg, text="Language:").grid(row=2, column=0, sticky="w", pady=(8, 0))
        self.lang_var = tk.StringVar(value="auto")
        ttk.Combobox(cfg, textvariable=self.lang_var, values=LANGUAGE_CHOICES, width=12).grid(row=2, column=1, padx=(4, 10), pady=(8, 0), sticky="w")
        ttk.Label(cfg, text="Build cmd:").grid(row=2, column=2, sticky="w", pady=(8, 0))
        self.build_cmd_var = tk.StringVar()
        ttk.Entry(cfg, textvariable=self.build_cmd_var).grid(row=2, column=3, columnspan=5, padx=(4, 10), pady=(8, 0), sticky="ew")
        ttk.Label(cfg, text="Server start:").grid(row=2, column=8, sticky="w", pady=(8, 0))
        self.server_start_var = tk.StringVar()
        ttk.Entry(cfg, textvariable=self.server_start_var, width=14).grid(row=2, column=9, columnspan=2, padx=(4, 6), pady=(8, 0), sticky="ew")
        self.start_llm_btn = ttk.Button(cfg, text="Start LLM", width=10, command=lambda: self._prompt_server_launch_dialog(on_ready=None))
        self.start_llm_btn.grid(row=2, column=11, pady=(8, 0), sticky="e")
        self.toolchain_var = tk.StringVar(value="toolchain: (not detected)")
        ttk.Label(cfg, textvariable=self.toolchain_var, style="Muted.TLabel").grid(row=3, column=0, columnspan=12, sticky="w", pady=(6, 0))

        goal_card = ttk.LabelFrame(self, text="Project Goal / Spec", padding=10)
        goal_card.pack(fill="x", padx=14, pady=(0, 8))
        self.prompt_text = self._make_editor(goal_card, height=4)
        self.prompt_text.pack(fill="x")

        btns = ttk.Frame(goal_card)
        btns.pack(fill="x", pady=(8, 0))
        ttk.Button(btns, text="Load Spec", command=self._load_spec).pack(side="left")
        self.contract_btn = ttk.Button(btns, text="Rebuild Contract", command=self._start_contract)
        self.contract_btn.pack(side="left", padx=(6, 0))
        self.plan_btn = ttk.Button(btns, text="Plan Tasks", command=self._start_plan)
        self.plan_btn.pack(side="left", padx=6)
        self.run_btn = ttk.Button(btns, text="Start / Resume", style="Primary.TButton", command=lambda: self._start_build(force_continue=False))
        self.run_btn.pack(side="left")
        self.force_btn = ttk.Button(btns, text="Force Continue", command=lambda: self._start_build(force_continue=True))
        self.force_btn.pack(side="left", padx=6)
        self.stop_btn = ttk.Button(btns, text="Stop Now", style="Stop.TButton", command=self._abort_now, state="disabled")
        self.stop_btn.pack(side="left")
        self.repair_btn = ttk.Button(btns, text="Auto-Repair", command=self._start_auto_repair)
        self.repair_btn.pack(side="right")
        ttk.Button(btns, text="Build Check", command=self._start_syntax_check).pack(side="right", padx=(0, 6))
        ttk.Button(btns, text="Export Log", command=self._export_log).pack(side="right", padx=(0, 6))

        opts = ttk.Frame(goal_card)
        opts.pack(fill="x", pady=(6, 0))
        self.show_thoughts_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Show AI thoughts", variable=self.show_thoughts_var).pack(side="left")
        self.clear_thoughts_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Clear per file", variable=self.clear_thoughts_var).pack(side="left", padx=(12, 0))
        self.halt_on_fail_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Strict coherence (stop on failure)", variable=self.halt_on_fail_var).pack(side="left", padx=(12, 0))
        self.auto_repair_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Auto-repair compile errors", variable=self.auto_repair_var).pack(side="left", padx=(12, 0))
        self.auto_restart_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Auto-restart on OOM", variable=self.auto_restart_var).pack(side="left", padx=(12, 0))
        self.autonomous_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Fix until built (autonomous)", variable=self.autonomous_var).pack(side="left", padx=(12, 0))
        ttk.Label(opts, text="Tokens escalate only on finish=length (never on OOM)", style="Muted.TLabel").pack(side="right")

        prog = ttk.Frame(self, padding=(14, 0, 14, 8))
        prog.pack(fill="x")
        self.status_var = tk.StringVar(value="Idle")
        ttk.Label(prog, textvariable=self.status_var, style="Status.TLabel").pack(anchor="w")
        self.progress = ttk.Progressbar(prog, mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(4, 0))

        split = ttk.PanedWindow(self, orient="vertical")
        split.pack(fill="both", expand=True, padx=14, pady=(0, 14))

        q_card = ttk.LabelFrame(split, text="Task Queue & Inspector", padding=8)
        q_bar = ttk.Frame(q_card)
        q_bar.pack(fill="x", pady=(0, 6))
        self.filter_var = tk.StringVar(value="")
        ttk.Label(q_bar, text="Filter:").pack(side="left")
        f_entry = ttk.Entry(q_bar, textvariable=self.filter_var, width=24)
        f_entry.pack(side="left", padx=6)
        f_entry.bind("<KeyRelease>", lambda _e: self._refresh_tree())

        ttk.Button(q_bar, text="Refresh", command=self._reload_workspace).pack(side="left", padx=2)
        ttk.Button(q_bar, text="Reset Selected", command=self._reset_selected).pack(side="left", padx=2)
        ttk.Button(q_bar, text="Retry Failed", command=self._retry_failed).pack(side="left", padx=2)
        ttk.Button(q_bar, text="Sync From Disk", command=self._sync_from_disk).pack(side="left", padx=2)
        ttk.Button(q_bar, text="Up", command=lambda: self._move_selected(-1)).pack(side="left", padx=(10, 2))
        ttk.Button(q_bar, text="Down", command=lambda: self._move_selected(1)).pack(side="left", padx=2)
        self.queue_summary_var = tk.StringVar(value="0 / 0 done")
        ttk.Label(q_bar, textvariable=self.queue_summary_var).pack(side="right")

        q_split = ttk.PanedWindow(q_card, orient="horizontal")
        q_split.pack(fill="both", expand=True)

        tree_wrap = ttk.Frame(q_split)
        cols = ("status", "path", "disk", "ctx")
        self.tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=8, selectmode="browse")
        self.tree.heading("status", text="Status")
        self.tree.heading("path", text="File")
        self.tree.heading("disk", text="On disk")
        self.tree.heading("ctx", text="Context")
        self.tree.column("status", width=85, minwidth=70, anchor="center", stretch=False)
        self.tree.column("path", width=240, minwidth=140, stretch=True)
        self.tree.column("disk", width=80, minwidth=60, anchor="e", stretch=False)
        self.tree.column("ctx", width=240, minwidth=140, stretch=True)
        self.tree.tag_configure("done", foreground=THEME["ok"])
        self.tree.tag_configure("failed", foreground=THEME["err"])
        self.tree.tag_configure("pending", foreground=THEME["text"])
        self.tree.tag_configure("building", foreground=THEME["warn"])
        self.tree.bind("<<TreeviewSelect>>", self._on_task_select)

        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        q_split.add(tree_wrap, weight=3)

        inspector = ttk.Frame(q_split, padding=(10, 0, 0, 0))
        ttk.Label(inspector, text="Task Prompt:").pack(anchor="w")
        self.inspector_prompt = self._make_editor(inspector, height=3)
        self.inspector_prompt.pack(fill="x", pady=(2, 6))
        ttk.Label(inspector, text="Context Files (comma-separated):").pack(anchor="w")
        self.inspector_ctx_var = tk.StringVar()
        ttk.Entry(inspector, textvariable=self.inspector_ctx_var).pack(fill="x", pady=(2, 6))
        ttk.Button(inspector, text="Save Task Edit", command=self._save_task_edit).pack(anchor="w")
        q_split.add(inspector, weight=2)
        split.add(q_card, weight=1)

        self.notebook = ttk.Notebook(split)

        log_tab = ttk.Frame(self.notebook, padding=8)
        self.log_text = self._make_editor(log_tab, readonly=True)
        self.log_text.pack(fill="both", expand=True)
        self.notebook.add(log_tab, text="Live Stream & Log")

        thought_tab = ttk.Frame(self.notebook, padding=8)
        t_bar = ttk.Frame(thought_tab)
        t_bar.pack(fill="x", pady=(0, 6))
        ttk.Button(t_bar, text="Clear Thoughts", command=self._clear_thoughts).pack(side="left")
        self.thought_text = self._make_editor(thought_tab, readonly=True)
        self.thought_text.pack(fill="both", expand=True)
        self.notebook.add(thought_tab, text="AI Thoughts")

        contract_tab = ttk.Frame(self.notebook, padding=8)
        c_bar = ttk.Frame(contract_tab)
        c_bar.pack(fill="x", pady=(0, 6))
        ttk.Button(c_bar, text="Reload", command=self._load_contract_editor).pack(side="left")
        ttk.Button(c_bar, text="Save Contract", style="Primary.TButton", command=self._save_contract_editor).pack(side="left", padx=6)
        self.contract_text = self._make_editor(contract_tab)
        self.contract_text.pack(fill="both", expand=True)
        self.notebook.add(contract_tab, text="BUILD_CONTRACT.md")

        err_tab = ttk.Frame(self.notebook, padding=8)
        e_bar = ttk.Frame(err_tab)
        e_bar.pack(fill="x", pady=(0, 6))
        ttk.Button(e_bar, text="Reload Errors", command=self._load_errors_editor).pack(side="left")
        ttk.Label(e_bar, text="Generated automatically if build/repair stops with unresolved issues.", style="CardMuted.TLabel").pack(side="left", padx=10)
        self.errors_text = self._make_editor(err_tab, readonly=True)
        self.errors_text.pack(fill="both", expand=True)
        self.notebook.add(err_tab, text="BUILD_ERRORS.md")

        split.add(self.notebook, weight=2)

    def _make_editor(self, parent, height: int = 12, readonly: bool = False) -> tk.Text:
        return tk.Text(
            parent,
            height=height,
            wrap="word",
            state="disabled" if readonly else "normal",
            bg=THEME["editor"],
            fg=THEME["text"],
            insertbackground=THEME["accent"],
            relief="flat",
            padx=8,
            pady=6,
            font=("Consolas", 10),
        )

    def _bind_shortcuts(self) -> None:
        self.bind("<Control-s>", lambda _e: self._save_contract_editor())
        self.bind("<Escape>", lambda _e: self._abort_now())

    def _out_dir(self) -> str:
        return self.out_dir_var.get().strip() or os.path.abspath(ab.DEFAULT_OUTPUT_DIR)

    def _choose_output_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self._out_dir(), title="Select Output Directory")
        if chosen:
            self.out_dir_var.set(os.path.abspath(chosen))
            self._reload_workspace()

    def _open_output_dir(self) -> None:
        d = self._out_dir()
        os.makedirs(d, exist_ok=True)
        os.startfile(d)

    def _load_ui_state(self) -> None:
        if not os.path.exists(UI_STATE_FILE):
            return
        try:
            with open(UI_STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
            if st.get("api_url"):
                self.url_var.set(st["api_url"])
            if st.get("model"):
                self.model_var.set(st["model"])
            if st.get("effort") in ("default", "none", "low", "medium", "high"):
                self.effort_var.set(st["effort"])
            if st.get("max_tasks"):
                self.max_tasks_var.set(int(st["max_tasks"]))
            if st.get("max_tokens"):
                self.max_tokens_var.set(int(st["max_tokens"]))
            if "max_repairs" in st:
                self.max_repairs_var.set(int(st["max_repairs"]))
            if st.get("output_dir"):
                self.out_dir_var.set(st["output_dir"])
            self.show_thoughts_var.set(bool(st.get("show_thoughts", True)))
            self.clear_thoughts_var.set(bool(st.get("clear_thoughts", True)))
            self.halt_on_fail_var.set(bool(st.get("halt_on_fail", True)))
            self.auto_repair_var.set(bool(st.get("auto_repair", True)))
            self.auto_restart_var.set(bool(st.get("auto_restart", True)))
            self.autonomous_var.set(bool(st.get("autonomous", True)))
            self.lang_var.set(st.get("language", "auto") or "auto")
            self.build_cmd_var.set(st.get("build_cmd", ""))
            self.server_start_var.set(st.get("server_start", ""))
        except Exception:
            pass

    def _save_ui_state(self) -> None:
        try:
            with open(UI_STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "api_url": self.url_var.get().strip(),
                        "model": self.model_var.get().strip(),
                        "effort": self.effort_var.get(),
                        "max_tasks": int(self.max_tasks_var.get()),
                        "max_tokens": int(self.max_tokens_var.get()),
                        "max_repairs": int(self.max_repairs_var.get()),
                        "output_dir": self._out_dir(),
                        "show_thoughts": self.show_thoughts_var.get(),
                        "clear_thoughts": self.clear_thoughts_var.get(),
                        "halt_on_fail": self.halt_on_fail_var.get(),
                        "auto_repair": self.auto_repair_var.get(),
                        "auto_restart": self.auto_restart_var.get(),
                        "autonomous": self.autonomous_var.get(),
                        "language": self.lang_var.get(),
                        "build_cmd": self.build_cmd_var.get().strip(),
                        "server_start": self.server_start_var.get().strip(),
                    },
                    f,
                    indent=2,
                )
        except Exception:
            pass

    def _reload_workspace(self) -> None:
        out = self._out_dir()
        goal, tasks = ab.load_plan(out)
        if self.busy:
            return
        ab.reconcile_tasks(os.path.abspath(out), tasks)   # never show "done" for files that are gone
        self.current_goal = goal
        self.tasks = tasks
        self._detect_toolchain(out, goal)
        if goal and not self.prompt_text.get("1.0", "end").strip():
            self.prompt_text.delete("1.0", "end")
            self.prompt_text.insert("1.0", goal)
        self._refresh_tree()
        self._load_contract_editor()
        self._load_errors_editor()
        self._append_log(f"Workspace loaded: {out} ({len(tasks)} tasks)")

    def _load_spec(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("Text / Markdown", "*.md *.txt"), ("All files", "*.*")])
        if not path:
            return
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            self.prompt_text.delete("1.0", "end")
            self.prompt_text.insert("1.0", f.read())

    def _load_contract_editor(self) -> None:
        paths = ab.project_paths(self._out_dir())
        self.contract_text.delete("1.0", "end")
        if os.path.exists(paths["contract"]):
            with open(paths["contract"], "r", encoding="utf-8", errors="replace") as f:
                self.contract_text.insert("1.0", f.read())

    def _load_errors_editor(self) -> None:
        err_path = os.path.join(self._out_dir(), ab.BUILD_ERRORS_FILENAME)
        self.errors_text.configure(state="normal")
        self.errors_text.delete("1.0", "end")
        if os.path.isfile(err_path):
            with open(err_path, "r", encoding="utf-8", errors="replace") as f:
                self.errors_text.insert("1.0", f.read())
        else:
            self.errors_text.insert("1.0", "No BUILD_ERRORS.md in workspace (last build clean or not yet run).")
        self.errors_text.configure(state="disabled")

    def _save_contract_editor(self) -> None:
        content = self.contract_text.get("1.0", "end").strip()
        if not content:
            return
        ab.save_contract(self.current_goal or content[:200], content, output_dir=self._out_dir())
        self._append_log(f"Saved {ab.CONTRACT_FILENAME} in {self._out_dir()}")

    def _export_log(self) -> None:
        dest = filedialog.asksaveasfilename(defaultextension=".log", filetypes=[("Log", "*.log *.txt")])
        if not dest:
            return
        with open(dest, "w", encoding="utf-8") as f:
            f.write(self.log_text.get("1.0", "end"))

    def _refresh_tree(self) -> None:
        q = self.filter_var.get().strip().lower()
        for row in self.tree.get_children():
            self.tree.delete(row)
        done = 0
        for t in self.tasks:
            st = t.get("status", "pending")
            if st == "done":
                done += 1
            path = t.get("path", "")
            ctx = ", ".join(t.get("context_files", []))
            if q and q not in path.lower() and q not in st.lower() and q not in ctx.lower():
                continue
            tag = st if st in ("done", "failed", "building") else "pending"
            fp = os.path.join(self._out_dir(), path)
            disk = f"{os.path.getsize(fp):,} B" if os.path.isfile(fp) else "-"
            label = st + (f" (+{t['repairs']}fix)" if t.get("repairs") else "")
            self.tree.insert("", "end", values=(label, path, disk, ctx), tags=(tag,))
        total = len(self.tasks)
        self.progress["value"] = (done / total * 100) if total else 0
        self.queue_summary_var.set(f"{done} / {total} done")

        children = self.tree.get_children()
        if children and not self.tree.selection():
            self.tree.selection_set(children[0])
            self._on_task_select()

    def _selected_idx(self) -> int | None:
        sel = self.tree.selection()
        if not sel:
            return None
        vals = self.tree.item(sel[0], "values")
        if not vals:
            return None
        target = vals[1]
        for i, t in enumerate(self.tasks):
            if t.get("path") == target:
                return i
        return None

    def _on_task_select(self, _e=None) -> None:
        idx = self._selected_idx()
        if idx is None:
            return
        t = self.tasks[idx]
        self.inspector_prompt.delete("1.0", "end")
        self.inspector_prompt.insert("1.0", t.get("prompt", ""))
        self.inspector_ctx_var.set(", ".join(t.get("context_files", [])))

    def _save_task_edit(self) -> None:
        if self.busy:
            return
        idx = self._selected_idx()
        if idx is None:
            return
        self.tasks[idx]["prompt"] = self.inspector_prompt.get("1.0", "end").strip()
        ctx = [c.strip() for c in self.inspector_ctx_var.get().split(",") if c.strip()]
        self.tasks[idx]["context_files"] = ctx
        ab.save_plan(self.current_goal, self.tasks, output_dir=self._out_dir())
        self._refresh_tree()
        self._append_log(f"Updated task {self.tasks[idx]['path']}")

    def _reset_selected(self) -> None:
        if self.busy:
            return
        idx = self._selected_idx()
        if idx is None:
            return
        self.tasks[idx]["status"] = "pending"
        ab.save_plan(self.current_goal, self.tasks, output_dir=self._out_dir())
        self._refresh_tree()

    def _retry_failed(self) -> None:
        if self.busy:
            return
        changed = 0
        for t in self.tasks:
            if t.get("status") == "failed":
                t["status"] = "pending"
                changed += 1
        if changed:
            ab.save_plan(self.current_goal, self.tasks, output_dir=self._out_dir())
            self._refresh_tree()
            self._append_log(f"Reset {changed} failed task(s) to pending.")

    def _move_selected(self, delta: int) -> None:
        if self.busy:
            return
        idx = self._selected_idx()
        if idx is None:
            return
        ni = idx + delta
        if 0 <= ni < len(self.tasks):
            self.tasks[idx], self.tasks[ni] = self.tasks[ni], self.tasks[idx]
            ab.save_plan(self.current_goal, self.tasks, output_dir=self._out_dir())
            self._refresh_tree()

    def _append_log(self, msg: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", msg + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_thoughts(self) -> None:
        self.thought_text.configure(state="normal")
        self.thought_text.delete("1.0", "end")
        self.thought_text.configure(state="disabled")

    def _append_thought(self, piece: str) -> None:
        if not self.show_thoughts_var.get():
            return
        self.thought_text.configure(state="normal")
        self.thought_text.insert("end", piece)
        self.thought_text.see("end")
        self.thought_text.configure(state="disabled")

    def _snapshot_cfg(self) -> "ab.BuildConfig":
        """Immutable per-run config built from the widgets. NO module globals are touched."""
        self._save_ui_state()
        lang = self.lang_var.get().strip()
        autonomous = bool(self.autonomous_var.get())
        max_repairs = int(self.max_repairs_var.get())
        if autonomous:
            max_repairs = max(25, max_repairs)
        return ab.BuildConfig(
            output_dir=self._out_dir(),
            api_url=self.url_var.get().strip() or ab.API_URL,
            model=self.model_var.get().strip() or ab.MODEL,
            reasoning_effort=self.effort_var.get() or "default",
            max_tasks=int(self.max_tasks_var.get()),
            max_tokens=int(self.max_tokens_var.get()),
            max_repairs=max_repairs,
            language="" if lang in ("", "auto") else lang,
            build_cmd=self.build_cmd_var.get().strip(),
            auto_repair=True if autonomous else bool(self.auto_repair_var.get()),
            halt_on_failure=False if autonomous else bool(self.halt_on_fail_var.get()),
            auto_restart=bool(self.auto_restart_var.get()),
            server_start=self.server_start_var.get().strip(),
        )

    def _make_ctx(self, cfg: "ab.BuildConfig") -> "ab.RunContext":
        ev = self.events
        cb = ab.Callbacks(
            log=lambda m: ev.put(("log", m)),
            status=lambda m: ev.put(("status", m)),
            thought=lambda t: ev.put(("thought", t)),
            chunk=lambda chars, el, tok: ev.put(("telemetry", (chars, el, tok))),
            retry=lambda att, tot, old, new: ev.put(("telemetry", (0, 0.0, new))),
            tasks=lambda snap: ev.put(("plan_done", snap)),
            toolchain=lambda name, banner: ev.put(("toolchain", banner)),
            new_file=lambda label: ev.put(("new_file", label)),
            phase=lambda p: ev.put(("phase", p)),
        )
        return ab.RunContext(cfg, abort=self.abort_ctrl, cb=cb)

    def _detect_toolchain(self, out: str, goal: str = "") -> None:
        try:
            lang = self.lang_var.get().strip()
            name = tcs.detect_toolchain(os.path.abspath(out), override=None if lang in ("", "auto") else lang, goal=goal or self.current_goal)
            self.toolchain_var.set("toolchain: " + tcs.toolchain_banner(os.path.abspath(out), name, self.build_cmd_var.get().strip()))
        except Exception:
            pass

    def _set_phase_badge(self, phase: str) -> None:
        key = (phase or "idle").lower()
        bg, fg = PHASE_COLORS.get(key, PHASE_COLORS["idle"])
        style = ttk.Style(self)
        style.configure("Phase.TLabel", background=bg, foreground=fg)
        self.phase_badge.configure(text=key.upper())

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.contract_btn, self.plan_btn, self.run_btn, self.force_btn, self.repair_btn):
            b.configure(state=state)
        self.stop_btn.configure(state="normal" if busy else "disabled")
        if busy:
            now = time.time()
            self._run_t0 = now
            self._phase_t0 = now
            self._phase = "starting"
            self._last_chars = 0
            self._last_stream_el = 0.0
            self._set_phase_badge("starting")
            self.after(250, self._heartbeat)
        else:
            self._phase = ""
            self._set_phase_badge("idle")

    def _heartbeat(self) -> None:
        if not self.busy:
            return
        now = time.time()
        run_el = now - self._run_t0
        ph_el = now - self._phase_t0
        mins, secs = divmod(int(run_el), 60)
        run_str = f"{mins:02d}m{secs:02d}s" if mins else f"{secs:02d}s"
        rate = f" ({self._last_chars / self._last_stream_el:.0f} ch/s)" if self._last_stream_el >= 0.5 and self._last_chars > 0 else ""
        ph_label = self._phase or "working"
        self.telemetry_badge.configure(
            text=f"{ph_label} | {self._last_chars:,} chars | {ph_el:.1f}s{rate} | tok: {self._last_tok} | run {run_str}"
        )
        if self._base_status and ph_label:
            self.status_var.set(f"{self._base_status} — {ph_label} ({ph_el:.0f}s)")
        self.after(250, self._heartbeat)

    def _abort_now(self) -> None:
        if not self.busy:
            return
        self.abort_ctrl.abort()
        self.status_var.set("Aborting active request...")
        self._append_log("Abort signal sent - shutting down the active stream (reader thread closes it).")

    def _launch(self, target, *args) -> None:
        if self.busy:
            return
        self.abort_ctrl.reset()
        self._set_busy(True)
        self.worker = threading.Thread(target=self._guarded, args=(target, *args), daemon=True)
        self.worker.start()

    def _guarded(self, target, *args) -> None:
        """Runs a worker, translating every outcome into events; always releases the busy state."""
        try:
            target(*args)
        except ab.GenerationAborted:
            self.events.put(("log", "Aborted by user."))
            self.events.put(("status", "Aborted"))
        except (ab.ServerOOMError, ab.ServerUnavailableError) as e:
            self.events.put(("error", f"Server problem: {e}"))
        except Exception as e:
            self.events.put(("error", f"{type(e).__name__}: {e}"))
        finally:
            self.events.put(("reload_tasks", None))
            self.events.put(("done", None))

    def _goal(self) -> str:
        return self.prompt_text.get("1.0", "end").strip() or self.current_goal

    def _check_server_on_startup(self) -> None:
        url = self.url_var.get().strip() or ab.API_URL
        def probe() -> None:
            ok = sc.check_health(url, timeout=1.5)
            if not ok:
                script, _ = sc.discover_start_script(self.server_start_var.get().strip())
                if script:
                    self.after(0, lambda: self._prompt_server_launch_dialog(on_ready=None, startup=True))
        threading.Thread(target=probe, daemon=True).start()

    def _ensure_server_or_prompt(self, proceed_cb) -> None:
        url = self.url_var.get().strip() or ab.API_URL
        if sc.check_health(url, timeout=1.5):
            proceed_cb()
            return
        script, _ = sc.discover_start_script(self.server_start_var.get().strip())
        if not script:
            proceed_cb()
            return
        self._prompt_server_launch_dialog(on_ready=proceed_cb, startup=False)

    def _prompt_server_launch_dialog(self, on_ready=None, startup: bool = False) -> None:
        script, how = sc.discover_start_script(self.server_start_var.get().strip())
        if not script:
            messagebox.showwarning("No start.bat found", "Set 'Server start' or place start.bat in the builder folder.")
            return
        hw = sc.detect_hardware()
        cur = sc.parse_start_bat(script)
        work_kind = "quick" if not self.autonomous_var.get() else "coding"
        rec = sc.recommend_server_params(hw, cur, work_kind=work_kind)

        win = tk.Toplevel(self)
        win.title("LLM Server Launch & Hardware Tuning")
        win.configure(bg=THEME["bg"])
        win.resizable(False, False)
        win.transient(self)
        win.grab_set()

        wrap = ttk.Frame(win, padding=16)
        wrap.pack(fill="both", expand=True)

        ttk.Label(wrap, text="Start & Tune Local LLM Server", style="Title.TLabel").pack(anchor="w")
        ttk.Label(wrap, text=f"Script: {script} ({how})", style="Muted.TLabel").pack(anchor="w", pady=(2, 10))

        hw_card = ttk.LabelFrame(wrap, text="Detected Hardware & Recommendation", padding=10)
        hw_card.pack(fill="x", pady=(0, 10))
        hw_line = (
            f"GPU: {hw.get('gpu_name')} ({hw.get('vram_gb', 0)} GB VRAM)   |   "
            f"RAM: {hw.get('ram_gb', 0)} GB   |   CPU: {hw.get('cpu_count', '?')} threads"
        )
        ttk.Label(hw_card, text=hw_line).pack(anchor="w")
        ttk.Label(hw_card, text=rec["reason"], style="CardMuted.TLabel", wraplength=540).pack(anchor="w", pady=(6, 0))

        form = ttk.LabelFrame(wrap, text="Server Parameters (editable before start)", padding=10)
        form.pack(fill="x", pady=(0, 10))

        ctx_var = tk.StringVar(value=rec["ctx"])
        kv_var = tk.StringVar(value=rec["kv-mode"])
        head_var = tk.StringVar(value=rec["vram-headroom"])
        sleep_var = tk.StringVar(value=rec["idle-sleep"])
        port_var = tk.StringVar(value=rec["port"])
        tok_var = tk.IntVar(value=int(rec["base_tokens"]))

        rows = [
            ("Context (--ctx):", ctx_var, ("8192", "16384", "24576", "32768"), f"current in bat: {cur.get('ctx', '?')}"),
            ("KV Cache (--kv-mode):", kv_var, ("int4", "int8", "fp16"), f"current in bat: {cur.get('kv-mode', '?')}"),
            ("VRAM Headroom MB (--vram-headroom):", head_var, None, f"current in bat: {cur.get('vram-headroom', '?')}"),
            ("Idle Sleep sec (--idle-sleep):", sleep_var, None, f"current in bat: {cur.get('idle-sleep', '?')}"),
            ("Port (--port):", port_var, None, f"current in bat: {cur.get('port', '8087')}"),
        ]
        for idx, (lbl, var, choices, note) in enumerate(rows):
            ttk.Label(form, text=lbl).grid(row=idx, column=0, sticky="w", pady=4)
            if choices:
                ttk.Combobox(form, textvariable=var, values=choices, width=14).grid(row=idx, column=1, padx=8, pady=4, sticky="w")
            else:
                ttk.Entry(form, textvariable=var, width=16).grid(row=idx, column=1, padx=8, pady=4, sticky="w")
            ttk.Label(form, text=note, style="CardMuted.TLabel").grid(row=idx, column=2, sticky="w")

        ttk.Label(form, text="Builder Base Tokens:").grid(row=len(rows), column=0, sticky="w", pady=4)
        ttk.Spinbox(form, from_=512, to=32768, increment=512, textvariable=tok_var, width=14).grid(row=len(rows), column=1, padx=8, pady=4, sticky="w")
        ttk.Label(form, text=f"current in UI: {self.max_tokens_var.get()}", style="CardMuted.TLabel").grid(row=len(rows), column=2, sticky="w")

        save_bat_var = tk.BooleanVar(value=True)
        apply_tok_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(wrap, text="Save updated flags to start.bat", variable=save_bat_var).pack(anchor="w")
        ttk.Checkbutton(wrap, text="Apply recommended Base Tokens & port to Builder UI", variable=apply_tok_var).pack(anchor="w", pady=(2, 10))

        btns = ttk.Frame(wrap)
        btns.pack(fill="x")

        def do_start(apply_edits: bool) -> None:
            if apply_edits:
                updates = {
                    "ctx": ctx_var.get().strip(),
                    "kv-mode": kv_var.get().strip(),
                    "vram-headroom": head_var.get().strip(),
                    "idle-sleep": sleep_var.get().strip(),
                    "port": port_var.get().strip(),
                }
                if save_bat_var.get():
                    try:
                        sc.update_start_bat(script, updates)
                        self._append_log(f"[server] Updated {script} with {updates}")
                    except Exception as e:
                        messagebox.showerror("Failed to update start.bat", str(e), parent=win)
                        return
                if apply_tok_var.get():
                    self.max_tokens_var.set(int(tok_var.get()))
                    p = port_var.get().strip()
                    if p.isdigit():
                        cur_url = self.url_var.get().strip() or ab.API_URL
                        self.url_var.set(cur_url.replace(f":{sc.port_from_url(cur_url)}", f":{p}"))
            win.destroy()
            self._launch_and_wait_server(script, on_ready=on_ready)

        ttk.Button(btns, text="Apply & Start Server", style="Primary.TButton", command=lambda: do_start(True)).pack(side="left")
        ttk.Button(btns, text="Start As-Is", command=lambda: do_start(False)).pack(side="left", padx=8)
        ttk.Button(btns, text="Skip" if startup else "Cancel", command=win.destroy).pack(side="right")

    def _launch_and_wait_server(self, script: str, on_ready=None) -> None:
        url = self.url_var.get().strip() or ab.API_URL
        self._set_busy(True)
        self._base_status = "Starting LLM server (waiting for /v1/models)"
        self._set_phase_badge("starting")
        self._append_log(f"[server] Launching {script}...")

        def wait_worker() -> None:
            try:
                port = sc.port_from_url(url)
                host = sc.host_from_url(url)
                if sc.find_listening_pids(port) or sc.find_wrapper_pids_windows([], script):
                    self.events.put(("log", f"[server] Stopping existing server on port {port} before relaunch..."))
                    sc.stop_server_processes(port, script=script, log_fn=lambda m: self.events.put(("log", m)))
                    deadline = time.time() + 30
                    while sc.port_is_open(host, port) and time.time() < deadline:
                        time.sleep(0.5)
                    time.sleep(2.0)
                sc.launch_start_script(script)
                ctrl = sc.ServerController(sc.ServerConfig(api_url=url, start_cmd=script), log=lambda m: self.events.put(("log", m)))
                ok = ctrl.wait_ready(self.abort_ctrl, timeout=180)
                if ok:
                    self.events.put(("log", "[server] LLM server is ready (/v1/models 200)."))
                    self.events.put(("status", "LLM server ready"))
                    if on_ready:
                        self.after(50, on_ready)
                else:
                    self.events.put(("error", "LLM server did not become ready within 180s. Check the server console window."))
            except Exception as e:
                self.events.put(("error", f"Failed to launch server: {e}"))
            finally:
                self.events.put(("done", None))

        threading.Thread(target=wait_worker, daemon=True).start()

    def _start_contract(self) -> None:
        goal = self._goal()
        if not goal:
            messagebox.showwarning("Missing prompt", "Enter a project goal first.")
            return
        self._ensure_server_or_prompt(lambda: self._run_contract_now(goal))

    def _run_contract_now(self, goal: str) -> None:
        cfg = self._snapshot_cfg()
        self.current_goal = goal
        if self.clear_thoughts_var.get():
            self._clear_thoughts()
        self._launch(self._contract_worker, goal, cfg)

    def _contract_worker(self, goal, cfg) -> None:
        ctx = self._make_ctx(cfg)
        ab.ensure_contract(ctx, goal, force=True)
        self.events.put(("contract_reload", None))
        self.events.put(("status", "Contract ready"))

    def _start_plan(self) -> None:
        goal = self._goal()
        if not goal:
            messagebox.showwarning("Missing prompt", "Enter a project goal first.")
            return
        self._ensure_server_or_prompt(lambda: self._run_plan_now(goal))

    def _run_plan_now(self, goal: str) -> None:
        cfg = self._snapshot_cfg()
        self.current_goal = goal
        if self.clear_thoughts_var.get():
            self._clear_thoughts()
        self._launch(self._plan_worker, goal, cfg)

    def _plan_worker(self, goal, cfg) -> None:
        ctx = self._make_ctx(cfg)
        tasks = ab.create_plan(ctx, goal)
        self.events.put(("contract_reload", None))
        self.events.put(("status", f"Planned {len(tasks)} coherent tasks"))

    def _start_build(self, force_continue: bool = False) -> None:
        goal = self._goal()
        if not goal:
            messagebox.showwarning("Missing prompt", "Enter a project goal or load a plan first.")
            return
        self._ensure_server_or_prompt(lambda: self._run_build_now(goal, force_continue))

    def _run_build_now(self, goal: str, force_continue: bool = False) -> None:
        cfg = self._snapshot_cfg()
        if force_continue:
            cfg.halt_on_failure = False
        self.current_goal = goal
        tasks = [dict(t) for t in self.tasks]          # the worker owns its own copy; GUI gets snapshots via events
        self._launch(self._build_worker, goal, cfg, tasks)

    def _build_worker(self, goal, cfg, tasks) -> None:
        ctx = self._make_ctx(cfg)
        if not tasks:
            self.events.put(("status", "Planning coherent task queue..."))
            tasks = ab.create_plan(ctx, goal)
            self.events.put(("contract_reload", None))
        else:
            ab.save_plan(goal, tasks, output_dir=cfg.output_dir)
        ok = ab.execute_tasks(ctx, goal, tasks)        # <- the exact same loop the CLI runs
        self.events.put(("contract_reload", None))
        if self.abort_ctrl.is_aborted:
            self.events.put(("status", "Aborted"))
        else:
            self.events.put(("status", "Queue & build OK" if ok else "Finished with errors - see log"))

    def _start_auto_repair(self) -> None:
        goal = self._goal() or "Fix the build errors."
        self._ensure_server_or_prompt(lambda: self._run_auto_repair_now(goal))

    def _run_auto_repair_now(self, goal: str) -> None:
        cfg = self._snapshot_cfg()
        if cfg.max_repairs <= 0:
            cfg.max_repairs = 1
        self.current_goal = goal
        self.status_var.set(f"Auto-repairing (up to {cfg.max_repairs} passes)...")
        self._launch(self._repair_worker, goal, cfg, [dict(t) for t in self.tasks])

    def _repair_worker(self, goal, cfg, tasks) -> None:
        ctx = self._make_ctx(cfg)
        ok = ab.repair_failed_builds(ctx, goal, tasks or None)
        ctx.log(f"[auto-repair] {'SUCCEEDED' if ok else 'FAILED'}")
        arts = ab.collect_artifacts(ctx.root)
        if arts:
            ctx.log("[artifacts] " + ", ".join(arts))
        self.events.put(("status", "Auto-repair OK" if ok else "Auto-repair finished with errors"))

    def _start_syntax_check(self) -> None:
        if self.busy:
            return
        cfg = self._snapshot_cfg()
        self.status_var.set("Running build check...")
        threading.Thread(target=self._syntax_worker, args=(cfg, self.current_goal), daemon=True).start()

    def _syntax_worker(self, cfg, goal) -> None:
        name = tcs.detect_toolchain(os.path.abspath(cfg.output_dir), override=cfg.language or None, goal=goal)
        res = tcs.run_build(os.path.abspath(cfg.output_dir), name, cfg.build_cmd)
        text = f"[BUILD CHECK {'OK' if res.ok else 'FAIL'}] toolchain={name}\n{res.output[-3000:]}"
        if not res.ok:
            diags = tcs.parse_diagnostics(res.output, os.path.abspath(cfg.output_dir))
            grouped = tcs.group_diagnostics(diags, name, os.path.abspath(cfg.output_dir), res.output)
            text += "\n[mapped to files] " + (", ".join(f"{f} ({len(v)})" for f, v in grouped.items()) or "none")
        self.events.put(("log", text))
        self.events.put(("status", "Build OK" if res.ok else "Build errors found"))

    def _sync_from_disk(self) -> None:
        if self.busy:
            return
        cfg = self._snapshot_cfg()
        tasks = [dict(t) for t in self.tasks]
        goal = self._goal()

        def work() -> None:
            name = tcs.detect_toolchain(os.path.abspath(cfg.output_dir), override=cfg.language or None, goal=goal)
            res = tcs.run_build(os.path.abspath(cfg.output_dir), name, cfg.build_cmd)
            n = ab.reconcile_tasks(os.path.abspath(cfg.output_dir), tasks, build_ok=res.ok)
            ab.save_plan(goal, tasks, output_dir=cfg.output_dir)
            self.events.put(("plan_done", tasks))
            self.events.put(("log", f"Synced {n} task state(s) from disk (build {'OK' if res.ok else 'FAILING'})."))
            self.events.put(("status", f"Synced: {ab.render_progress(tasks)}"))

        self.status_var.set("Syncing status from disk (runs the build)...")
        threading.Thread(target=work, daemon=True).start()

    def _poll_events(self) -> None:
        for _ in range(400):                      # bounded per tick so the UI never starves
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "plan_done":
                self.tasks = payload
                self._refresh_tree()
            elif kind == "toolchain":
                self.toolchain_var.set("toolchain: " + payload)
            elif kind == "new_file":
                if self.clear_thoughts_var.get():
                    self._clear_thoughts()
                self._append_thought(f"\n--- {payload} ---\n")
            elif kind == "reload_tasks":
                goal, tasks = ab.load_plan(self._out_dir())
                if tasks:
                    ab.reconcile_tasks(os.path.abspath(self._out_dir()), tasks)
                    self.tasks = tasks
                    self._refresh_tree()
            elif kind == "contract_reload":
                self._load_contract_editor()
            elif kind == "log":
                self._append_log(payload)
            elif kind == "clear_thoughts":
                self._clear_thoughts()
            elif kind == "thought":
                self._append_thought(payload)
            elif kind == "phase":
                self._phase = payload
                self._phase_t0 = time.time()
                self._set_phase_badge(payload)
                if payload == "prefill":
                    self._last_chars = 0
                    self._last_stream_el = 0.0
            elif kind == "telemetry":
                chars, elapsed, tok = payload
                self._last_chars = chars
                self._last_stream_el = elapsed
                self._last_tok = tok
                rate = f" ({chars / elapsed:.0f} ch/s)" if elapsed >= 0.5 and chars > 0 else ""
                ph_label = self._phase or "streaming"
                self.telemetry_badge.configure(text=f"{ph_label} | {chars:,} chars | {elapsed:.1f}s{rate} | tok: {tok}")
            elif kind == "status":
                self._base_status = payload
                self.status_var.set(payload)
            elif kind == "error":
                self._append_log(payload)
                self.status_var.set(payload)
            elif kind == "done":
                self._set_busy(False)
                self._load_errors_editor()
        self.after(90, self._poll_events)

    def _on_close(self) -> None:
        self._save_ui_state()
        self.abort_ctrl.abort()
        self.destroy()


if __name__ == "__main__":
    app = AutoBuildGUI()
    app.protocol("WM_DELETE_WINDOW", app._on_close)
    app.deiconify()
    app.lift()
    app.focus_force()
    app.mainloop()
