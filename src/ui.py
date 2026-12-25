"""How the gitauto prompt looks: header, input line, tool lines, answers and questions.

In a real terminal the input and the questions are interactive (history, "/" completion, arrow keys).
When input or output is redirected, everything falls back to plain lines and input().
Only symbols that the default Windows console fonts have are used.
"""
import contextlib
import re
import sys
from pathlib import PurePath
from typing import Any, Dict, Iterator, List, Optional

from rich.box import ROUNDED, SIMPLE_HEAD
from rich.console import Console
from rich.markdown import Markdown
from rich.padding import Padding
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

ACCENT = "#9dff00"  # lime green
LOGO = """\
 ██████╗ ██╗████████╗ █████╗ ██╗   ██╗████████╗ ██████╗
██╔════╝ ██║╚══██╔══╝██╔══██╗██║   ██║╚══██╔══╝██╔═══██╗
██║  ███╗██║   ██║   ███████║██║   ██║   ██║   ██║   ██║
██║   ██║██║   ██║   ██╔══██║██║   ██║   ██║   ██║   ██║
╚██████╔╝██║   ██║   ██║  ██║╚██████╔╝   ██║   ╚██████╔╝
 ╚═════╝ ╚═╝   ╚═╝   ╚═╝  ╚═╝ ╚═════╝    ╚═╝    ╚═════╝"""
MAX_LINES = 8  # of a tool's result; the AI gets more
_ICONS = re.compile(r"^[\s\u2190-\u2bff\ufe0f\U0001f300-\U0001faff]+")

# No fixed file: it follows sys.stdout, also when that is replaced
console = Console(highlight=False, emoji=False)
_session: Any = None


def interactive() -> bool:
    return bool(sys.stdin and sys.stdin.isatty() and sys.stdout.isatty())


def clear_screen() -> None:
    if interactive():
        console.clear()


def header(folder: str, repo: str, account: str, model: str) -> None:
    rows = Table.grid(padding=(0, 2))
    rows.add_column(style="dim")
    rows.add_column(overflow="fold")
    for label, value in (("project", PurePath(folder).name), ("folder", folder), ("repo", repo), ("account", account), ("model", model)):
        rows.add_row(label, Text(value))
    fits = console.width > max(len(line) for line in LOGO.splitlines()) + 2
    console.print()
    console.print(Padding(Text(LOGO if fits else "G I T A U T O", style=f"bold {ACCENT}", no_wrap=True), (0, 0, 1, 2)))
    console.print(Panel(rows, box=ROUNDED, border_style=ACCENT, padding=(0, 2), expand=False))
    console.print(Text("  Type what you want, or / for commands.  /help for examples", style="dim"))


def info(text: str) -> None:
    console.print(Text(text, style="dim"))


def error(text: str) -> None:
    console.print(Text.assemble(("● ", "red"), (text, "red")))


def answer(text: str) -> None:
    """The AI's reply, with its Markdown rendered."""
    grid = Table.grid(padding=(0, 1))
    grid.add_column(width=1)
    grid.add_column(overflow="fold")
    grid.add_row(Text("●", style=ACCENT), Markdown(text.strip()))
    console.print()
    console.print(grid)


def tool(name: str, detail: str = "") -> None:
    line = Text.assemble(("● ", "green"), (name, "bold"))
    if detail:
        line.append(f"({detail})", style="dim")
    console.print()
    console.print(line)


def result(text: str, style: str = "dim", limit: int = MAX_LINES) -> None:
    """What a tool did, indented under its line."""
    lines = [_ICONS.sub("", line).rstrip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    if len(lines) > limit:
        lines = lines[:limit] + [f"... {len(lines) - limit} more lines"]
    grid = Table.grid(padding=(0, 1))
    grid.add_column(width=3)
    grid.add_column(overflow="fold")
    for i, line in enumerate(lines):
        grid.add_row(Text("  └" if i == 0 else "", style="dim"), Text(line, style=style))
    if lines:
        console.print(grid)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(_cell(v) for v in value)
    if isinstance(value, dict):
        return str(value.get("login") or value.get("name") or value.get("title")
                   or ", ".join(f"{k}: {_cell(v)}" for k, v in value.items() if v not in (None, "", [], {})))
    return str(value)


def data(value: Any) -> None:
    """A command's result for people: a table for a list, "name  value" lines for one thing."""
    if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        # Long texts and links would squeeze everything else
        columns = [k for k in value[0] if k not in ("body", "html_url", "url")
                   and any(v.get(k) not in (None, "", [], {}) for v in value)][:6]
        table = Table(box=SIMPLE_HEAD, header_style=f"bold {ACCENT}", border_style="grey37", pad_edge=True)
        for column in columns:
            table.add_column(column.replace("_", " "), overflow="fold")
        for item in value:
            table.add_row(*(Text(_cell(item.get(c))) for c in columns))
        console.print(table)
        info(f"  {len(value)} found")
    elif isinstance(value, dict):
        rows([(k.replace("_", " "), _cell(v)) for k, v in value.items() if v not in (None, "", [], {})])
    elif isinstance(value, list):
        result("\n".join(_cell(v) for v in value) or "Nothing found", limit=300)
    elif value is None:
        result("Done")
    elif not isinstance(value, str):  # text was already shown while the command ran
        result(str(value))


def heading(text: str) -> None:
    console.print()
    console.print(Text(f"  {text}", style="bold"))


def rows(pairs: List[tuple]) -> None:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(overflow="fold", max_width=44)
    grid.add_column(overflow="fold")
    for name, meaning in pairs:
        grid.add_row(Text(f"  {name}", style=ACCENT), Text(meaning))
    console.print(grid)


@contextlib.contextmanager
def working(text: str = "Thinking...") -> Iterator[None]:
    if not interactive():
        yield
        return
    # Bound to the real screen: a tool's output may be captured while this spins
    screen = Console(file=sys.stdout, highlight=False, emoji=False)
    with screen.status(Text(text, style=ACCENT), spinner="line", spinner_style=ACCENT):
        yield


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------
async def read(commands: Dict[str, str], footer: str) -> str:
    """The input line. Raises EOFError at the end of input, KeyboardInterrupt for Ctrl+C."""
    if not interactive():
        return input("\n> ")
    from prompt_toolkit import PromptSession
    from prompt_toolkit.completion import WordCompleter
    from prompt_toolkit.styles import Style

    global _session
    if _session is None:
        _session = PromptSession(
            completer=WordCompleter(list(commands), meta_dict=commands, sentence=True), complete_while_typing=True,
            reserve_space_for_menu=8,
            style=Style.from_dict({"prompt": f"{ACCENT} bold", "bottom-toolbar": "noreverse #888888"}),
        )
    console.print()
    console.rule(style="grey37")
    text = await _session.prompt_async([("class:prompt", "> ")], bottom_toolbar=f"  {footer}")
    console.rule(style="grey37")
    return text


def _forget_typed_keys() -> None:
    """An Enter pressed while the AI was thinking must not answer the next question."""
    try:
        import msvcrt
    except ImportError:
        import termios

        termios.tcflush(sys.stdin, termios.TCIFLUSH)
        return
    while msvcrt.kbhit():
        msvcrt.getwch()


async def _choose(question: str, options: List[tuple], default: Any) -> Any:
    from prompt_toolkit.shortcuts.choice_input import ChoiceInput
    from prompt_toolkit.styles import Style

    style = Style.from_dict({"selected-option": f"{ACCENT} bold", "frame.border": ACCENT})
    return await ChoiceInput(message=question, options=options, default=default, style=style,
                             show_frame=True).prompt_async()


async def ask_yes(question: str, details: str = "") -> bool:
    """Before an ordinary change."""
    if details.strip():
        result(details)
    if not interactive():
        return _plain(f"{question} (y/n): ").lower() in ("y", "yes")
    _forget_typed_keys()
    try:
        return await _choose(question, [(True, "Yes"), (False, "No, do something else")], True)
    except (KeyboardInterrupt, EOFError):
        return False


async def ask_typed_yes(question: str) -> bool:
    """Before something that cannot be undone: a key press is not enough."""
    console.print()
    console.print(Panel(Text(question), title=Text("Cannot be undone", style="bold red"), title_align="left",
                        border_style="red", box=ROUNDED, expand=False))
    try:
        if not interactive():
            return _plain("Type YES to confirm: ").upper() == "YES"
        from prompt_toolkit import PromptSession

        return (await PromptSession().prompt_async("  Type YES to confirm: ")).strip().upper() == "YES"
    except (KeyboardInterrupt, EOFError):
        return False


async def ask_value(label: str, hint: str = "") -> str:
    """One missing argument; empty = the user has nothing to give."""
    prompt = f"  {label}{f' ({hint})' if hint else ''}: "
    if not interactive():
        return _plain(prompt)
    from prompt_toolkit import PromptSession

    try:
        return (await PromptSession().prompt_async(prompt)).strip()
    except (KeyboardInterrupt, EOFError):
        return ""


def _plain(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def help_text(examples: List[str], commands: Dict[str, str], note: Optional[str] = None) -> None:
    console.print()
    console.print(Text("Just type what you want, in any language:", style="bold"))
    for example in examples:
        console.print(Text(f"  {example}", style="dim"))
    console.print()
    rows = Table.grid(padding=(0, 3))
    for name, meaning in commands.items():
        rows.add_row(Text(f"  {name}", style=ACCENT), Text(meaning, style="dim"))
    console.print(rows)
    if note:
        console.print(Text(f"\n{note}", style="dim"))
