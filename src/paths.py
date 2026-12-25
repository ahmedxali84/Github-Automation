"""Where the app keeps .env, logs/, reports/ and jobs.json."""
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]


def app_dir() -> Path:
    """The folder of the .exe when frozen by PyInstaller (its own files unpack to a temp folder), the project when it
    runs from a clone, else ~/.gitauto: an update replaces an installed package, and a key saved in it."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    if (CODE_DIR / "pyproject.toml").is_file():
        return CODE_DIR
    folder = Path.home() / ".gitauto"
    folder.mkdir(exist_ok=True)
    return folder


APP_DIR = app_dir()


def scheduler_command() -> str:
    """How the hourly task starts the scheduler: the .exe itself, or python main.py."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" scheduler'
    return f'"{sys.executable}" "{CODE_DIR / "main.py"}" scheduler'
