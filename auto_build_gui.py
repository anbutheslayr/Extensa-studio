import json
import os
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import auto_build as ab

UI_STATE_FILE = ".autobuild_ui.json"

THEME = {
    "bg": "#0b1020",
    "panel": "#131b2e",
    "panel_alt": "#1a2540",
    "border": "#2a3a5e",
    "text": "#e6edf7",
    "muted": "#8fa3c4",
    "accent": "#38bdf8",
    "accent_dark": "#0369a1",
    "ok": "#22c55e",
    "warn": "#f59e0b",
    "err": "#ef4444",
    "editor": "#070b16",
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
        self.tasks: list[dict] = []
        self.current_goal: str = ""

        self._apply_theme()
        self._build_ui()
        self._bind_shortcuts()
        self._load_ui_state()
        self._reload_workspace()
        self.after(90, self._poll_events)

    def _apply_theme(self) -> None:
        self.configure(bg=THEME["bg"])
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=THEME["bg"], foreground=THEME["text"], font=("Segoe UI", 9))
        style.configure("TFrame", background=THEME["bg"])
        style.configure("TLabelframe", background=THEME["panel"], foreground=THEME["accent"], bordercolor=THEME["border"], relief="solid", borderwidth=1)
        style.configure("TLabelframe.Label", background=THEME["panel"], foreground=THEME["accent"], font=("Segoe UI Semibold", 9))
        style.configure("TLabel", background=THEME["panel"], foreground=THEME["text"])
        style.configure("Title.TLabel", background=THEME["bg"], foreground=THEME["text"], font=("Segoe UI Semibold", 14))
        style.configure("Badge.TLabel", background=THEME["panel_alt"], foreground=THEME["accent"], padding=(8, 3), font=("Consolas", 9))
        style.configure("Muted.TLabel", background=THEME["bg"], foreground=THEME["muted"], font=("Segoe UI", 9))
        style.configure("Status.TLabel", background=THEME["bg"], foreground=THEME["accent"], font=("Segoe UI Semibold", 9))

        style.configure("TEntry", fieldbackground=THEME["editor"], foreground=THEME["text"], insertcolor=THEME["accent"], bordercolor=THEME["border"])
        style.configure("TSpinbox", fieldbackground=THEME["editor"], foreground=THEME["text"], arrowcolor=THEME["text"], bordercolor=THEME["border"])
        style.configure("TCombobox", fieldbackground=THEME["editor"], foreground=THEME["text"], arrowcolor=THEME["text"], bordercolor=THEME["border"])

        style.configure("TButton", background=THEME["panel_alt"], foreground=THEME["text"], bordercolor=THEME["border"], padding=(10, 5))
        style.map("TButton", background=[("active", THEME["border"]), ("disabled", THEME["bg"])], foreground=[("disabled", THEME["muted"])])

        style.configure("Primary.TButton", background="#0284c7", foreground="#ffffff", bordercolor=THEME["accent_dark"], padding=(12, 5))
        style.map("Primary.TButton", background=[("active", THEME["accent"]), ("disabled", THEME["border"])])

        style.configure("Stop.TButton", background="#991b1b", foreground="#ffffff", bordercolor="#ef4444", padding=(12, 5))
        style.map("Stop.TButton", background=[("active", THEME["err"]), ("disabled", THEME["border"])])

        style.configure("TCheckbutton", background=THEME["panel"], foreground=THEME["text"])
        style.configure("Horizontal.TProgressbar", troughcolor=THEME["editor"], background=THEME["accent"], bordercolor=THEME["border"])
        style.configure("TNotebook", background=THEME["panel"], bordercolor=THEME["border"])
        style.configure("TNotebook.Tab", background=THEME["panel_alt"], foreground=THEME["muted"], padding=(14, 6))
        style.map("TNotebook.Tab", background=[("selected", THEME["editor"])], foreground=[("selected", THEME["accent"])])

        style.configure("Treeview", background=THEME["editor"], fieldbackground=THEME["editor"], foreground=THEME["text"], bordercolor=THEME["border"], rowheight=25)
        style.configure("Treeview.Heading", background=THEME["panel_alt"], foreground=THEME["accent"], bordercolor=THEME["border"], font=("Segoe UI Semibold", 9))
        style.map("Treeview", background=[("selected", "#1d4ed8")], foreground=[("selected", "#ffffff")])

    def _build_ui(self) -> None:
        top_bar = ttk.Frame(self, padding=(14, 10))
        top_bar.pack(fill="x")
        ttk.Label(top_bar, text="Extensa Overnight Builder", style="Title.TLabel").pack(side="left")
        self.telemetry_badge = ttk.Label(top_bar, text="0 chars | 0.0s | tok: --", style="Badge.TLabel")
        self.telemetry_badge.pack(side="right")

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
        ttk.Spinbox(cfg, from_=0, to=8, textvariable=self.max_repairs_var, width=4).grid(row=0, column=11, padx=(4, 0))

        ttk.Label(cfg, text="Output Dir:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.out_dir_var = tk.StringVar(value=os.path.abspath(ab.DEFAULT_OUTPUT_DIR))
        ttk.Entry(cfg, textvariable=self.out_dir_var).grid(row=1, column=1, columnspan=7, padx=(4, 6), pady=(8, 0), sticky="ew")
        ttk.Button(cfg, text="Browse...", command=self._choose_output_dir).grid(row=1, column=8, pady=(8, 0))
        ttk.Button(cfg, text="Load Dir", command=self._reload_workspace).grid(row=1, column=9, padx=(6, 0), pady=(8, 0))
        ttk.Button(cfg, text="Open Dir", command=self._open_output_dir).grid(row=1, column=10, columnspan=2, padx=(6, 0), pady=(8, 0))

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
        ttk.Button(btns, text="Syntax Check", command=self._start_syntax_check).pack(side="right", padx=(0, 6))
        ttk.Button(btns, text="Export Log", command=self._export_log).pack(side="right", padx=(0, 6))

        opts = ttk.Frame(goal_card)
        opts.pack(fill="x", pady=(6, 0))
        self.show_thoughts_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Show AI thoughts", variable=self.show_thoughts_var).pack(side="left")
        self.clear_thoughts_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Clear per file", variable=self.clear_thoughts_var).pack(side="left", padx=(12, 0))
        self.halt_on_fail_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Strict coherence (stop on failure)", variable=self.halt_on_fail_var).pack(side="left", padx=(12, 0))
        self.auto_repair_var = tk.BooleanVar(value=ab.AUTO_REPAIR_ON_BUILD_FAIL)
        ttk.Checkbutton(opts, text="Auto-repair compile errors", variable=self.auto_repair_var).pack(side="left", padx=(12, 0))
        self.auto_restart_var = tk.BooleanVar(value=ab.AUTO_RESTART_ON_OOM)
        ttk.Checkbutton(opts, text="Auto-restart on OOM", variable=self.auto_restart_var).pack(side="left", padx=(12, 0))
        ttk.Label(opts, text="Auto-escalate: +1536 tok x3 on finish=length", style="Muted.TLabel").pack(side="right")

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
        ttk.Button(q_bar, text="Up", command=lambda: self._move_selected(-1)).pack(side="left", padx=(10, 2))
        ttk.Button(q_bar, text="Down", command=lambda: self._move_selected(1)).pack(side="left", padx=2)
        self.queue_summary_var = tk.StringVar(value="0 / 0 done")
        ttk.Label(q_bar, textvariable=self.queue_summary_var).pack(side="right")

        q_split = ttk.PanedWindow(q_card, orient="horizontal")
        q_split.pack(fill="both", expand=True)

        tree_wrap = ttk.Frame(q_split)
        cols = ("status", "path", "ctx")
        self.tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=8, selectmode="browse")
        self.tree.heading("status", text="Status")
        self.tree.heading("path", text="File")
        self.tree.heading("ctx", text="Context")
        self.tree.column("status", width=85, minwidth=70, anchor="center", stretch=False)
        self.tree.column("path", width=240, minwidth=140, stretch=True)
        self.tree.column("ctx", width=260, minwidth=140, stretch=True)
        self.tree.tag_configure("done", foreground=THEME["ok"])
        self.tree.tag_configure("failed", foreground=THEME["err"])
        self.tree.tag_configure("pending", foreground=THEME["text"])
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
            self.auto_repair_var.set(bool(st.get("auto_repair", ab.AUTO_REPAIR_ON_BUILD_FAIL)))
            self.auto_restart_var.set(bool(st.get("auto_restart", ab.AUTO_RESTART_ON_OOM)))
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
                    },
                    f,
                    indent=2,
                )
        except Exception:
            pass

    def _reload_workspace(self) -> None:
        out = self._out_dir()
        goal, tasks = ab.load_plan(out)
        self.current_goal = goal
        self.tasks = tasks
        if goal and not self.prompt_text.get("1.0", "end").strip():
            self.prompt_text.delete("1.0", "end")
            self.prompt_text.insert("1.0", goal)
        self._refresh_tree()
        self._load_contract_editor()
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
            tag = st if st in ("done", "failed") else "pending"
            self.tree.insert("", "end", values=(st, path, ctx), tags=(tag,))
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
        idx = self._selected_idx()
        if idx is None:
            return
        self.tasks[idx]["status"] = "pending"
        ab.save_plan(self.current_goal, self.tasks, output_dir=self._out_dir())
        self._refresh_tree()

    def _retry_failed(self) -> None:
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

    def _cfg(self) -> tuple[str, str, str, int, int, int, str]:
        self._save_ui_state()
        ab.AUTO_RESTART_ON_OOM = bool(self.auto_restart_var.get())
        ab.AUTO_REPAIR_ON_BUILD_FAIL = bool(self.auto_repair_var.get())
        return (
            self.url_var.get().strip() or ab.API_URL,
            self.model_var.get().strip() or ab.MODEL,
            self.effort_var.get() or "default",
            int(self.max_tasks_var.get()),
            int(self.max_tokens_var.get()),
            int(self.max_repairs_var.get()),
            self._out_dir(),
        )

    def _set_busy(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        self.contract_btn.configure(state=state)
        self.plan_btn.configure(state=state)
        self.run_btn.configure(state=state)
        self.force_btn.configure(state=state)
        self.repair_btn.configure(state=state)
        self.stop_btn.configure(state="normal" if busy else "disabled")

    def _abort_now(self) -> None:
        self.abort_ctrl.abort()
        self.status_var.set("Aborting active request...")
        self._append_log("Abort signal sent — closing active stream.")

    def _start_contract(self) -> None:
        goal = self.prompt_text.get("1.0", "end").strip() or self.current_goal
        if not goal:
            messagebox.showwarning("Missing prompt", "Enter a project goal first.")
            return
        api_url, model, effort, max_tasks, max_tokens, _max_repairs, out_dir = self._cfg()
        self.current_goal = goal
        self.abort_ctrl.reset()
        self._set_busy(True)
        if self.clear_thoughts_var.get():
            self.events.put(("clear_thoughts", None))
        self.worker = threading.Thread(target=self._contract_worker, args=(goal, max_tasks, max_tokens, api_url, model, effort, out_dir), daemon=True)
        self.worker.start()

    def _contract_worker(self, goal, max_tasks, max_tokens, api_url, model, effort, out_dir) -> None:
        try:
            ab.ensure_contract(
                goal,
                max_tasks=max_tasks,
                api_url=api_url,
                model=model,
                max_tokens=max_tokens,
                reasoning_effort=effort,
                on_thought=lambda t: self.events.put(("thought", t)),
                abort_ctrl=self.abort_ctrl,
                force=True,
                output_dir=out_dir,
            )
            self.events.put(("contract_reload", None))
            self.events.put(("status", "Contract ready"))
        except ab.GenerationAborted:
            self.events.put(("log", "Contract generation aborted."))
            self.events.put(("status", "Aborted"))
        except Exception as e:
            self.events.put(("error", f"Contract error: {e}"))
        finally:
            self.events.put(("done", None))

    def _start_plan(self) -> None:
        goal = self.prompt_text.get("1.0", "end").strip()
        if not goal:
            messagebox.showwarning("Missing prompt", "Enter a project goal first.")
            return
        api_url, model, effort, max_tasks, max_tokens, _max_repairs, out_dir = self._cfg()
        self.current_goal = goal
        self.abort_ctrl.reset()
        self._set_busy(True)
        if self.clear_thoughts_var.get():
            self.events.put(("clear_thoughts", None))
        self.worker = threading.Thread(target=self._plan_worker, args=(goal, max_tasks, max_tokens, api_url, model, effort, out_dir), daemon=True)
        self.worker.start()

    def _plan_worker(self, goal, max_tasks, max_tokens, api_url, model, effort, out_dir) -> None:
        try:
            tasks = ab.plan_tasks_synced(
                goal,
                max_tasks=max_tasks,
                api_url=api_url,
                model=model,
                max_tokens=max_tokens,
                reasoning_effort=effort,
                on_thought=lambda t: self.events.put(("thought", t)),
                stream=True,
                abort_ctrl=self.abort_ctrl,
                output_dir=out_dir,
            )
            ab.save_plan(goal, tasks, output_dir=out_dir)
            self.events.put(("contract_reload", None))
            self.events.put(("plan_done", tasks))
            self.events.put(("status", f"Planned {len(tasks)} coherent tasks"))
        except ab.GenerationAborted:
            self.events.put(("log", "Planning aborted."))
            self.events.put(("status", "Aborted"))
        except Exception as e:
            self.events.put(("error", f"Planning error: {e}"))
        finally:
            self.events.put(("done", None))

    def _start_build(self, force_continue: bool = False) -> None:
        goal = self.prompt_text.get("1.0", "end").strip() or self.current_goal
        if not goal:
            messagebox.showwarning("Missing prompt", "Enter a project goal or load a plan first.")
            return
        api_url, model, effort, max_tasks, max_tokens, max_repairs, out_dir = self._cfg()
        self.current_goal = goal
        self.abort_ctrl.reset()
        self._set_busy(True)
        halt = False if force_continue else self.halt_on_fail_var.get()
        self.worker = threading.Thread(
            target=self._build_worker,
            args=(goal, max_tasks, max_tokens, max_repairs, api_url, model, effort, out_dir, halt),
            daemon=True,
        )
        self.worker.start()

    def _build_worker(self, goal, max_tasks, max_tokens, max_repairs, api_url, model, effort, out_dir, halt_on_fail) -> None:
        paths = ab.project_paths(out_dir)
        os.makedirs(paths["root"], exist_ok=True)
        try:
            if not self.tasks:
                self.events.put(("status", "Planning coherent task queue..."))
                self.tasks = ab.plan_tasks_synced(
                    goal,
                    max_tasks=max_tasks,
                    api_url=api_url,
                    model=model,
                    max_tokens=max_tokens,
                    reasoning_effort=effort,
                    on_thought=lambda t: self.events.put(("thought", t)),
                    stream=True,
                    abort_ctrl=self.abort_ctrl,
                    output_dir=out_dir,
                )
                ab.save_plan(goal, self.tasks, output_dir=out_dir)
                self.events.put(("contract_reload", None))
                self.events.put(("plan_done", self.tasks))

            contract_text = ab.ensure_contract(
                goal,
                max_tasks=max_tasks,
                api_url=api_url,
                model=model,
                max_tokens=max_tokens,
                reasoning_effort=effort,
                on_thought=lambda t: self.events.put(("thought", t)),
                abort_ctrl=self.abort_ctrl,
                force=False,
                output_dir=out_dir,
            )

            system_prompt = (
                "You are an expert systems developer. Follow BUILD_CONTRACT strictly. "
                "Output ONLY the complete file inside a single fenced code block. "
                "Keep every type, struct field, and function signature compatible with context files."
            )
            total = len(self.tasks)
            all_ok = True
            for idx, task in enumerate(self.tasks, 1):
                if self.abort_ctrl.is_aborted:
                    self.events.put(("log", "Build aborted by user."))
                    self.events.put(("status", "Aborted"))
                    return

                rel_path = task["path"]
                full_path = os.path.join(paths["root"], rel_path)
                if (
                    task.get("status") == "done"
                    and os.path.exists(full_path)
                    and os.path.getsize(full_path) >= ab.MIN_OUTPUT_CHARS
                ):
                    ab.update_symbols_manifest(out_dir, rel_path)
                    self.events.put(("log", f"[{idx}/{total}] SKIP {rel_path}"))
                    continue

                if self.clear_thoughts_var.get():
                    self.events.put(("clear_thoughts", None))
                self.events.put(("thought", f"\n--- [{idx}/{total}] {rel_path} ---\n"))
                self.events.put(("status", f"[{idx}/{total}] Building {rel_path} (tokens={max_tokens})..."))
                self.events.put(("log", f"[{idx}/{total}] BUILD {rel_path}"))
                os.makedirs(os.path.dirname(full_path) or paths["root"], exist_ok=True)

                ctx_blob = ab.build_context_blob(task.get("context_files", []), contract_text, output_dir=out_dir)
                user_prompt = f"Project goal: {goal[:1500]}\nTarget file: {rel_path}\nTask: {task['prompt']}\n{ctx_blob}"

                def on_chunk(chars, elapsed, i=idx, p=rel_path, tok=max_tokens):
                    self.events.put(("telemetry", (chars, elapsed, tok)))
                    self.events.put(("status", f"[{i}/{total}] {p} - {chars} chars ({elapsed:.1f}s)"))

                def on_retry(att, total_att, old_t, new_t, i=idx, p=rel_path):
                    self.events.put(("telemetry", (0, 0.0, new_t)))
                    self.events.put(("log", f"[{i}/{total}] {p} length-retry {att}/{total_att}: {old_t} -> {new_t} tokens"))

                try:
                    code, used_tokens = ab.generate_file_with_length_escalation(
                        system_prompt,
                        user_prompt,
                        base_max_tokens=max_tokens,
                        api_url=api_url,
                        model=model,
                        reasoning_effort=effort,
                        on_chunk=on_chunk,
                        on_thought=lambda t: self.events.put(("thought", t)),
                        on_retry=on_retry,
                        abort_ctrl=self.abort_ctrl,
                        output_dir=out_dir,
                    )
                    with open(full_path, "w", encoding="utf-8") as f:
                        f.write(code)
                    ab.update_symbols_manifest(out_dir, rel_path)
                    task["status"] = "done"
                    ab.save_plan(goal, self.tasks, output_dir=out_dir)
                    self.events.put(("plan_done", self.tasks))
                    self.events.put(("log", f"[{idx}/{total}] DONE {rel_path} ({len(code)}B, tokens={used_tokens})"))
                except ab.GenerationAborted:
                    ab.save_plan(goal, self.tasks, output_dir=out_dir)
                    self.events.put(("log", f"Aborted during {rel_path}."))
                    self.events.put(("status", "Aborted"))
                    return
                except Exception as file_err:
                    task["status"] = "failed"
                    all_ok = False
                    ab.save_plan(goal, self.tasks, output_dir=out_dir)
                    self.events.put(("plan_done", self.tasks))
                    self.events.put(("log", f"[{idx}/{total}] FAIL {rel_path}: {file_err}"))
                    if halt_on_fail:
                        self.events.put(("error", f"Halted at {rel_path} to keep queue coherent."))
                        return

            if self.auto_repair_var.get() and max_repairs > 0 and not self.abort_ctrl.is_aborted:
                self.events.put(("status", f"Running autonomous compile/repair (up to {max_repairs} passes)..."))
                self.events.put(("log", f"[auto-repair] Starting build/repair loop ({max_repairs} max passes)."))
                rep_ok = ab.repair_failed_builds(
                    goal=goal,
                    tasks=self.tasks,
                    max_repairs=max_repairs,
                    max_tokens=max_tokens,
                    api_url=api_url,
                    model=model,
                    reasoning_effort=effort,
                    output_dir=out_dir,
                    abort_ctrl=self.abort_ctrl,
                )
                self.events.put(("plan_done", self.tasks))
                self.events.put(("status", "Queue & build OK" if (all_ok and rep_ok) else "Completed with build/repair errors"))
            else:
                self.events.put(("status", "Queue complete"))
        except ab.GenerationAborted:
            self.events.put(("log", "Build aborted."))
            self.events.put(("status", "Aborted"))
        except Exception as e:
            self.events.put(("error", f"Build error: {e}"))
        finally:
            self.events.put(("done", None))

    def _start_auto_repair(self) -> None:
        goal = self.prompt_text.get("1.0", "end").strip() or self.current_goal or "Fix C11 build errors."
        api_url, model, effort, _max_tasks, max_tokens, max_repairs, out_dir = self._cfg()
        self.current_goal = goal
        self.abort_ctrl.reset()
        self._set_busy(True)
        self.status_var.set(f"Auto-repairing (up to {max_repairs} passes)...")
        self.worker = threading.Thread(
            target=self._repair_worker,
            args=(goal, max_repairs, max_tokens, api_url, model, effort, out_dir),
            daemon=True,
        )
        self.worker.start()

    def _repair_worker(self, goal, max_repairs, max_tokens, api_url, model, effort, out_dir) -> None:
        try:
            ok = ab.repair_failed_builds(
                goal=goal,
                tasks=self.tasks,
                max_repairs=max_repairs,
                max_tokens=max_tokens,
                api_url=api_url,
                model=model,
                reasoning_effort=effort,
                output_dir=out_dir,
                abort_ctrl=self.abort_ctrl,
            )
            self.events.put(("plan_done", self.tasks))
            self.events.put(("log", f"[auto-repair] {'SUCCEEDED' if ok else 'FAILED'}"))
            self.events.put(("status", "Auto-repair OK" if ok else "Auto-repair finished with errors"))
        except ab.GenerationAborted:
            self.events.put(("log", "Auto-repair aborted."))
            self.events.put(("status", "Aborted"))
        except Exception as e:
            self.events.put(("error", f"Auto-repair error: {e}"))
        finally:
            self.events.put(("done", None))

    def _start_syntax_check(self) -> None:
        out_dir = self._out_dir()
        self.status_var.set("Running syntax check...")
        threading.Thread(target=self._syntax_worker, args=(out_dir,), daemon=True).start()

    def _syntax_worker(self, out_dir: str) -> None:
        ok, output = ab.run_compile_check(out_dir)
        self.events.put(("log", f"[SYNTAX {'OK' if ok else 'FAIL'}]\n{output}"))
        self.events.put(("status", "Syntax OK" if ok else "Syntax errors found"))

    def _poll_events(self) -> None:
        while not self.events.empty():
            kind, payload = self.events.get_nowait()
            if kind == "plan_done":
                self.tasks = payload
                self._refresh_tree()
            elif kind == "contract_reload":
                self._load_contract_editor()
            elif kind == "log":
                self._append_log(payload)
            elif kind == "clear_thoughts":
                self._clear_thoughts()
            elif kind == "thought":
                self._append_thought(payload)
            elif kind == "telemetry":
                chars, elapsed, tok = payload
                self.telemetry_badge.configure(text=f"{chars:,} chars | {elapsed:.1f}s | tok: {tok}")
            elif kind == "status":
                self.status_var.set(payload)
            elif kind == "error":
                self._append_log(payload)
                self.status_var.set(payload)
            elif kind == "done":
                self._set_busy(False)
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
