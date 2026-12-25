"""Phase 6 – the Tkinter GUI, driven against the fake GitHub (skipped where no display is available)."""
import threading
import time

import pytest

tk = pytest.importorskip("tkinter")

from src import github_auth, gui  # noqa: E402
from src.agent import Plan, Step  # noqa: E402
from src.commands import GROUPS, commands_in  # noqa: E402


@pytest.fixture
def dialogs(monkeypatch):
    """Record message boxes instead of showing them; yes/no questions answer from the list."""
    shown, answers = [], []

    def record(kind):
        def box(title, message, **kwargs):
            shown.append((kind, title, message))
            return answers.pop(0) if answers else True
        return box

    for kind in ("showinfo", "showwarning", "showerror", "askyesno"):
        monkeypatch.setattr(gui.messagebox, kind, record(kind))
    return shown, answers


@pytest.fixture(scope="module")
def shared_app(tmp_path_factory):
    """One window for all GUI tests: creating many Tk roots in one process fails at random on Windows."""
    # Built before the per-test settings patch: never read the real .env (no saved login, no network)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(github_auth, "ENV_PATH", tmp_path_factory.mktemp("gui") / ".env")
        try:
            window = gui.GitHubAutomationApp()
        except tk.TclError as exc:
            pytest.skip(f"no display available ({exc})")
    window.withdraw()
    yield window
    window.destroy()


@pytest.fixture
def app(shared_app, github, dialogs):
    """The shared window, reset to a logged-out, light-themed start."""
    window = shared_app
    window.token = window.username = window.scopes = window.rate = None
    window._after_job, window._plan_reply, window._repo_names = None, None, []
    window.theme = "light"
    window._apply_theme()
    window._set_running(False)
    window.table.delete(*window.table.get_children())
    window.plan_tree.delete(*window.plan_tree.get_children())
    for group in GROUPS:
        window.tab_state[group]["command"].set(commands_in(group)[0].name)
        window._build_form(group)
    window._update_status()
    return window


def pump(app, until, timeout=10.0):
    """Run the Tk loop until *until()* is true (background jobs report through events)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.update()
        if until():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for the GUI")


def log_in(app):
    app.token, app.username = "dummy", "me"
    for group in GROUPS:
        app._build_form(group)


def select(app, group, name):
    app.tabs.select(list(GROUPS).index(group))
    app._select_command(group, name)
    app._tab_changed()
    return app.tab_state[group]["widgets"]


def fill(widget, value):
    if isinstance(widget, tk.Text):
        widget.delete("1.0", tk.END)
        widget.insert("1.0", value)
    elif isinstance(widget, tk.BooleanVar):
        widget.set(value)
    else:
        widget.delete(0, tk.END)
        widget.insert(0, value)


def test_tabs_for_every_group_and_the_assistant(app):
    assert [app.tabs.tab(t, "text") for t in app.tabs.tabs()] == list(GROUPS) + ["Assistant"]
    assert "not logged in" in app.status_var.get() and "Groq" in app.status_var.get()


def test_every_command_gets_a_form(app):
    for group in GROUPS:
        for command in commands_in(group):
            widgets = select(app, group, command.name)
            assert app.tab_state[group]["command"].get() == command.name
            if command.preview:
                assert "dry_run" not in widgets and "confirm" not in widgets
                assert app.tab_state[group]["dry_run"].get() is True


def test_owner_default_repo_dropdown_and_secret_masking(app):
    log_in(app)
    app._handle_event(("repos", ["alpha", "beta"]))
    widgets = select(app, "Issues", "create_issue")
    assert widgets["owner"].get() == "me" and list(widgets["repo"].cget("values")) == ["alpha", "beta"]
    widgets = select(app, "Actions", "set_repo_secret")
    assert widgets["value"].cget("show") == "*"
    select(app, "Repos", "list_repos")
    assert "disabled" in app.tab_state["Repos"]["dry_check"].state()  # nothing to dry-run for a read


def test_results_render_as_tables_text_and_links(app):
    app._show_result("list_repos", [{"name": "a", "html_url": "https://github.com/me/a"}, {"name": "b"}])
    rows = app.table.get_children()
    assert len(rows) == 2 and app.table.item(rows[0], "values")[0] == "a"
    assert app._row_urls[rows[0]] == "https://github.com/me/a"

    app._show_result("bulk_archive", {"dry_run": True, "targets": ["me/a"], "summary": {"would change": 1},
                                      "results": [{"repo": "me/a", "status": "would change", "detail": "archive"}]})
    assert "preview: would change 1" in app.result_title.get() and app._row_urls[app.table.get_children()[0]] == "https://github.com/me/a"

    app._show_result("get_issue", {"number": 1, "html_url": "https://github.com/me/a/issues/1"})
    ranges = app.output_text.tag_ranges("link")
    assert app.output_text.get(ranges[0], ranges[1]) == "https://github.com/me/a/issues/1"


def test_theme_toggle_and_settings(app, monkeypatch):
    light = app.output_text.cget("background")
    app._toggle_theme()
    assert app.theme == "dark" and app.output_text.cget("background") != light
    assert "GUI_THEME=dark" in github_auth.ENV_PATH.read_text(encoding="utf-8")

    dialog = app._open_settings()
    fields = dialog.settings
    fill(fields["key"], "gsk_test")
    fields["visibility"].set("private")
    fields["save"]()
    env = github_auth.ENV_PATH.read_text(encoding="utf-8")
    assert "GROQ_API_KEY=gsk_test" in env and "DEFAULT_VISIBILITY=private" in env
    widgets = select(app, "Repos", "create_repo")
    assert widgets["private"].get() is True  # the default visibility setting is used


def test_run_a_command_in_the_background(app, github):
    github.add_repo("app", {"a.py": "x"})
    github.add_issue(github.repos["app"], "Bug one")
    log_in(app)
    widgets = select(app, "Issues", "list_issues")
    fill(widgets["repo"], "app")
    app._run_command("Issues")
    pump(app, lambda: app.table.get_children())
    assert app.table.item(app.table.get_children()[0], "values")[1] == "Bug one"
    pump(app, lambda: app.tab_state["Issues"]["run_btn"].instate(["!disabled"]))


def test_dry_run_checkbox_changes_nothing(app, github):
    github.add_repo("app", {"a.py": "x"})
    log_in(app)
    widgets = select(app, "Files", "write_file")
    fill(widgets["repo"], "app")
    fill(widgets["path"], "new.txt")
    fill(widgets["content"], "hello")
    app.tab_state["Files"]["dry_run"].set(True)
    app._run_command("Files")
    pump(app, lambda: "dry run" in app.result_title.get())
    assert "Create new.txt in me/app" in app.output_text.get("1.0", tk.END)
    assert "new.txt" not in github.repos["app"].files


def test_bulk_previews_then_asks_to_apply(app, github, dialogs):
    shown, answers = dialogs
    github.add_repo("one", {"a": "1"})
    github.add_repo("two", {"a": "1"})
    log_in(app)
    widgets = select(app, "Bulk", "bulk_apply_labels")
    fill(widgets["all_repos"], True)
    app.tab_state["Bulk"]["dry_run"].set(False)
    answers.append(True)
    app._run_command("Bulk")
    pump(app, lambda: len(github.repos["two"].labels) == 9)
    question = next(s for s in shown if s[0] == "askyesno")
    assert "me/one" in question[2] and "me/two" in question[2]


def test_destructive_command_needs_the_dialog(app, github, dialogs):
    shown, answers = dialogs
    github.add_repo("app", {"a.py": "x"}).heads["old"] = {}
    log_in(app)
    widgets = select(app, "Branches", "delete_branch")
    fill(widgets["repo"], "app")
    fill(widgets["name"], "old")
    fill(widgets["confirm"], True)
    answers.append(False)
    app._run_command("Branches")
    assert shown[-1][0] == "askyesno" and "Delete branch 'old' of me/app" in shown[-1][2]
    app.update()
    assert "old" in github.repos["app"].heads


def test_assistant_plan_review_buttons(app):
    ui = gui.GuiAgentUI(app)
    answer = {}
    plan = Plan(steps=[Step("create_repo", {"name": "x"}), Step("create_issue", {"repo": "x", "title": "t"})])
    worker = threading.Thread(target=lambda: answer.setdefault("value", ui.review_plan(plan, "📋 Plan …")))
    worker.start()
    pump(app, lambda: app.approve_btn.instate(["!disabled"]))
    assert len(app.plan_tree.get_children()) == 2
    app._answer_plan("approve")
    worker.join(5)
    assert answer["value"] == "approve" and app.approve_btn.instate(["disabled"])

    ui.progress(1, Step("create_repo", {}, status="done", detail="https://github.com/me/x"))
    pump(app, lambda: "done" in app.plan_tree.item("1", "values")[1])
    assert "https://github.com/me/x" in app.chat.get("1.0", tk.END)


def test_table_rows_helper():
    assert gui.table_rows(["a", "b"]) == [{"value": "a"}, {"value": "b"}]
    assert gui.table_rows({"rows": [{"repo": "me/a"}]}) == [{"repo": "me/a"}]
    assert gui.table_rows({"name": "x"}) is None
    assert gui.first_url({"repo": "me/a"}) == "https://github.com/me/a"


@pytest.mark.parametrize("name", ["create_repo", "generate_readmes"])
def test_dry_run_result_has_no_result_dialog(app, dialogs, name):
    """Bug 4 (real testing): a GUI dry run of create_repo / generate_readmes raised AttributeError in the
    result dialog (it expected the real result object); the error was swallowed by the event loop."""
    shown, _ = dialogs
    app._show_result(name, {"dry_run": True, "command": name, "would": "Create repository x", "target": "x", "args": {}})
    assert "dry run" in app.result_title.get() and shown == []


def test_dpi_awareness_is_safe_everywhere():
    gui.enable_dpi_awareness()  # no-op off Windows, never raises


def test_table_columns_fit_their_values(app):
    """Real testing: columns were sized by header length only, so titles and logins were cut off."""
    long_title = "Clicking Save twice creates duplicate records"
    app._show_result("list_issues", [{"number": 1, "title": long_title}])
    title_width = app.table.column("title", "width")
    assert title_width >= gui.tkfont.nametofont("TkDefaultFont").measure(long_title)
    assert app.table.column("number", "width") < title_width
