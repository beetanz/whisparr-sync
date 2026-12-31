"""Tests for installing missing packages at startup (pip itself is faked)."""
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import deps


@pytest.fixture
def plugin_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    (tmp_path / "requirements.txt").write_text(
        "# comment\npydantic>=2.12,<3\nrequests>=2.32,<3\n"
    )
    return tmp_path


def without(*modules):
    return patch(
        "deps.importlib.util.find_spec",
        lambda name: None if name in modules else object(),
    )


def fake_pip(command, **kwargs):
    staging = Path(command[command.index("--target") + 1])
    (staging / "installed").write_text(" ".join(command))


def test_nothing_missing_runs_no_pip(plugin_dir):
    with without(), patch("deps.subprocess.run") as run:
        deps.ensure_dependencies(plugin_dir)
    run.assert_not_called()
    assert not (plugin_dir / ".deps").exists()


def test_installs_only_what_is_missing_into_the_plugin_folder(plugin_dir):
    with without("pydantic"), patch("deps.subprocess.run", side_effect=fake_pip):
        deps.ensure_dependencies(plugin_dir)
    [target] = (plugin_dir / ".deps").iterdir()  # no staging folder left over
    command = (target / "installed").read_text()
    assert "pydantic>=2.12,<3" in command and "requests" not in command
    assert sys.path[0] == str(target)
    if os.name == "posix":  # readable if Stash later runs as another user
        assert target.stat().st_mode & 0o777 == 0o755


def test_failed_install_exits_and_keeps_nothing(plugin_dir, capsys):
    error = subprocess.CalledProcessError(1, "pip", stderr="no network")
    with without("pydantic"), patch("deps.subprocess.run", side_effect=error):
        with pytest.raises(SystemExit):
            deps.ensure_dependencies(plugin_dir)
    assert list((plugin_dir / ".deps").iterdir()) == []
    err = capsys.readouterr().err
    assert "no network" in err and "'pydantic>=2.12,<3'" in err
    assert "docker exec -u 0" in err  # a non-root user can't install system-wide


def test_shipped_requirements_are_all_recognised():
    with without(*deps.MODULES.values()):
        missing = deps._missing(deps.PLUGIN_DIR / "requirements.txt")
    assert len(missing) == len(deps.MODULES)  # tomli is stdlib on 3.11+
