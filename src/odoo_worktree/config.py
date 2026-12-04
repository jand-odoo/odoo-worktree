"""
Settings, read from ~/.config/odoo-worktree/config.ini.

Each setting is resolved in the same order: an environment variable when it
names one and it is set, then the file, then the default. INI rather than TOML
because Python reads it without a third-party package before 3.11.
"""

from __future__ import annotations

import configparser
import os
from dataclasses import dataclass
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "odoo-worktree"
CONFIG_FILE = CONFIG_DIR / "config.ini"
SECTION = "odoo-wt"


@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    kind: str              # "text", "int", "bool" or "choice"
    default: str
    help: str
    choices: tuple = ()
    env: str | None = None


SETTINGS = (
    Setting("editor", "Editor command", "text", "code",
            "run with the worktree path on Enter or v (code, cursor, pycharm, ...)",
            env="ODOO_WT_EDITOR"),
    Setting("open_after_create", "Open after create", "bool", "yes",
            "open the new worktree in the editor once it is made"),
    Setting("t3", "T3 Code integration", "choice", "auto",
            "auto: use it when t3 is installed; off: never call t3",
            choices=("auto", "on", "off")),
    Setting("gh", "GitHub CLI for PR info", "choice", "auto",
            "auto: use gh when installed and logged in; off: never call gh",
            choices=("auto", "off")),
    Setting("sort", "Default sort", "choice", "recent",
            "how the manager orders worktrees when it opens",
            choices=("recent", "name", "oldest")),
    Setting("stale_days", "Stale after (days)", "int", "30",
            "prune marks own, unlanded work older than this as STALE"),
    Setting("fetch", "Fetch before prune", "bool", "yes",
            "git fetch before prune decides what landed; off is faster but stale"),
)
BY_KEY = {s.key: s for s in SETTINGS}
TRUE = ("1", "yes", "true", "on")


def exists():
    return CONFIG_FILE.is_file()


def _read_file():
    parser = configparser.ConfigParser()
    try:
        parser.read(CONFIG_FILE)
    except configparser.Error:
        pass
    return dict(parser[SECTION]) if parser.has_section(SECTION) else {}


_FILE = _read_file()


def source(key):
    """Where the current value comes from: "env", "file" or "default"."""
    setting = BY_KEY[key]
    if setting.env and os.environ.get(setting.env):
        return "env"
    return "file" if key in _FILE else "default"


def raw(key):
    """The value as a string, whatever its kind."""
    setting = BY_KEY[key]
    if setting.env and os.environ.get(setting.env):
        return os.environ[setting.env]
    value = _FILE.get(key, setting.default)
    if setting.kind == "choice" and value not in setting.choices:
        return setting.default
    return value


def get(key):
    """The value converted to its kind: bool, int or str."""
    setting, value = BY_KEY[key], raw(key)
    if setting.kind == "bool":
        return value.strip().lower() in TRUE
    if setting.kind == "int":
        try:
            return int(value)
        except ValueError:
            return int(setting.default)
    return value


def validate(key, value):
    """An error message for a value that cannot be stored, else None."""
    setting = BY_KEY[key]
    if setting.kind == "int":
        try:
            if int(value) < 1:
                return "must be 1 or more"
        except ValueError:
            return "must be a whole number"
    if setting.kind == "choice" and value not in setting.choices:
        return "one of " + ", ".join(setting.choices)
    if setting.kind == "text" and not value.strip():
        return "cannot be empty"
    return None


def save(values, mark_only=False, remove=()):
    """
    Write the settings that were chosen: `values` on top of what the file
    already holds. A setting never chosen stays out of the file, so a default
    changed in a later version reaches it. `mark_only` writes the file even with
    nothing in it, to record that the first-run question was answered.
    `remove` takes settings back to their default.
    Returns an error string, or None on success.
    """
    merged = {k: v for k, v in _FILE.items() if k in BY_KEY}
    merged.update({k: v for k, v in values.items() if k in BY_KEY})
    for key in remove:
        merged.pop(key, None)
    parser = configparser.ConfigParser()
    parser[SECTION] = merged
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with CONFIG_FILE.open("w") as fh:
            fh.write("# odoo-wt settings. Edit here, or press , in odoo-wt.\n"
                     "# Settings left out use their default.\n")
            parser.write(fh)
    except OSError as exc:
        return str(exc)
    _FILE.clear()
    _FILE.update(merged)
    return None
