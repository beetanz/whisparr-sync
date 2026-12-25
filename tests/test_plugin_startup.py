"""Tests for how a normal run finds its settings, and for what it logs about them."""
import io
import json
from unittest.mock import MagicMock, patch

import pytest

import config as cfg_module
import whisparr_sync
from whisparr_sync import StashHelpers, preprocessor

KEY = "0123456789abcdef0123456789abcdef"
UI_SETTINGS = {"WHISPARR_URL": "http://whisparr:6969", "WHISPARR_KEY": KEY}


@pytest.fixture(autouse=True)
def reset_globals():
    config, stash_data = cfg_module.CONFIG, StashHelpers.STASH_DATA
    yield
    cfg_module.CONFIG, StashHelpers.STASH_DATA = config, stash_data


@pytest.fixture
def start_plugin(tmp_path, monkeypatch):
    """Run preprocessor() as Stash does: JSON on stdin, plugin in its own folder."""

    def _start(toml="", ui=UI_SETTINGS):
        plugin_dir = tmp_path / "plugins" / "whisparr-sync"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "config.toml").write_text(toml)
        monkeypatch.setattr(
            whisparr_sync, "__file__", str(plugin_dir / "whisparr-sync.py")
        )
        payload = {
            "server_connection": {"Scheme": "http", "Port": 9999},
            "args": {"hookContext": {"id": 1}},
        }
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        stash = MagicMock()
        stash.get_configuration.return_value = {"plugins": {"whisparr-sync": ui}}
        with patch("config.StashInterface", return_value=stash):
            return preprocessor(dev=False)

    return _start


def test_config_toml_is_read_from_the_plugin_folder(start_plugin):
    config = start_plugin(
        'DRY_RUN = true\nIGNORE_TAGS = ["skip"]\n[PATH_MAPPING]\n"/w" = "/s"\n'
    )
    assert config.DRY_RUN is True
    assert config.IGNORE_TAGS == ["skip"]
    assert config.PATH_MAPPING == {"/w": "/s"}


def test_ui_settings_override_config_toml(start_plugin):
    config = start_plugin(
        'QUALITY_PROFILE = "File"\nROOT_FOLDER = "/from-file"\n',
        ui={**UI_SETTINGS, "QUALITY_PROFILE": "UI"},
    )
    assert config.QUALITY_PROFILE == "UI"
    assert str(config.ROOT_FOLDER) == "/from-file"


@pytest.mark.parametrize(
    "ui, loads",
    [(UI_SETTINGS, True), ({"WHISPARR_KEY": KEY}, False)],
    ids=["valid settings", "missing URL"],
)
def test_api_key_is_never_logged(start_plugin, caplog, capfd, ui, loads):
    caplog.set_level("DEBUG")
    config = start_plugin(ui=ui)
    assert (config is not None) is loads
    if loads:
        assert config.WHISPARR_KEY == KEY
    out, err = capfd.readouterr()
    logged = caplog.text + out + err
    assert "SettingsFromUI" in logged  # the lines that used to hold the key
    # Validation errors shorten long values, so look for pieces of the key too.
    assert not [KEY[i : i + 8] for i in range(len(KEY) - 7) if KEY[i : i + 8] in logged]
