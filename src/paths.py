"""Where the app keeps .env, logs/, reports/ and jobs.json."""
import sys
from pathlib import Path


def app_dir() -> Path:
    """The folder of the .exe when frozen by PyInstaller (its own files unpack to a temp folder), else the project."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


APP_DIR = app_dir()


def scheduler_command() -> str:
    """How the hourly task starts the scheduler: the .exe itself, or python main.py."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" scheduler'
    return f'"{sys.executable}" "{APP_DIR / "main.py"}" scheduler'
