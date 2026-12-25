"""Tkinter desktop app: one tab per command group plus a plain-English Assistant tab.

Forms are built from each command's input model (src/commands.py), so a new command shows up
here without GUI code. GitHub and LLM calls run in background threads; only the Tk main loop
touches widgets (threads report back through an event queue).
"""
import asyncio
import json
import logging
import queue
import re
import sys
import threading
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk
from tkinter import font as tkfont
from typing import Any, Dict, List, Optional

from pydantic import ValidationError

from src import llm
from src.commands import (
    GROUPS, build_payload, commands_in, confirm_message, execute, field_specs, follow_up_for,
    format_validation_error, get_command, safe_dump, to_jsonable,
)
from src.github_auth import (
    clear_token, get_stored_token, open_in_chrome, poll_for_token, request_device_code, set_env_value,
)
from src.github_client import GitHubAPIError
from src.mcp_server import ListReposInput, MCPServer, NoInput
from src.console import describe_error
from src.paths import APP_DIR

# Every run is logged to logs/gui.log so failures can be diagnosed afterwards.
LOG_PATH = APP_DIR / "logs" / "gui.log"
log = logging.getLogger("github_automation.gui")

# Model fields holding an LLM prompt – their forms also get a Groq key field.
PROMPT_FIELDS = ("user_prompt", "readme_prompt")
# Bulk commands: the Dry run checkbox and the Apply dialog replace these form fields
PREVIEW_FIELDS = ("dry_run", "confirm")
URL = re.compile(r"https?://[^\s\"'<>)\]]+")
MAX_TABLE_ROWS = 1000
ASSISTANT = "Assistant"

THEMES = {
    "light": {"bg": "#f5f5f5", "fg": "#1e1e1e", "field": "#ffffff", "muted": "#5f6368", "accent": "#0a58ca",
              "select": "#cfe2ff", "border": "#c8c8c8"},
    "dark": {"bg": "#1f1f1f", "fg": "#e6e6e6", "field": "#2b2b2b", "muted": "#a0a0a0", "accent": "#5ea8ff",
             "select": "#264f78", "border": "#3c3c3c"},
}


def _setup_logging() -> None:
    LOG_PATH.parent.mkdir(exist_ok=True)
    handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


class _QueueLogHandler(logging.Handler):
    """Mirrors log records into the app's event queue for the live log pane (any thread)."""

    def __init__(self, events: "queue.Queue"):
        super().__init__()
        self.events = events
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))

    def emit(self, record):
        # Tracebacks stay in the log file; one line per record here
        self.events.put(("log", self.format(record).splitlines()[0]))


def _ai_prompt(payload) -> str:
    """The LLM prompt this run will use, or "" when it uses no AI."""
    if getattr(payload, "user_prompt", None):
        return payload.user_prompt
    if getattr(payload, "readme_prompt", None) and getattr(payload, "auto_init", False):
        return payload.readme_prompt
    return ""


def table_rows(result: Any) -> Optional[List[Dict[str, Any]]]:
    """Rows for the results table, or None when the result reads better as text."""
    data = to_jsonable(result)
    if isinstance(data, dict):
        # Bulk reports, the repository report, the weekly summary
        for key in ("results", "rows", "repos"):
            if isinstance(data.get(key), list) and data[key] and isinstance(data[key][0], dict):
                return data[key]
        return None
    if isinstance(data, list) and data and all(isinstance(item, dict) for item in data):
        return data
    if isinstance(data, list) and data and all(isinstance(item, str) for item in data):
        return [{"value": item} for item in data]
    return None


def cell(value: Any) -> str:
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
        return text if len(text) <= 80 else text[:77] + "…"
    return "" if value is None else str(value)


def first_url(row: Dict[str, Any]) -> Optional[str]:
    for key in ("html_url", "browser_download_url", "url"):
        if isinstance(row.get(key), str) and row[key].startswith("http"):
            return row[key]
    repo = row.get("repo")
    if isinstance(repo, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        return f"https://github.com/{repo}"
    return None


class GuiAgentUI:
    """The agent's questions, routed to the Tk main loop; the calling (worker) thread waits for the answer."""

    def __init__(self, app: "GitHubAutomationApp"):
        self.app = app

    def _ask_main(self, kind: str, *data: Any) -> Any:
        reply: "queue.Queue" = queue.Queue()
        self.app._events.put(("agent_ui", kind, data, reply))
        return reply.get()

    def say(self, text: str) -> None:
        self.app._events.put(("chat", "assistant", text))

    def ask(self, question: str, secret: bool = False) -> str:
        return self._ask_main("ask", question, secret) or ""

    def review_plan(self, plan, text: str) -> str:
        return self._ask_main("review_plan", plan, text)

    def preview_text(self, title: str, text: str) -> bool:
        return bool(self._ask_main("preview", title, text))

    def confirm(self, message: str) -> bool:
        return bool(self._ask_main("confirm", message))

    def progress(self, index: int, step) -> None:
        self.app._events.put(("plan_progress", index, step.tool, step.status, step.detail))


# ---------------------------------------------------------------------------
# Main application class
# ---------------------------------------------------------------------------
class GitHubAutomationApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("GitHub Automation")
        try:
            self.state("zoomed")  # full screen on Windows
        except tk.TclError:
            self.geometry("1280x860")

        self.token = get_stored_token()
        self.username: Optional[str] = None
        self.scopes: Optional[List[str]] = None
        self.rate: Optional[str] = None
        # Background threads report back through this queue; only the Tk main loop touches widgets.
        self._events: "queue.Queue" = queue.Queue()
        self._log_handler = _QueueLogHandler(self._events)
        log.addHandler(self._log_handler)
        # Dropdown values loaded from GitHub (e.g. .gitignore templates), by command name
        self._choices_cache: Dict[str, List[str]] = {}
        self._repo_names: List[str] = []
        self._repo_boxes: List[ttk.Combobox] = []
        # Called with the result of the running job (bulk: ask before applying the preview)
        self._after_job = None
        self._cancel_event = threading.Event()
        self._text_widgets: List[tk.Widget] = []
        self.theme = llm._setting("GUI_THEME") if llm._setting("GUI_THEME") in THEMES else "light"
        # Per-tab state: the selected command and its form widgets
        self.tab_state: Dict[str, Dict[str, Any]] = {}
        self.input_widgets: Dict[str, Any] = {}
        # Assistant: its own event loop thread so the agent keeps its session memory
        self._agent = None
        self._agent_loop: Optional[asyncio.AbstractEventLoop] = None
        self._agent_busy = False
        self._plan_reply: Optional["queue.Queue"] = None

        self._build_ui()
        self._apply_theme()
        self.after(100, self._process_events)
        if self.token:
            self.status_var.set("Checking saved login…")
            self._run_in_thread(self._check_saved_token, self.token)
        else:
            self._update_status()

    def destroy(self):
        log.removeHandler(self._log_handler)
        if self._agent_loop is not None:
            self._agent_loop.call_soon_threadsafe(self._agent_loop.stop)
        super().destroy()

    # -------------------------------------------------------------------
    # UI construction
    # -------------------------------------------------------------------
    def _build_ui(self):
        top = ttk.Frame(self, padding=(12, 8))
        top.pack(fill="x")
        self._top_bar = top
        ttk.Label(top, text="GitHub Automation", style="Title.TLabel").pack(side="left")
        self.logout_btn = ttk.Button(top, text="LOGOUT", command=self._logout)
        self.logout_btn.pack(side="right", padx=4)
        self.login_btn = ttk.Button(top, text="LOGIN", command=self._start_login)
        self.login_btn.pack(side="right", padx=4)
        ttk.Button(top, text="Settings", command=self._open_settings).pack(side="right", padx=4)
        self.theme_btn = ttk.Button(top, text="", width=12, command=self._toggle_theme)
        self.theme_btn.pack(side="right", padx=4)

        # Shown only while a login is in progress
        self.code_frame = ttk.Frame(self, padding=(12, 0))
        self.code_var = tk.StringVar()
        ttk.Label(self.code_frame, text="Enter this code in the browser:").pack(side="left", padx=5)
        ttk.Label(self.code_frame, textvariable=self.code_var, style="Code.TLabel").pack(side="left", padx=10)
        ttk.Button(self.code_frame, text="Copy code", command=self._copy_code).pack(side="left", padx=5)
        self.reopen_btn = ttk.Button(self.code_frame, text="Open browser again")
        self.reopen_btn.pack(side="left", padx=5)

        # Status bar: who is logged in, token scopes, Groq model, API calls left
        self.status_var = tk.StringVar()
        ttk.Label(self, textvariable=self.status_var, style="Status.TLabel", anchor="w",
                  padding=(12, 4)).pack(side="bottom", fill="x")

        panes = ttk.PanedWindow(self, orient="vertical")
        panes.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        self.tabs = ttk.Notebook(panes)
        panes.add(self.tabs, weight=3)
        for group in GROUPS:
            self._build_group_tab(group)
        self._build_assistant_tab()
        self.tabs.bind("<<NotebookTabChanged>>", self._tab_changed)

        bottom = ttk.Frame(panes)
        panes.add(bottom, weight=2)
        self._build_results(bottom)
        self._tab_changed()

    def _build_group_tab(self, group: str):
        page = ttk.Frame(self.tabs, padding=6)
        self.tabs.add(page, text=group)
        commands = commands_in(group)
        state: Dict[str, Any] = {"command": tk.StringVar(value=commands[0].name), "widgets": {}}
        self.tab_state[group] = state

        left = ttk.Frame(page)
        left.pack(side="left", fill="y", padx=(0, 8))
        listbox = tk.Listbox(left, exportselection=False, width=28, activestyle="none")
        for command in commands:
            listbox.insert(tk.END, ("⚠ " if command.destructive else "   ") + command.name)
        listbox.selection_set(0)
        listbox.pack(fill="y", expand=True)
        listbox.bind("<<ListboxSelect>>", lambda _e, g=group, lb=listbox, cs=commands: self._select_command(
            g, cs[lb.curselection()[0]].name) if lb.curselection() else None)
        state["listbox"] = listbox
        self._text_widgets.append(listbox)

        right = ttk.Frame(page)
        right.pack(side="left", fill="both", expand=True)
        state["help"] = tk.StringVar()
        ttk.Label(right, textvariable=state["help"], style="Muted.TLabel", wraplength=900).pack(fill="x")

        # Scrollable form
        holder = ttk.Frame(right)
        holder.pack(fill="both", expand=True, pady=4)
        canvas = tk.Canvas(holder, highlightthickness=0)
        scroll = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        form = ttk.Frame(canvas)
        form.bind("<Configure>", lambda _e, c=canvas: c.configure(scrollregion=c.bbox("all")))
        window = canvas.create_window((0, 0), window=form, anchor="nw")
        canvas.bind("<Configure>", lambda e, c=canvas, w=window: c.itemconfigure(w, width=e.width))
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        canvas.bind("<Enter>", lambda _e, c=canvas: c.bind_all("<MouseWheel>", lambda ev: c.yview_scroll(
            int(-ev.delta / 120), "units")))
        canvas.bind("<Leave>", lambda _e, c=canvas: c.unbind_all("<MouseWheel>"))
        state["form"], state["canvas"] = form, canvas
        self._text_widgets.append(canvas)

        buttons = ttk.Frame(right)
        buttons.pack(fill="x", pady=(4, 0))
        state["run_btn"] = ttk.Button(buttons, text="Run", style="Accent.TButton",
                                      command=lambda g=group: self._run_command(g))
        state["run_btn"].pack(side="left")
        state["cancel_btn"] = ttk.Button(buttons, text="Cancel", command=self._cancel_job, state="disabled")
        state["cancel_btn"].pack(side="left", padx=6)
        state["dry_run"] = tk.BooleanVar(value=False)
        state["dry_check"] = ttk.Checkbutton(buttons, text="Dry run (show what would change)", variable=state["dry_run"])
        state["dry_check"].pack(side="left", padx=12)
        self._build_form(group)

    def _build_assistant_tab(self):
        page = ttk.Frame(self.tabs, padding=6)
        self.tabs.add(page, text=ASSISTANT)
        left = ttk.Frame(page)
        left.pack(side="left", fill="both", expand=True)
        self.chat = scrolledtext.ScrolledText(left, wrap="word", height=12, state="disabled", font=("Segoe UI", 10))
        self.chat.pack(fill="both", expand=True)
        self._link_tags(self.chat)
        self.chat.tag_configure("user", font=("Segoe UI", 10, "bold"))
        self._text_widgets.append(self.chat)
        row = ttk.Frame(left)
        row.pack(fill="x", pady=(6, 0))
        self.chat_input = tk.Text(row, height=3, wrap="word", font=("Segoe UI", 10))
        self.chat_input.pack(side="left", fill="x", expand=True)
        self.chat_input.bind("<Control-Return>", lambda _e: (self._send_request(), "break")[1])
        self._text_widgets.append(self.chat_input)
        self.send_btn = ttk.Button(row, text="Send", style="Accent.TButton", command=self._send_request)
        self.send_btn.pack(side="left", padx=6)
        ttk.Label(left, text='Example: "create repo todo-app with a Python gitignore, MIT license, python CI and an '
                            'issue for the login page" (Ctrl+Enter sends)', style="Muted.TLabel").pack(fill="x")

        right = ttk.LabelFrame(page, text="Plan", padding=6)
        right.pack(side="left", fill="both", padx=(8, 0))
        self.plan_tree = ttk.Treeview(right, columns=("tool", "status", "detail"), show="headings", height=10)
        for column, width in (("tool", 160), ("status", 90), ("detail", 280)):
            self.plan_tree.heading(column, text=column.capitalize())
            self.plan_tree.column(column, width=width, stretch=column == "detail")
        self.plan_tree.pack(fill="both", expand=True)
        buttons = ttk.Frame(right)
        buttons.pack(fill="x", pady=(6, 0))
        self.approve_btn = ttk.Button(buttons, text="Approve", style="Accent.TButton",
                                      command=lambda: self._answer_plan("approve"))
        self.edit_btn = ttk.Button(buttons, text="Edit…", command=self._edit_plan)
        self.reject_btn = ttk.Button(buttons, text="Cancel", command=lambda: self._answer_plan("cancel"))
        for button in (self.approve_btn, self.edit_btn, self.reject_btn):
            button.pack(side="left", padx=3)
            button.state(["disabled"])

    def _build_results(self, parent):
        header = ttk.Frame(parent)
        header.pack(fill="x")
        self.result_title = tk.StringVar(value="Output")
        ttk.Label(header, textvariable=self.result_title, style="Heading.TLabel").pack(side="left")
        ttk.Label(header, text="(double-click a row to open it on GitHub)", style="Muted.TLabel").pack(side="left", padx=8)

        self.result_holder = ttk.Frame(parent)
        self.result_holder.pack(fill="both", expand=True)
        self.output_text = scrolledtext.ScrolledText(self.result_holder, wrap="word", height=10, font=("Consolas", 10))
        self._link_tags(self.output_text)
        self._text_widgets.append(self.output_text)
        table_frame = ttk.Frame(self.result_holder)
        self.table = ttk.Treeview(table_frame, show="headings")
        ys = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
        xs = ttk.Scrollbar(table_frame, orient="horizontal", command=self.table.xview)
        self.table.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        ys.pack(side="right", fill="y")
        xs.pack(side="bottom", fill="x")
        self.table.pack(fill="both", expand=True)
        self.table.bind("<Double-1>", self._open_row)
        self.table_frame = table_frame
        self._row_urls: Dict[str, str] = {}
        self.output_text.pack(fill="both", expand=True)

        log_frame = ttk.LabelFrame(parent, text="Activity log")
        log_frame.pack(fill="x", pady=(6, 0))
        self.log_text = scrolledtext.ScrolledText(log_frame, wrap="none", height=4, font=("Consolas", 9), state="disabled")
        self.log_text.pack(fill="x")
        self._text_widgets.append(self.log_text)

    def _link_tags(self, widget: tk.Text):
        widget.tag_configure("link", underline=True)
        widget.tag_bind("link", "<Enter>", lambda _e: widget.configure(cursor="hand2"))
        widget.tag_bind("link", "<Leave>", lambda _e: widget.configure(cursor=""))

        def click(event):
            index = widget.index(f"@{event.x},{event.y}")
            ranges = widget.tag_ranges("link")
            for start, end in zip(ranges[0::2], ranges[1::2]):
                if widget.compare(start, "<=", index) and widget.compare(index, "<", end):
                    self._open_url(widget.get(start, end))
                    return

        widget.tag_bind("link", "<Button-1>", click)

    @staticmethod
    def _insert_with_links(widget: tk.Text, text: str, *tags: str):
        position = 0
        for match in URL.finditer(text):
            widget.insert(tk.END, text[position:match.start()], tags)
            widget.insert(tk.END, match.group(0), tags + ("link",))
            position = match.end()
        widget.insert(tk.END, text[position:], tags)

    @staticmethod
    def _open_url(url: str):
        try:
            open_in_chrome(url)
        except Exception:
            webbrowser.open_new_tab(url)

    # -------------------------------------------------------------------
    # Theme and status
    # -------------------------------------------------------------------
    def _apply_theme(self):
        colors = THEMES[self.theme]
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        bg, fg, field, accent = colors["bg"], colors["fg"], colors["field"], colors["accent"]
        self.configure(background=bg)
        style.configure(".", background=bg, foreground=fg, fieldbackground=field, bordercolor=colors["border"],
                        lightcolor=bg, darkcolor=bg, troughcolor=bg, insertcolor=fg)
        style.configure("TEntry", fieldbackground=field, foreground=fg)
        style.configure("TCombobox", fieldbackground=field, foreground=fg, arrowcolor=fg)
        style.map("TCombobox", fieldbackground=[("readonly", field)], foreground=[("readonly", fg)])
        style.configure("TSpinbox", fieldbackground=field, foreground=fg, arrowcolor=fg)
        style.configure("TNotebook", background=bg)
        style.configure("TNotebook.Tab", background=bg, foreground=fg, padding=(12, 4))
        style.map("TNotebook.Tab", background=[("selected", field)], foreground=[("selected", accent)])
        style.configure("Treeview", background=field, fieldbackground=field, foreground=fg)
        style.map("Treeview", background=[("selected", colors["select"])], foreground=[("selected", fg)])
        style.configure("Treeview.Heading", background=bg, foreground=fg)
        style.configure("TButton", padding=(10, 4))
        style.configure("Accent.TButton", foreground=accent)
        style.configure("Title.TLabel", font=("Segoe UI", 16, "bold"), foreground=accent)
        style.configure("Heading.TLabel", font=("Segoe UI", 10, "bold"))
        style.configure("Muted.TLabel", foreground=colors["muted"])
        style.configure("Status.TLabel", foreground=colors["muted"], background=field)
        style.configure("Code.TLabel", font=("Consolas", 20, "bold"), foreground=accent)
        self._theme_plain_widgets()
        self.theme_btn.configure(text="🌙 Dark" if self.theme == "light" else "☀ Light")

    def _theme_plain_widgets(self):
        """Tk (non-ttk) widgets do not follow the ttk style; colour them directly."""
        colors = THEMES[self.theme]
        self._text_widgets = [w for w in self._text_widgets if w.winfo_exists()]
        for widget in self._text_widgets:
            options: Dict[str, Any] = {"background": colors["field"], "highlightbackground": colors["border"]}
            if not isinstance(widget, tk.Canvas):
                options.update(foreground=colors["fg"], selectbackground=colors["select"], selectforeground=colors["fg"])
            if isinstance(widget, tk.Text):
                options["insertbackground"] = colors["fg"]
                widget.tag_configure("link", foreground=colors["accent"])
            widget.configure(**options)

    def _toggle_theme(self):
        self.theme = "dark" if self.theme == "light" else "light"
        set_env_value("GUI_THEME", self.theme)
        self._apply_theme()

    def _update_status(self):
        key = "" if llm._setting("GROQ_API_KEY") else " (no API key)"
        parts = [f"👤 {self.username or 'not logged in'}"]
        if self.username:
            parts.append("🔑 scopes: " + (", ".join(self.scopes) if self.scopes else "not reported"))
        parts.append(f"🤖 Groq: {llm.get_model()}{key}")
        if self.rate:
            parts.append(f"⏱ API calls left: {self.rate}")
        self.status_var.set("     ".join(parts))

    # -------------------------------------------------------------------
    # Login / logout
    # -------------------------------------------------------------------
    def _run_in_thread(self, func, *args):
        def worker():
            try:
                func(*args)
            except Exception as exc:
                self._events.put(("error", describe_error(exc)))
        threading.Thread(target=worker, daemon=True).start()

    def _check_saved_token(self, token):
        async def status():
            mcp = MCPServer(token=token)
            try:
                return await mcp.auth_status(NoInput()), mcp.client.rate_remaining, mcp.client.rate_limit
            finally:
                await mcp.close()

        try:
            info, remaining, limit = asyncio.run(status())
        except GitHubAPIError as exc:
            if exc.status_code == 401:
                self._events.put(("token_invalid",))
                return
            raise
        scopes = info["scopes"] if isinstance(info["scopes"], list) else None
        self._events.put(("logged_in", token, info["login"], scopes, remaining, limit))

    def _login_flow(self):
        device_data = request_device_code()
        self._events.put(("code", device_data))
        open_in_chrome(device_data["verification_uri"])
        token = poll_for_token(device_data)
        self._check_saved_token(token)

    def _start_login(self):
        self.login_btn.state(["disabled"])
        self.status_var.set("Getting login code from GitHub…")
        self._run_in_thread(self._login_flow)

    def _copy_code(self):
        self.clipboard_clear()
        self.clipboard_append(self.code_var.get())

    def _logout(self):
        clear_token()
        self.token, self.username, self.scopes, self.rate = None, None, None, None
        self.code_frame.pack_forget()
        self._repo_names = []
        self._reset_agent()
        self._update_status()
        self.status_var.set(self.status_var.get() + "     Logged out – click LOGIN to sign in again")

    def _load_repo_names(self):
        if not self.token:
            return
        token = self.token

        async def fetch():
            mcp = MCPServer(token=token)
            try:
                return await mcp.list_repos(ListReposInput(limit=300))
            finally:
                await mcp.close()

        def worker():
            try:
                repos = asyncio.run(fetch())
            except Exception as exc:
                log.info("Could not load your repositories: %s", exc)
                return
            self._events.put(("repos", sorted({r.name for r in repos}, key=str.lower)))

        threading.Thread(target=worker, daemon=True).start()

    # -------------------------------------------------------------------
    # Event loop bridge
    # -------------------------------------------------------------------
    def _process_events(self):
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                break
            try:
                self._handle_event(event)
            except Exception:
                log.exception("GUI event failed: %s", event[0])
        self.after(100, self._process_events)

    def _handle_event(self, event):
        kind = event[0]
        if kind == "code":
            device_data = event[1]
            self.code_var.set(device_data["user_code"])
            self.reopen_btn.configure(command=lambda: open_in_chrome(device_data["verification_uri"]))
            self.code_frame.pack(fill="x", after=self._top_bar)
            self._copy_code()
            self.status_var.set("Code copied – paste it in the browser and click Authorize…")
        elif kind == "logged_in":
            _, self.token, self.username, self.scopes, remaining, limit = event
            self.rate = f"{remaining}/{limit}" if remaining is not None else None
            self.code_frame.pack_forget()
            self.login_btn.state(["!disabled"])
            self._update_status()
            if self.scopes is not None:
                missing = {"repo", "delete_repo", "workflow"} - set(self.scopes)
                if missing:
                    log.info("Your login lacks the scopes %s – log out and log in again to grant them",
                             ", ".join(sorted(missing)))
            # Fill owner fields and dropdowns that need GitHub data now that we can call it
            for group in GROUPS:
                self._build_form(group)
            self._load_repo_names()
        elif kind == "token_invalid":
            self.token = None
            self._update_status()
            self.status_var.set("Saved login expired – click LOGIN")
        elif kind == "repos":
            self._repo_names = event[1]
            for box in self._repo_boxes:
                if box.winfo_exists():
                    box.configure(values=self._repo_names)
        elif kind == "rate":
            self.rate = event[1]
            self._update_status()
        elif kind == "enhanced":
            prompt_box = self.input_widgets.get("user_prompt")
            if isinstance(prompt_box, tk.Text) and prompt_box.winfo_exists():
                prompt_box.delete("1.0", tk.END)
                prompt_box.insert("1.0", event[1])
            self._show_text("✨ Prompt enhanced (see the prompt box).\n⏳ Reading the repo and writing README files with AI… "
                            "this can take a minute.")
        elif kind == "job_done":
            self._set_running(False)
            if event[1] == "logout":
                self._logout()
            self._show_result(event[1], event[2])
            then, self._after_job = self._after_job, None
            if then is not None:
                then(event[2])
        elif kind == "job_error":
            self._set_running(False)
            self._after_job = None
            self._show_text(f"❌ {event[1]}")
            messagebox.showerror("Error", event[1])
        elif kind == "log":
            self.log_text.configure(state="normal")
            self.log_text.insert(tk.END, event[1] + "\n")
            self.log_text.see(tk.END)
            self.log_text.configure(state="disabled")
        elif kind == "choices":
            self._choices_cache[event[1]] = event[2]
            for box in event[3]:
                if box.winfo_exists():
                    box.configure(values=event[2])
        elif kind == "chat":
            self._chat(event[1], event[2])
        elif kind == "plan_progress":
            self._plan_progress(*event[1:])
        elif kind == "agent_ui":
            self._agent_question(event[1], event[2], event[3])
        elif kind == "agent_done":
            self._agent_busy = False
            self.send_btn.state(["!disabled"])
            if event[1]:
                self._chat("assistant", f"❌ {event[1]}")
            self._load_rate()
        elif kind == "error":
            self.code_frame.pack_forget()
            self.login_btn.state(["!disabled"])
            if not self.token:
                self.status_var.set("Login failed")
            messagebox.showerror("Error", event[1])

    # -------------------------------------------------------------------
    # Forms – built from the command's input model
    # -------------------------------------------------------------------
    def _current_group(self) -> Optional[str]:
        try:
            text = self.tabs.tab(self.tabs.select(), "text")
        except tk.TclError:
            return None
        return text if text in self.tab_state else None

    def _tab_changed(self, _event=None):
        group = self._current_group()
        if group:
            self.input_widgets = self.tab_state[group]["widgets"]

    def _select_command(self, group: str, name: str):
        self.tab_state[group]["command"].set(name)
        self._build_form(group)

    def _load_choices(self, source: str, box):
        """Fill an editable dropdown from a list command (e.g. list_licenses) in the background."""
        if source in self._choices_cache:
            box.configure(values=self._choices_cache[source])
            return
        if not self.token:
            return  # loaded after login
        token, command = self.token, get_command(source)

        async def fetch():
            mcp = MCPServer(token=token)
            try:
                return await execute(mcp, command, NoInput())
            finally:
                await mcp.close()

        def worker():
            try:
                items = asyncio.run(fetch())
            except Exception as exc:
                log.info("Could not load %s: %s", source, exc)
                return
            # Licenses come back as objects – their key is what create_repo takes
            values = [item if isinstance(item, str) else item.key for item in items]
            self._events.put(("choices", source, values, [box]))

        threading.Thread(target=worker, daemon=True).start()

    def _build_form(self, group: str):
        state = self.tab_state[group]
        form = state["form"]
        for widget in form.winfo_children():
            widget.destroy()
        widgets: Dict[str, Any] = {}
        state["widgets"] = widgets
        if self._current_group() == group:
            self.input_widgets = widgets
        command = get_command(state["command"].get())
        flags = []
        if command.destructive:
            flags.append("⚠️ destructive – asks you to confirm")
        if command.preview:
            flags.append("previews first; untick Dry run to apply after the preview")
        if command.follow_up:
            flags.append(f"shows a draft, then offers {command.follow_up}")
        state["help"].set(command.description + (("   •  " + "   •  ".join(flags)) if flags else ""))
        # Bulk commands preview by default; a dry run means nothing for read-only commands
        state["dry_run"].set(command.preview)
        state["dry_check"].state(["!disabled"] if command.writes else ["disabled"])

        def labelled_row(label, fill="x", expand=False):
            frame = ttk.Frame(form)
            frame.pack(fill=fill, expand=expand, pady=2, padx=4)
            ttk.Label(frame, text=label, width=34).pack(side="left", anchor="n")
            return frame

        def add_entry(label, var_name, default="", show=""):
            entry = ttk.Entry(labelled_row(label), show=show)
            entry.pack(side="left", fill="x", expand=True)
            entry.insert(0, default)
            widgets[var_name] = entry

        def add_checkbox(label, var_name, default=False):
            var = tk.BooleanVar(value=default)
            ttk.Checkbutton(form, text=label, variable=var).pack(anchor="w", pady=2, padx=4)
            widgets[var_name] = var

        def browse(entry):
            path = filedialog.askopenfilename(parent=self)
            if path:
                entry.delete(0, tk.END)
                entry.insert(0, path)

        default_private = (llm._setting("DEFAULT_VISIBILITY") or "public").lower() == "private"
        for spec in field_specs(command.input_model):
            if command.preview and spec.name in PREVIEW_FIELDS:
                continue
            if spec.kind == "bool":
                default = default_private if (command.name == "create_repo" and spec.name == "private") else spec.gui_default
                add_checkbox(spec.label, spec.name, default=bool(default))
            elif spec.name == "owner" and spec.kind == "str":
                add_entry(spec.label, spec.name, default=self.username or "")
            elif spec.name == "repo" and spec.kind == "str":
                row = labelled_row(spec.label)
                box = ttk.Combobox(row, values=self._repo_names)
                box.pack(side="left", fill="x", expand=True)
                ttk.Button(row, text="⟳", width=3, command=self._load_repo_names).pack(side="left", padx=4)
                self._repo_boxes = [b for b in self._repo_boxes if b.winfo_exists()] + [box]
                widgets[spec.name] = box
            elif spec.choices_from:
                # Editable: the list loads from GitHub, but any name can be typed
                box = ttk.Combobox(labelled_row(spec.label))
                box.pack(side="left", fill="x", expand=True)
                if spec.default:
                    box.set(str(spec.default))
                widgets[spec.name] = box
                self._load_choices(spec.choices_from, box)
            elif spec.file:
                row = labelled_row(spec.label)
                entry = ttk.Entry(row)
                entry.pack(side="left", fill="x", expand=True)
                ttk.Button(row, text="Browse…", command=lambda e=entry: browse(e)).pack(side="left", padx=5)
                widgets[spec.name] = entry
            elif spec.kind == "int" and not spec.nullable:
                box = ttk.Spinbox(labelled_row(spec.label), from_=0, to=1_000_000, increment=1, width=12)
                box.pack(side="left")
                box.set(str(spec.default if spec.default is not None else 0))
                widgets[spec.name] = box
            elif spec.kind == "list":
                add_entry(spec.label + " (comma-separated)", spec.name, default=", ".join(spec.default or []))
            elif spec.choices:
                # An empty choice means "leave unchanged"
                values = ([""] if spec.nullable else []) + spec.choices
                box = ttk.Combobox(labelled_row(spec.label), values=values, state="readonly")
                box.pack(side="left", fill="x", expand=True)
                box.set("" if spec.default is None else str(spec.default))
                widgets[spec.name] = box
            elif spec.multiline:
                # File content gets a bigger editor box that does not wrap lines
                editor = spec.name == "content"
                box = scrolledtext.ScrolledText(labelled_row(spec.label, "both", True), wrap="none" if editor else "word",
                                                height=12 if editor else 4, font=("Consolas", 10), undo=editor)
                box.pack(side="left", fill="both", expand=True)
                if spec.kind == "json" and spec.default not in (None, {}, []):
                    box.insert("1.0", json.dumps(spec.default))
                elif isinstance(spec.default, str) and spec.default:
                    box.insert("1.0", spec.default)
                widgets[spec.name] = box
                self._text_widgets.append(box)
            else:
                add_entry(spec.label, spec.name, default="" if spec.default is None else str(spec.default),
                          show="*" if spec.secret else "")
            if spec.name in PROMPT_FIELDS:
                add_entry("Groq API key (for AI)", "groq_key", default=llm._setting("GROQ_API_KEY") or "", show="*")
                if command.name == "generate_readmes":
                    add_checkbox("Enhance prompt with AI", "enhance", default=True)
        self._theme_plain_widgets()

    def _collect(self, command, widgets: Optional[Dict[str, Any]] = None) -> dict:
        widgets = self.input_widgets if widgets is None else widgets
        data = {}
        for spec in field_specs(command.input_model):
            w = widgets.get(spec.name)
            if w is None:
                continue
            if isinstance(w, tk.BooleanVar):
                data[spec.name] = w.get()
                continue
            if isinstance(w, tk.Text):
                value = w.get("1.0", "end-1c")
                # File content is written exactly as typed; other boxes are trimmed
                if spec.name != "content":
                    value = value.strip()
            else:
                value = w.get().strip()
            # Empty means "use the default" / "keep as is"
            if value.strip():
                data[spec.name] = value
        return data

    # -------------------------------------------------------------------
    # Running commands (always in a thread – API and LLM calls take a while)
    # -------------------------------------------------------------------
    def _ensure_groq_key(self, typed: str = "") -> bool:
        """Save a key typed in the form; warn (never fail silently) if there is none."""
        if typed and typed != (llm._setting("GROQ_API_KEY") or ""):
            set_env_value("GROQ_API_KEY", typed)
            log.info("Saved new GROQ_API_KEY to .env")
            self._update_status()
        if llm._setting("GROQ_API_KEY"):
            return True
        log.info("Run blocked: no GROQ_API_KEY")
        messagebox.showwarning(
            "Groq API key needed",
            "This needs a free Groq API key.\n\n"
            "1. Open https://console.groq.com/keys and create a key\n"
            "2. Paste it in Settings (or the 'Groq API key' field) and try again",
        )
        return False

    def _progress_text(self, command, payload, enhance: bool, dry_run: bool) -> str:
        if dry_run:
            return f"🔎 Dry run of {command.name}…"
        if enhance:
            return "⏳ Reading the repo and enhancing your prompt…"
        if command.name == "generate_readmes":
            if payload.user_prompt:
                return "⏳ Reading the repo and writing README files with AI… this can take a minute."
            return "⏳ Generating template README files…"
        if command.name == "create_repo" and payload.auto_init:
            return "⏳ Creating the repository and writing its README" + (" with AI…" if _ai_prompt(payload) else "…")
        if command.preview:
            return f"⏳ {command.name}: checking each repository… (Cancel stops between repositories)"
        return f"⏳ Running {command.name}…"

    def _set_running(self, running: bool):
        for state in self.tab_state.values():
            state["run_btn"].state(["disabled"] if running else ["!disabled"])
            state["cancel_btn"].state(["!disabled"] if running else ["disabled"])

    def _cancel_job(self):
        self._cancel_event.set()
        log.info("Cancel requested – bulk jobs stop before the next repository")

    def _start_job(self, command, payload, enhance: bool = False, dry_run: bool = False):
        self._set_running(True)
        self._cancel_event.clear()
        self._show_text(self._progress_text(command, payload, enhance, dry_run))
        token = self.token

        async def job():
            mcp = MCPServer.offline() if command.local else MCPServer(token=token)
            mcp.cancel_event = self._cancel_event
            try:
                if enhance:
                    payload.user_prompt = await mcp.enhance_readme_prompt(payload)
                    self._events.put(("enhanced", payload.user_prompt))
                return await execute(mcp, command, payload, dry_run=dry_run)
            finally:
                if mcp.client is not None and mcp.client.rate_remaining is not None:
                    self._events.put(("rate", f"{mcp.client.rate_remaining}/{mcp.client.rate_limit}"))
                await mcp.close()

        def worker():
            # Secret values are masked; prompts can be long, so only whether there was one
            logged = {k: v for k, v in safe_dump(payload).items() if k not in PROMPT_FIELDS}
            log.info("Run started: %s %s enhance=%s dry_run=%s", command.name, logged, enhance, dry_run)
            try:
                result = asyncio.run(job())
                log.info("Run finished: %s", command.name)
                self._events.put(("job_done", command.name, result))
            except Exception as exc:
                log.exception("Run failed: %s", command.name)
                self._events.put(("job_error", str(exc) or type(exc).__name__))

        threading.Thread(target=worker, daemon=True).start()

    def _run_command(self, group: str):
        state = self.tab_state[group]
        command = get_command(state["command"].get())
        log.info("Run clicked: %s", command.name)
        if not self.token and not command.local:
            log.info("Run blocked: not logged in")
            messagebox.showwarning("Login required", "Please click LOGIN first.")
            return
        widgets = state["widgets"]
        typed_key = widgets["groq_key"].get().strip() if "groq_key" in widgets else ""
        try:
            payload = build_payload(command, self._collect(command, widgets))
        except ValidationError as exc:
            messagebox.showwarning("Missing or invalid input", format_validation_error(exc))
            return
        except ValueError as exc:  # e.g. invalid JSON in a JSON field
            messagebox.showwarning("Invalid input", str(exc))
            return
        dry_run = bool(state["dry_run"].get()) and command.writes

        if command.name == "generate_readmes" and not payload.user_prompt:
            # Template mode is all about folder READMEs; in AI mode it's opt-in.
            payload.folder_readmes = True
        if not dry_run and _ai_prompt(payload) and not self._ensure_groq_key(typed_key):
            return
        if command.preview:
            self._start_preview(command, payload, apply_after=not dry_run)
            return
        if command.destructive and not dry_run:
            if not getattr(payload, "confirm", True):
                title = command.input_model.model_fields["confirm"].title
                messagebox.showwarning("Confirm", f"Tick '{title}' to run this command.")
                return
            action = confirm_message(command, payload)
            if not messagebox.askyesno("Are you sure?", f"{action}?\n\nThis cannot be undone. Continue?", icon="warning"):
                log.info("Cancelled at confirmation: %s", action)
                return
        enhance = (not dry_run and command.name == "generate_readmes" and bool(payload.user_prompt)
                   and widgets["enhance"].get())
        self._start_job(command, payload, enhance, dry_run=dry_run)

    def _start_preview(self, command, payload, apply_after: bool):
        """Bulk commands always run as a dry run first; with 'Dry run' unticked, ask before applying."""
        def ask_to_apply(preview):
            changes = [r.repo for r in preview.results if r.status == "would change"]
            if not apply_after or not changes:
                return
            listed = "\n".join(changes[:25]) + (f"\n… and {len(changes) - 25} more" if len(changes) > 25 else "")
            if messagebox.askyesno("Apply changes?", f"{confirm_message(command, payload)}?\n\n{len(changes)} "
                                   f"repositories:\n{listed}", icon="warning"):
                self._start_job(command, payload.model_copy(update={
                    "dry_run": False, "confirm": True, "repos": changes, "all_repos": False}))
            else:
                log.info("Cancelled after preview: %s", command.name)

        self._after_job = ask_to_apply
        self._start_job(command, payload.model_copy(update={"dry_run": True, "confirm": False}))

    # -------------------------------------------------------------------
    # Results: tables for lists, text for single items, clickable links
    # -------------------------------------------------------------------
    def _show_text(self, text: str, title: str = "Output"):
        self.result_title.set(title)
        self.table_frame.pack_forget()
        self.output_text.pack(fill="both", expand=True)
        self.output_text.configure(state="normal")
        self.output_text.delete("1.0", tk.END)
        self._insert_with_links(self.output_text, text)

    def _show_table(self, rows: List[Dict[str, Any]], title: str):
        self.result_title.set(title)
        self.output_text.pack_forget()
        self.table_frame.pack(fill="both", expand=True)
        self.table.delete(*self.table.get_children())
        columns: List[str] = []
        for row in rows[:50]:
            columns += [k for k in row if k not in columns]
        self.table.configure(columns=columns)
        # Wide enough for the header and the first rows' values (measured in the real font), capped
        font = tkfont.nametofont("TkDefaultFont")
        for column in columns:
            self.table.heading(column, text=column)
            texts = [column] + [cell(row.get(column)) for row in rows[:50]]
            width = max(font.measure(t) for t in texts) + 24
            self.table.column(column, width=max(70, min(380, width)), stretch=False)
        self._row_urls = {}
        for row in rows[:MAX_TABLE_ROWS]:
            item = self.table.insert("", tk.END, values=[cell(row.get(c)) for c in columns])
            url = first_url(row)
            if url:
                self._row_urls[item] = url

    def _open_row(self, _event=None):
        item = self.table.focus()
        if item in self._row_urls:
            self._open_url(self._row_urls[item])

    def _show_result(self, name: str, result):
        data = to_jsonable(result)
        text = json.dumps(data, indent=2, ensure_ascii=False, default=str)
        rows = table_rows(result)
        if name == "read_file":
            self._show_text(f"── {result.path} ({result.size:,} bytes, sha {result.sha[:7]}) ──\n\n{result.content}",
                            result.path)
        elif isinstance(data, dict) and data.get("dry_run") is True and "would" in data:
            # A dry run is a description, not the command's result: no result dialogs or follow-ups
            self._show_text("🔎 Dry run – nothing was changed.\n\n" + text, f"{name} (dry run)")
            return
        elif rows is not None:
            title = f"{name}: {len(rows)} row(s)"
            if isinstance(data, dict) and isinstance(data.get("summary"), dict):
                mode = "preview" if data.get("dry_run") else "applied"
                title += f" – {mode}: " + ", ".join(f"{k} {v}" for k, v in data["summary"].items())
            if isinstance(data, dict) and data.get("files"):
                title += "   saved: " + ", ".join(data["files"])
            if isinstance(data, dict) and isinstance(data.get("path"), str):
                title += f"   saved: {data['path']}"
            self._show_table(rows, title)
        else:
            self._show_text(text or "(empty)", name)
        if name == "generate_readmes":
            self._readme_dialog(result)
        elif name == "create_repo":
            self._create_repo_dialog(result)
        self._offer_follow_up(name, result)

    def _readme_dialog(self, result):
        note = f"\n\n{result.note}" if result.note else ""
        if result.pr_url:
            messagebox.showinfo("Done", f"Created {len(result.created_files)} README file(s) in a Pull Request:\n\n"
                                f"{result.pr_url}\n\nThey appear on your main branch only after you merge the PR.")
        elif result.created_files:
            messagebox.showinfo("Done", "Committed README file(s) to the branch:\n\n" + "\n".join(result.created_files) + note)
        else:
            messagebox.showwarning("Nothing written", "No README was created.\n\n" + (
                "All of these already exist: " + ", ".join(result.skipped_files) + "\nTick 'Overwrite existing' to replace them."
                if result.skipped_files else
                "No folder with code files was found. Write a README prompt to get a root README."
            ))

    def _create_repo_dialog(self, result):
        lines = [f"Repository created:\n{result.html_url or result.repo.name}"]
        if result.readme:
            lines.append(f"README: {result.readme} committed.")
        if result.readme_note:
            lines.append(f"Note: {result.readme_note}")
        if result.extra_files:
            lines.append("Also added: " + ", ".join(result.extra_files))
        if result.readme_error or result.extra_files_error:
            if result.readme_error:
                lines.append(f"README could not be written: {result.readme_error}")
            if result.extra_files_error:
                lines.append(f"File could not be added: {result.extra_files_error}")
            messagebox.showwarning("Repository created with problems", "\n\n".join(lines))
        else:
            messagebox.showinfo("Done", "\n\n".join(lines))
        self._load_repo_names()

    def _offer_follow_up(self, name: str, result):
        """After an AI draft (issue, PR description, review, release notes) ask before creating anything from it."""
        follow = follow_up_for(get_command(name), result)
        if follow is None:
            return
        command, args = follow
        preview = "\n".join(f"{k}: {v}" for k, v in args.items() if k not in ("owner", "repo"))
        if len(preview) > 1500:
            preview = preview[:1500] + "\n… (see the Output box for the full text)"
        if messagebox.askyesno(f"Run {command.name}?", f"Run {command.name} on {args.get('owner')}/{args.get('repo')} "
                               f"with this draft?\n\n{preview}"):
            self._start_job(command, build_payload(command, args))

    # -------------------------------------------------------------------
    # Settings
    # -------------------------------------------------------------------
    def _open_settings(self):
        dialog = tk.Toplevel(self)
        dialog.title("Settings")
        dialog.transient(self)
        dialog.configure(background=THEMES[self.theme]["bg"])
        body = ttk.Frame(dialog, padding=14)
        body.pack(fill="both", expand=True)

        def row(label, widget_factory):
            frame = ttk.Frame(body)
            frame.pack(fill="x", pady=4)
            ttk.Label(frame, text=label, width=22).pack(side="left")
            widget = widget_factory(frame)
            widget.pack(side="left", fill="x", expand=True)
            return widget

        key = row("Groq API key", lambda f: ttk.Entry(f, show="*", width=48))
        key.insert(0, llm._setting("GROQ_API_KEY") or "")
        model = row("Groq model", lambda f: ttk.Combobox(f, values=sorted({llm.DEFAULT_MODEL, llm.get_model()}), width=46))
        model.set(llm.get_model())
        visibility = row("Default visibility", lambda f: ttk.Combobox(f, values=["public", "private"], state="readonly"))
        visibility.set((llm._setting("DEFAULT_VISIBILITY") or "public").lower())
        theme = row("Theme", lambda f: ttk.Combobox(f, values=list(THEMES), state="readonly"))
        theme.set(self.theme)
        ttk.Label(body, text="Saved to .env (never committed). Get a free key at https://console.groq.com/keys",
                  style="Muted.TLabel").pack(fill="x", pady=(6, 10))

        def save():
            if key.get().strip() != (llm._setting("GROQ_API_KEY") or ""):
                set_env_value("GROQ_API_KEY", key.get().strip())
            if model.get().strip():
                set_env_value("GROQ_MODEL", model.get().strip())
            set_env_value("DEFAULT_VISIBILITY", visibility.get())
            if theme.get() != self.theme:
                self.theme = theme.get()
                set_env_value("GUI_THEME", self.theme)
                self._apply_theme()
            log.info("Settings saved")
            self._update_status()
            for group in GROUPS:
                self._build_form(group)
            dialog.destroy()

        def logout():
            if messagebox.askyesno("Log out", "Remove the saved GitHub login from .env?", parent=dialog):
                self._logout()
                dialog.destroy()

        buttons = ttk.Frame(body)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Save", style="Accent.TButton", command=save).pack(side="right")
        ttk.Button(buttons, text="Close", command=dialog.destroy).pack(side="right", padx=6)
        ttk.Button(buttons, text="Log out", command=logout).pack(side="left")
        dialog.settings = {"key": key, "model": model, "visibility": visibility, "theme": theme, "save": save}
        return dialog

    # -------------------------------------------------------------------
    # Assistant
    # -------------------------------------------------------------------
    def _chat(self, who: str, text: str):
        self.chat.configure(state="normal")
        if who == "user":
            self.chat.insert(tk.END, "\nYou: ", ("user",))
            self.chat.insert(tk.END, text + "\n")
        else:
            self._insert_with_links(self.chat, text + "\n")
        self.chat.see(tk.END)
        self.chat.configure(state="disabled")

    def _ensure_agent_loop(self):
        if self._agent_loop is None:
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, daemon=True, name="assistant").start()
            self._agent_loop = loop

    def _reset_agent(self):
        if self._agent is not None and self._agent_loop is not None:
            asyncio.run_coroutine_threadsafe(self._agent.mcp.close(), self._agent_loop)
        self._agent = None

    def _send_request(self):
        text = self.chat_input.get("1.0", "end-1c").strip()
        if not text or self._agent_busy:
            return
        if not self.token:
            messagebox.showwarning("Login required", "Please click LOGIN first.")
            return
        if not self._ensure_groq_key():
            return
        self.chat_input.delete("1.0", tk.END)
        self._chat("user", text)
        self._agent_busy = True
        self.send_btn.state(["disabled"])
        self.plan_tree.delete(*self.plan_tree.get_children())
        self._ensure_agent_loop()
        token = self.token

        async def handle():
            from src.agent import GroqAgent

            if self._agent is None:
                self._agent = GroqAgent(token=token, ui=GuiAgentUI(self))
            return await self._agent.handle(text)

        def done(future):
            error = future.exception()
            self._events.put(("agent_done", (str(error) or type(error).__name__) if error else None))

        asyncio.run_coroutine_threadsafe(handle(), self._agent_loop).add_done_callback(done)

    def _load_rate(self):
        if self._agent is not None and self._agent.mcp.client.rate_remaining is not None:
            client = self._agent.mcp.client
            self.rate = f"{client.rate_remaining}/{client.rate_limit}"
            self._update_status()

    def _agent_question(self, kind: str, data, reply: "queue.Queue"):
        if kind == "ask":
            question, secret = data
            self._chat("assistant", f"❓ {question}")
            reply.put(simpledialog.askstring("Assistant", question, parent=self, show="*" if secret else "") or "")
        elif kind == "review_plan":
            plan, text = data
            self._chat("assistant", text)
            self.plan_tree.delete(*self.plan_tree.get_children())
            for i, step in enumerate(plan.steps, 1):
                self.plan_tree.insert("", tk.END, iid=str(i), values=(f"{i}. {step.tool}", "planned", step.note))
            self._plan_reply = reply
            for button in (self.approve_btn, self.edit_btn, self.reject_btn):
                button.state(["!disabled"])
            self.tabs.select(len(GROUPS))
        elif kind == "preview":
            title, text = data
            reply.put(self._preview_dialog(title, text))
        elif kind == "confirm":
            (message,) = data
            answer = simpledialog.askstring("Confirm destructive action", f"{message}\n\nType YES to confirm:", parent=self)
            reply.put((answer or "").strip().upper() == "YES")

    def _answer_plan(self, answer: str):
        if self._plan_reply is None:
            return
        for button in (self.approve_btn, self.edit_btn, self.reject_btn):
            button.state(["disabled"])
        reply, self._plan_reply = self._plan_reply, None
        self._chat("user", {"approve": "Approved.", "cancel": "Cancelled."}.get(answer, f"Change: {answer}"))
        reply.put(answer)

    def _edit_plan(self):
        change = simpledialog.askstring("Edit plan", "What should change in the plan?", parent=self)
        if change and change.strip():
            self._answer_plan(change.strip())

    def _preview_dialog(self, title: str, text: str) -> bool:
        dialog = tk.Toplevel(self)
        dialog.title(f"Preview – {title}")
        dialog.transient(self)
        box = scrolledtext.ScrolledText(dialog, wrap="word", width=100, height=28, font=("Consolas", 10))
        box.insert("1.0", text)
        box.configure(state="disabled")
        box.pack(fill="both", expand=True, padx=10, pady=10)
        answer = {"ok": False}

        def choose(value):
            answer["ok"] = value
            dialog.destroy()

        buttons = ttk.Frame(dialog, padding=(10, 0, 10, 10))
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Write it", style="Accent.TButton", command=lambda: choose(True)).pack(side="right")
        ttk.Button(buttons, text="Cancel", command=lambda: choose(False)).pack(side="right", padx=6)
        dialog.grab_set()
        self.wait_window(dialog)
        return answer["ok"]

    def _plan_progress(self, index: int, tool: str, status: str, detail: str):
        icon = {"running": "⏳", "done": "✅", "failed": "❌", "skipped": "⏭", "cancelled": "🚫"}.get(status, "")
        iid = str(index)
        values = (f"{index}. {tool}", f"{icon} {status}", detail)
        if self.plan_tree.exists(iid):
            self.plan_tree.item(iid, values=values)
        else:
            self.plan_tree.insert("", tk.END, iid=iid, values=values)
        if status in ("done", "failed", "cancelled"):
            self._chat("assistant", f"{icon} Step {index} {tool}: {status}" + (f" – {detail}" if detail else ""))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def enable_dpi_awareness() -> None:
    """Render sharply on scaled Windows displays (125 %, 150 %) instead of as a blurry bitmap."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # system DPI aware
    except (AttributeError, OSError):
        pass


def main():
    _setup_logging()
    log.info("GUI started")
    enable_dpi_awareness()
    app = GitHubAutomationApp()
    app.mainloop()


if __name__ == "__main__":
    main()
