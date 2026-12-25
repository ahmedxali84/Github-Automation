"""Where settings live: in a clone, or in the home folder when installed without one."""
from pathlib import Path

from src import paths


def test_a_clone_keeps_its_settings_in_the_project():
    assert paths.app_dir() == Path(__file__).resolve().parents[1]


def test_an_installed_package_keeps_them_in_the_home_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "CODE_DIR", tmp_path / "site-packages")
    monkeypatch.setattr(paths.Path, "home", lambda: tmp_path)
    assert paths.app_dir() == tmp_path / ".gitauto" and (tmp_path / ".gitauto").is_dir()
    assert str(Path("site-packages") / "main.py") in paths.scheduler_command()
