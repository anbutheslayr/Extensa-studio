import json
import os
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import auto_build as ab

UI_STATE_FILE = ".autobuild_ui.json"

PALETTE = {
    "bg": "#0f172a",
    "surface": "#1e293b",
    "surface_alt": "#162032",
    "border": "#334155",
    "text": "#e2e8f0",
    "muted": "#94a3b8",
    "accent": "#38bdf8",
    "accent_hover": "#0ea5e9",
    "success": "#22c55e",
    "warn": "#f59e0b",
    "danger": "#ef4444",
    "editor_bg": "#0b1120",
}


class AutoBuildGUI(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Extensa Overnight Builder — Studio")
        self.geometry("1180x820")
        self.minsize(920, 640)

        self.events: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None
        self.tasks: list[dict] = []
        self.current_goal: str = ""
        self.active_file_chars: int = 0
        self.active_file_elapsed: float = 0.0

        self._apply_theme()
        self._build_ui()
        self._load_ui_state()
        self._load_existing_plan_if_present()
        self._load_contract_into_editor()
        self.after(100, self._poll_events)

    def _apply_theme(self) -> None:
        self.configure(bg=PALETTE["bg"])
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=PALETTE["bg"], foreground=PALETTE["text"], font=("Segoe UI", 9))
        style.configure("TFrame", background=PALETTE["bg"])
        style.configure("Card.TFrame", background=PALETTE["surface"], relief="flat")
        style.configure(
            "TLabelframe",
            background=PALETTE["surface"],
            foreground=PALETTE["accent"],
            bordercolor=PALETTE["border"],
            relief="solid",
            borderwidth=1,
        )
        style.configure("TLabelframe.Label", background=PALETTE["surface"], foreground=PALETTE["accent"], font=("Segoe UI Semibold", 9))
        style.configure("TLabel", background=PALETTE["surface"], foreground=PALETTE["text"])
        style.configure("Header.TLabel", background=PALETTE["bg"], foreground=PALETTE["text"], font=("Segoe UI Semibold", 13))
        style.configure("Muted.TLabel", background=PALETTE["bg"], foreground=PALETTE["muted"], font=("Segoe UI", 9))
        style.configure("Status.TLabel", background=PALETTE["bg"], foreground=PALETTE["accent"], font=("Segoe UI Semibold", 9))

        style.configure(
            "TEntry",
            fieldbackground=PALETTE["editor_bg"],
            foreground=PALETTE["text"],
            insertcolor=PALETTE["accent"],
            bordercolor=PALETTE["border"],
        )
        style.configure(
            "TSpinbox",
            fieldbackground=PALETTE["editor_bg"],
            foreground=PALETTE["text"],
            arrowcolor=PALETTE["text"],
            bordercolor=PALETTE["border"],
        )
        style.configure(
            "TCombobox",
            fieldbackground=PALETTE["editor_bg"],
            foreground=PALETTE["text"],
            arrowcolor=PALETTE["text"],
            bordercolor=PALETTE["border"],
        )
        style.configure(
            "TButton",
            background=PALETTE["surface_alt"],
            foreground=PALETTE["text"],
            bordercolor=PALETTE["border"],
            padding=(10, 5),
        )
        style.map(
            "TButton",
            background=[("active", PALETTE["border"]), ("disabled", PALETTE["bg"])],
            foreground=[("disabled", PALETTE["muted"])],
        )
        style.configure(
            "Accent.TButton",
            background="#0284c7",
            foreground="#ffffff",
            bordercolor="#0369a1",
            padding=(12, 5),
        )
        style.map("Accent.TButton", background=[("active", PALETTE["accent_hover"]), ("disabled", PALETTE["border"])])

        style.configure("TCheckbutton", background=PALETTE["surface"], foreground=PALETTE["text"])
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=PALETTE["editor_bg"],
            background=PALETTE["accent"],
            bordercolor=PALETTE["border"],
        )
        style.configure("TNotebook", background=PALETTE["surface"], bordercolor=PALETTE["border"])
        style.configure(
            "TNotebook.Tab",
            background=PALETTE["surface_alt"],
            foreground=PALETTE["muted"],
            padding=(12, 6),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", PALETTE["editor_bg"])],
            foreground=[("selected", PALETTE["accent"])],
        )
        style.configure(
            "Treeview",
            background=PALETTE["editor_bg"],
            fieldbackground=PALETTE["editor_bg"],
            foreground=PALETTE["text"],
            bordercolor=PALETTE["border"],
            rowheight=24,
        )
        style.configure(
            "Treeview.Heading",
            background=PALETTE["surface_alt"],
            foreground=PALETTE["accent"],
            bordercolor=PALETTE["border"],
            font=("Segoe UI Semibold", 9),
        )
        style.map("Treeview", background=[("selected", "#1d4ed8")], foreground=[("selected", "#ffffff")])

    def _build_ui(self) -> None:
        header = ttk.Frame(self, padding=(14, 10))
        header.pack(fill="x")
        ttk.Label(header, text="Extensa Overnight Builder", style="Header.TLabel").pack(side="left")
        self.telemetry_var = tk.StringVar(value="0 chars | 0.0s")
        ttk.Label(header, textvariable=self.telemetry_var, style="Muted.TLabel").pack(side="right")

        cfg = ttk.LabelFrame(self, text="Endpoint & Generation Controls", padding=10)
        cfg.pack(fill="x", padx=14, pady=(0, 8))

        ttk.Label(cfg, text="API URL:").grid(row=0, column=0, sticky="w")
        self.url_var = tk.StringVar(value=ab.API_URL)
        ttk.Entry(cfg, textvariable=self.url_var, width=36).grid(row=0, column=1, padx=(4, 12), sticky="ew")

        ttk.Label(cfg, text="Model:").grid(row=0, column=2, sticky="w")
        self.model_var = tk.StringVar(value=ab.MODEL)
        ttk.Entry(cfg, textvariable=self.model_var, width=18).grid(row=0, column=3, padx=(4, 12), sticky="ew")

        ttk.Label(cfg, text="Effort:").grid(row=0, column=4, sticky="w")
        self.effort_var = tk.StringVar(value="default")
        ttk.Combobox(
            cfg,
            textvariable=self.effort_var,
            values=["default", "none", "low", "medium", "high"],
            state="readonly",
            width=10,
        ).grid(row=0, column=5, padx=(4, 12))

        ttk.Label(cfg, text="Max Tasks:").grid(row=0, column=6, sticky="w")
        self.max_tasks_var = tk.IntVar(value=12)
        ttk.Spinbox(cfg, from_=1, to=40, textvariable=self.max_tasks_var, width=5).grid(row=0, column=7, padx=(4, 12))

        ttk.Label(cfg, text="Max Tokens:").grid(row=0, column=8, sticky="w")
        self.max_tokens_var = tk.IntVar(value=4096)
        ttk.Spinbox(cfg, from_=512, to=32768, increment=512, textvariable=self.max_tokens_var, width=7).grid(row=0, column=9, padx=(4, 0))

        goal_card = ttk.LabelFrame(self, text="Project Goal / Spec", padding=10)
        goal_card.pack(fill="x", padx=14, pady=(0, 8))

        self.prompt_text = tk.Text(
            goal_card,
            height=4,
            wrap="word",
            bg=PALETTE["editor_bg"],
            fg=PALETTE["text"],
            insertbackground=PALETTE["accent"],
            relief="flat",
            padx=8,
            pady=6,
            font=("Consolas", 10),
        )
        self.prompt_text.pack(fill="x")

        actions = ttk.Frame(goal_card)
        actions.pack(fill="x", pady=(8, 0))

        ttk.Button(actions, text="Load Spec...", command=self._load_spec).pack(side="left")
        self.contract_btn = ttk.Button(actions, text="Rebuild Contract", command=self._start_contract)
        self.contract_btn.pack(side="left", padx=(6, 0))
        self.plan_btn = ttk.Button(actions, text="Plan Tasks", command=self._start_plan)
        self.plan_btn.pack(side="left", padx=6)
        self.run_btn = ttk.Button(actions, text="Start / Resume Build", style="Accent.TButton", command=self._start_build)
        self.run_btn.pack(side="left")
        self.stop_btn = ttk.Button(actions, text="Stop After File", command=self._request_stop, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        ttk.Button(actions, text="Retry Failed", command=self._retry_failed).pack(side="left")
        ttk.Button(actions, text="Open Folder", command=self._open_project_folder).pack(side="right")

        opts = ttk.Frame(goal_card)
        opts.pack(fill="x", pady=(6, 0))
        self.show_thoughts_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Show AI thoughts", variable=self.show_thoughts_var).pack(side="left")
        self.clear_thoughts_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opts, text="Clear per file", variable=self.clear_thoughts_var).pack(side="left", padx=(12, 0))
        self.auto_switch_thoughts_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Focus AI Thoughts on run", variable=self.auto_switch_thoughts_var).pack(side="left", padx=(12, 0))

        prog = ttk.Frame(self, padding=(14, 0, 14, 8))
        prog.pack(fill="x")
        self.status_var = tk.StringVar(value="Idle")
        ttk.Label(prog, textvariable=self.status_var, style="Status.TLabel").pack(anchor="w")
        self.progress = ttk.Progressbar(prog, mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(4, 0))

        split = ttk.PanedWindow(self, orient="vertical")
        split.pack(fill="both", expand=True, padx=14, pady=(0, 14))

        queue_card = ttk.LabelFrame(split, text="Task Queue (auto_plan.json)", padding=8)
        q_toolbar = ttk.Frame(queue_card)
        q_toolbar.pack(fill="x", pady=(0, 6))
        self.filter_var = tk.StringVar(value="")
        ttk.Label(q_toolbar, text="Filter:").pack(side="left")
        filter_entry = ttk.Entry(q_toolbar, textvariable=self.filter_var, width=26)
        filter_entry.pack(side="left", padx=6)
        filter_entry.bind("<KeyRelease>", lambda _e: self._refresh_tree())

        ttk.Button(q_toolbar, text="Reset Selected", command=self._reset_selected_task).pack(side="left", padx=3)
        ttk.Button(q_toolbar, text="Skip Selected", command=self._skip_selected_task).pack(side="left", padx=3)
        ttk.Button(q_toolbar, text="Up", command=lambda: self._move_selected(-1)).pack(side="left", padx=(12, 2))
        ttk.Button(q_toolbar, text="Down", command=lambda: self._move_selected(1)).pack(side="left", padx=2)
        self.queue_summary_var = tk.StringVar(value="0 / 0 done")
        ttk.Label(q_toolbar, textvariable=self.queue_summary_var).pack(side="right")

        cols = ("status", "path", "ctx", "prompt")
        self.tree = ttk.Treeview(queue_card, columns=cols, show="headings", height=7, selectmode="browse")
        self.tree.heading("status", text="Status")
        self.tree.heading("path", text="Output File")
        self.tree.heading("ctx", text="Context Files")
        self.tree.heading("prompt", text="Task Prompt")
        self.tree.column("status", width=95, anchor="center")
        self.tree.column("path", width=240)
        self.tree.column("ctx", width=260)
        self.tree.column("prompt", width=460)
        self.tree.tag_configure("done", foreground=PALETTE["success"])
        self.tree.tag_configure("failed", foreground=PALETTE["danger"])
        self.tree.tag_configure("skipped", foreground=PALETTE["warn"])
        self.tree.tag_configure("pending", foreground=PALETTE["text"])

        tree_scroll = ttk.Scrollbar(queue_card, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        tree_scroll.pack(side="right", fill="y")
        split.add(queue_card, weight=1)

        self.notebook = ttk.Notebook(split)

        log_tab = ttk.Frame(self.notebook, padding=8)
        self.log_text = self._make_readonly_text(log_tab)
        self.log_text.pack(fill="both", expand=True)
        self.notebook.add(log_tab, text="Live Stream & Log")

        thought_tab = ttk.Frame(self.notebook, padding=8)
        t_bar = ttk.Frame(thought_tab)
        t_bar.pack(fill="x", pady=(0, 6))
        ttk.Button(t_bar, text="Clear Thoughts", command=self._clear_thoughts).pack(side="left")
        self.thought_text = self._make_readonly_text(thought_tab)
        self.thought_text.pack(fill="both", expand=True)
        self.notebook.add(thought_tab, text="AI Thoughts")

        contract_tab = ttk.Frame(self.notebook, padding=8)
        c_bar = ttk.Frame(contract_tab)
        c_bar.pack(fill="x", pady=(0, 6))
        ttk.Button(c_bar, text="Reload", command=self._load_contract_into_editor).pack(side="left")
        ttk.Button(c_bar, text="Save Contract", style="Accent.TButton", command=self._save_contract_from_editor).pack(side="left", padx=6)
        self.contract_text = tk.Text(
            contract_tab,
            wrap="word",
            bg=PALETTE["editor_bg"],
            fg=PALETTE["text"],
            insertbackground=PALETTE["accent"],
            relief="flat",
            padx=8,
            pady=6,
            font=("Consolas", 10),
        )
        self.contract_text.pack(fill="both", expand=True)
        self.notebook.add(contract_tab, text="BUILD_CONTRACT.md")

        split.add(self.notebook, weight=2)

    def _make_readonly_text(self, parent) -> tk.Text:
        txt = tk.Text(
            parent,
            wrap="word",
            state="disabled",
            bg=PALETTE["editor_bg"],
            fg=PALETTE["text"],
            relief="flat",
            padx=8,
            pady=6,
            font=("Consolas", 10),
        )
        return txt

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
            self.show_thoughts_var.set(bool(st.get("show_thoughts", True)))
            self.clear_thoughts_var.set(bool(st.get("clear_thoughts", True)))
            self.auto_switch_thoughts_var.set(bool(st.get("auto_switch_thoughts", False)))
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
                        "show_thoughts": self.show_thoughts_var.get(),
                        "clear_thoughts": self.clear_thoughts_var.get(),
                        "auto_switch_thoughts": self.auto_switch_thoughts_var.get(),
                    },
                    f,
                    indent=2,
                )
        except Exception:
            pass

    def _load_spec(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("Text / Markdown", "*.md *.txt"), ("All files", "*.*")])
        if not path:
            return
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            self.prompt_text.delete("1.0", "end")
            self.prompt_text.insert("1.0", f.read())

    def _load_contract_into_editor(self) -> None:
        self.contract_text.delete("1.0", "end")
        if os.path.exists(ab.CONTRACT_FILE):
            with open(ab.CONTRACT_FILE, "r", encoding="utf-8", errors="replace") as f:
                self.contract_text.insert("1.0", f.read())

    def _save_contract_from_editor(self) -> None:
        content = self.contract_text.get("1.0", "end").strip()
        if not content:
            messagebox.showwarning("Empty contract", "Contract text is empty.")
            return
        with open(ab.CONTRACT_FILE, "w", encoding="utf-8") as f:
            f.write(content + "\n")
        self._append_log(f"Saved {ab.CONTRACT_FILE} ({len(content)} chars).")

    def _open_project_folder(self) -> None:
        os.startfile(os.getcwd())

    def _load_existing_plan_if_present(self) -> None:
        if not os.path.exists(ab.PLAN_FILE):
            return
        try:
            with open(ab.PLAN_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.current_goal = data.get("goal", "")
            self.tasks = data.get("tasks", [])
            if self.current_goal and not self.prompt_text.get("1.0", "end").strip():
                self.prompt_text.insert("1.0", self.current_goal)
            self._refresh_tree()
            self._append_log(f"Loaded {len(self.tasks)} tasks from {ab.PLAN_FILE}.")
        except Exception as e:
            self._append_log(f"Could not load {ab.PLAN_FILE}: {e}")

    def _refresh_tree(self) -> None:
        query = self.filter_var.get().strip().lower()
        for row in self.tree.get_children():
            self.tree.delete(row)
        done = 0
        for t in self.tasks:
            status = t.get("status", "pending")
            if status == "done":
                done += 1
            path = t.get("path", "")
            ctx = ", ".join(t.get("context_files", []))
            prompt = t.get("prompt", "")
            if query and query not in path.lower() and query not in status.lower() and query not in prompt.lower():
                continue
            tag = status if status in ("done", "failed", "skipped") else "pending"
            self.tree.insert("", "end", values=(status, path, ctx, prompt), tags=(tag,))
        total = len(self.tasks)
        self.progress["value"] = (done / total * 100) if total else 0
        self.queue_summary_var.set(f"{done} / {total} done")

    def _selected_task_index(self) -> int | None:
        sel = self.tree.selection()
        if not sel:
            return None
        vals = self.tree.item(sel[0], "values")
        if not vals:
            return None
        target_path = vals[1]
        for idx, t in enumerate(self.tasks):
            if t.get("path") == target_path:
                return idx
        return None

    def _reset_selected_task(self) -> None:
        idx = self._selected_task_index()
        if idx is None:
            return
        self.tasks[idx]["status"] = "pending"
        ab.save_plan(self.current_goal, self.tasks)
        self._refresh_tree()

    def _skip_selected_task(self) -> None:
        idx = self._selected_task_index()
        if idx is None:
            return
        self.tasks[idx]["status"] = "skipped"
        ab.save_plan(self.current_goal, self.tasks)
        self._refresh_tree()

    def _retry_failed(self) -> None:
        changed = 0
        for t in self.tasks:
            if t.get("status") == "failed":
                t["status"] = "pending"
                changed += 1
        if changed:
            ab.save_plan(self.current_goal, self.tasks)
            self._refresh_tree()
            self._append_log(f"Reset {changed} failed task(s) to pending.")

    def _move_selected(self, delta: int) -> None:
        idx = self._selected_task_index()
        if idx is None:
            return
        new_idx = idx + delta
        if not (0 <= new_idx < len(self.tasks)):
            return
        self.tasks[idx], self.tasks[new_idx] = self.tasks[new_idx], self.tasks[idx]
        ab.save_plan(self.current_goal, self.tasks)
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

    def _get_config(self) -> tuple[str, str, str, int, int]:
        url = self.url_var.get().strip() or ab.API_URL
        model = self.model_var.get().strip() or ab.MODEL
        effort = self.effort_var.get() or "default"
        max_tasks = int(self.max_tasks_var.get())
        max_tokens = int(self.max_tokens_var.get())
        self._save_ui_state()
        return url, model, effort, max_tasks, max_tokens

    def _set_busy(self, busy: bool) -> None:
        self.contract_btn.configure(state="disabled" if busy else "normal")
        self.plan_btn.configure(state="disabled" if busy else "normal")
        self.run_btn.configure(state="disabled" if busy else "normal")
        self.stop_btn.configure(state="normal" if busy else "disabled")

    def _request_stop(self) -> None:
        self.stop_event.set()
        self.status_var.set("Stopping after current file...")

    def _start_contract(self) -> None:
        goal = self.prompt_text.get("1.0", "end").strip() or self.current_goal
        if not goal:
            messagebox.showwarning("Missing prompt", "Enter a project goal first.")
            return
        api_url, model, effort, max_tasks, max_tokens = self._get_config()
        self.current_goal = goal
        self.stop_event.clear()
        self._set_busy(True)
        if self.auto_switch_thoughts_var.get():
            self.notebook.select(1)
        self.status_var.set(f"Generating BUILD_CONTRACT.md (max_tokens={max_tokens})...")
        if self.clear_thoughts_var.get():
            self.events.put(("clear_thoughts", None))
        if self.show_thoughts_var.get():
            self.events.put(("thought", "--- Contract thoughts ---\n"))
        self.worker = threading.Thread(
            target=self._contract_worker,
            args=(goal, max_tasks, max_tokens, api_url, model, effort),
            daemon=True,
        )
        self.worker.start()

    def _contract_worker(self, goal: str, max_tasks: int, max_tokens: int, api_url: str, model: str, effort: str) -> None:
        try:
            def on_thought(text: str) -> None:
                self.events.put(("thought", text))

            ab.ensure_contract(
                goal,
                max_tasks=max_tasks,
                api_url=api_url,
                model=model,
                max_tokens=max_tokens,
                reasoning_effort=effort,
                on_thought=on_thought,
                force=True,
            )
            self.events.put(("contract_reload", None))
            self.events.put(("log", f"Generated dynamic {ab.CONTRACT_FILE}."))
            self.events.put(("status", "Contract ready"))
        except Exception as e:
            self.events.put(("error", f"Contract generation failed: {e}"))
        finally:
            self.events.put(("done", None))

    def _start_plan(self) -> None:
        goal = self.prompt_text.get("1.0", "end").strip()
        if not goal:
            messagebox.showwarning("Missing prompt", "Enter a project goal first.")
            return
        api_url, model, effort, max_tasks, max_tokens = self._get_config()
        self.current_goal = goal
        self.stop_event.clear()
        self._set_busy(True)
        if self.auto_switch_thoughts_var.get():
            self.notebook.select(1)
        self.status_var.set(f"Generating contract & planning tasks (max_tokens={max_tokens})...")
        if self.clear_thoughts_var.get():
            self.events.put(("clear_thoughts", None))
        if self.show_thoughts_var.get():
            self.events.put(("thought", "--- Planner thoughts ---\n"))
        self.worker = threading.Thread(
            target=self._plan_worker,
            args=(goal, max_tasks, max_tokens, api_url, model, effort),
            daemon=True,
        )
        self.worker.start()

    def _plan_worker(self, goal: str, max_tasks: int, max_tokens: int, api_url: str, model: str, effort: str) -> None:
        try:
            def on_thought(text: str) -> None:
                self.events.put(("thought", text))

            tasks = ab.plan_tasks(
                goal,
                max_tasks=max_tasks,
                api_url=api_url,
                model=model,
                max_tokens=max_tokens,
                reasoning_effort=effort,
                on_thought=on_thought,
                stream=True,
            )
            ab.save_plan(goal, tasks)
            self.events.put(("contract_reload", None))
            self.events.put(("plan_done", tasks))
        except Exception as e:
            self.events.put(("error", f"Planning failed: {e}"))
        finally:
            self.events.put(("done", None))

    def _start_build(self) -> None:
        goal = self.prompt_text.get("1.0", "end").strip() or self.current_goal
        if not goal:
            messagebox.showwarning("Missing prompt", "Enter a project goal or plan tasks first.")
            return
        api_url, model, effort, max_tasks, max_tokens = self._get_config()
        self.current_goal = goal
        self.stop_event.clear()
        self._set_busy(True)
        if self.auto_switch_thoughts_var.get():
            self.notebook.select(1)
        self.worker = threading.Thread(
            target=self._build_worker,
            args=(goal, max_tasks, max_tokens, api_url, model, effort),
            daemon=True,
        )
        self.worker.start()

    def _build_worker(self, goal: str, max_tasks: int, max_tokens: int, api_url: str, model: str, effort: str) -> None:
        try:
            def on_thought(text: str) -> None:
                self.events.put(("thought", text))

            if not self.tasks:
                self.events.put(("status", f"Generating contract & planning tasks (max_tokens={max_tokens})..."))
                if self.clear_thoughts_var.get():
                    self.events.put(("clear_thoughts", None))
                if self.show_thoughts_var.get():
                    self.events.put(("thought", "--- Planner thoughts ---\n"))
                self.tasks = ab.plan_tasks(
                    goal,
                    max_tasks=max_tasks,
                    api_url=api_url,
                    model=model,
                    max_tokens=max_tokens,
                    reasoning_effort=effort,
                    on_thought=on_thought,
                    stream=True,
                )
                ab.save_plan(goal, self.tasks)
                self.events.put(("contract_reload", None))
                self.events.put(("plan_done", self.tasks))

            contract_text = ab.ensure_contract(
                goal,
                max_tasks=max_tasks,
                api_url=api_url,
                model=model,
                max_tokens=max_tokens,
                reasoning_effort=effort,
                on_thought=on_thought,
                force=False,
            )

            system_prompt = (
                "You are an expert developer. Follow the contract strictly. Output ONLY the "
                "complete file content inside a single fenced code block. No commentary before "
                "or after. Keep comments concise."
            )
            total = len(self.tasks)
            for idx, task in enumerate(self.tasks, 1):
                if self.stop_event.is_set():
                    self.events.put(("log", "Stopped by user before next file."))
                    break

                out_path = task["path"]
                status = task.get("status", "pending")
                if status == "skipped":
                    self.events.put(("log", f"[{idx}/{total}] SKIPPED {out_path}"))
                    continue
                if (
                    status == "done"
                    and os.path.exists(out_path)
                    and os.path.getsize(out_path) >= ab.MIN_OUTPUT_CHARS
                ):
                    self.events.put(("log", f"[{idx}/{total}] SKIP {out_path}"))
                    continue

                if self.clear_thoughts_var.get():
                    self.events.put(("clear_thoughts", None))
                if self.show_thoughts_var.get():
                    self.events.put(("thought", f"\n--- [{idx}/{total}] {out_path} ---\n"))

                self.events.put(("status", f"[{idx}/{total}] Building {out_path} (max_tokens={max_tokens})..."))
                self.events.put(("log", f"[{idx}/{total}] BUILD {out_path} (max_tokens={max_tokens})"))
                os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

                ctx_blob = ab.build_context_blob(task.get("context_files", []), contract_text)
                user_prompt = f"Project goal: {goal}\nTask: {task['prompt']}\n{ctx_blob}"

                def on_chunk(chars: int, elapsed: float, i=idx, p=out_path) -> None:
                    self.events.put(("telemetry", (chars, elapsed)))
                    self.events.put(("stream_status", f"[{i}/{total}] {p} - {chars} chars ({elapsed:.1f}s)"))

                try:
                    raw = ab.stream_file_generation(
                        system_prompt,
                        user_prompt,
                        max_tokens=max_tokens,
                        api_url=api_url,
                        model=model,
                        reasoning_effort=effort,
                        on_chunk=on_chunk,
                        on_thought=on_thought,
                    )
                    code = ab.extract_code(raw)
                    if len(code.strip()) < ab.MIN_OUTPUT_CHARS:
                        raise ValueError("Empty/collapsed code output")
                    with open(out_path, "w", encoding="utf-8") as f:
                        f.write(code)
                    task["status"] = "done"
                    ab.save_plan(goal, self.tasks)
                    self.events.put(("plan_done", self.tasks))
                    self.events.put(("log", f"[{idx}/{total}] DONE {out_path} ({len(code)} bytes)"))
                except Exception as file_err:
                    task["status"] = "failed"
                    ab.save_plan(goal, self.tasks)
                    self.events.put(("plan_done", self.tasks))
                    self.events.put(("log", f"[{idx}/{total}] FAIL {out_path}: {file_err}"))
        except Exception as e:
            self.events.put(("error", f"Build error: {e}"))
        finally:
            self.events.put(("done", None))

    def _poll_events(self) -> None:
        while not self.events.empty():
            kind, payload = self.events.get_nowait()
            if kind == "plan_done":
                self.tasks = payload
                self._refresh_tree()
            elif kind == "contract_reload":
                self._load_contract_into_editor()
            elif kind == "log":
                self._append_log(payload)
                ab.log(payload)
            elif kind == "clear_thoughts":
                self._clear_thoughts()
            elif kind == "thought":
                self._append_thought(payload)
            elif kind == "telemetry":
                chars, elapsed = payload
                self.telemetry_var.set(f"{chars:,} chars | {elapsed:.1f}s")
            elif kind == "status" or kind == "stream_status":
                self.status_var.set(payload)
            elif kind == "error":
                self._append_log(payload)
                ab.log(payload)
                self.status_var.set("Error - check log")
            elif kind == "done":
                self._set_busy(False)
                if not self.stop_event.is_set() and self.status_var.get().startswith("["):
                    self.status_var.set("Queue complete")
        self.after(100, self._poll_events)

    def _on_close(self) -> None:
        self._save_ui_state()
        self.stop_event.set()
        self.destroy()


if __name__ == "__main__":
    app = AutoBuildGUI()
    app.protocol("WM_DELETE_WINDOW", app._on_close)
    app.deiconify()
    app.lift()
    app.focus_force()
    app.mainloop()