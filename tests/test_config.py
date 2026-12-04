"""Settings: precedence, validation, and what gets written."""

import pytest

from odoo_worktree import config


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_path / "config.ini")
    monkeypatch.setattr(config, "_FILE", {})
    monkeypatch.delenv("ODOO_WT_EDITOR", raising=False)


def test_defaults():
    assert config.get("editor") == "code"
    assert config.get("open_after_create") is True
    assert config.get("stale_days") == 30
    assert config.source("editor") == "default"


def test_env_beats_file(monkeypatch):
    config.save({"editor": "nano"})
    assert config.get("editor") == "nano"
    assert config.source("editor") == "file"
    monkeypatch.setenv("ODOO_WT_EDITOR", "vim")
    assert config.get("editor") == "vim"
    assert config.source("editor") == "env"


def test_save_writes_only_chosen_settings():
    config.save({"editor": "nano"})
    text = config.CONFIG_FILE.read_text()
    assert "editor = nano" in text
    assert "stale_days" not in text


def test_save_remove_resets_to_default():
    config.save({"editor": "nano", "sort": "name"})
    config.save({}, remove=["editor"])
    assert config.get("editor") == "code"
    assert config.get("sort") == "name"


def test_mark_only_creates_the_file():
    assert not config.exists()
    config.save({}, mark_only=True)
    assert config.exists()


def test_bad_values_fall_back():
    config._FILE.update({"sort": "sideways", "stale_days": "soon"})
    assert config.get("sort") == "recent"
    assert config.get("stale_days") == 30


@pytest.mark.parametrize("key, value, ok", [
    ("stale_days", "10", True), ("stale_days", "0", False), ("stale_days", "x", False),
    ("t3", "off", True), ("t3", "maybe", False), ("editor", " ", False),
])
def test_validate(key, value, ok):
    assert (config.validate(key, value) is None) is ok
