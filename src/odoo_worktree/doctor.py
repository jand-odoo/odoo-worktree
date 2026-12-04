"""
`odoo-wt doctor`: check what the tool needs, and say how to fix what is missing.

Only REQUIRED failures make it exit non-zero. Everything else degrades: without
gh prune has no PR column, without t3 the `t` key does nothing, without a
clipboard tool `y` cannot copy.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass

from . import config

MIN_GIT = (2, 22)      # `git branch --show-current`
MIN_T3 = (0, 1, 13)    # `t3 project add --track`
CLIPBOARD_TOOLS = ("wl-copy", "xclip", "xsel")


@dataclass
class Check:
    group: str         # "required", "recommended" or "optional"
    name: str
    status: str        # "ok", "warn", "fail" or "off"
    detail: str
    fix: str = ""


def _version(text):
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(x) for x in m.groups() if x is not None) if m else None


def _run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)


def tilde(path):
    """A path under the home folder written as ~/..., which is shorter to read."""
    from pathlib import Path
    text, home = str(path), str(Path.home())
    return "~" + text[len(home):] if text == home or text.startswith(home + "/") else text


def _fmt(version):
    return ".".join(map(str, version))


def check_python():
    v = sys.version_info[:3]
    return Check("required", "python", "ok", _fmt(v))


def check_git():
    if not shutil.which("git"):
        return Check("required", "git", "fail", "not found", "sudo apt install git")
    _, out = _run(["git", "--version"])
    v = _version(out)
    if v and v[:2] < MIN_GIT:
        return Check("required", "git", "fail", f"{_fmt(v)}, needs {_fmt(MIN_GIT)}+",
                     "upgrade git")
    return Check("required", "git", "ok", _fmt(v) if v else out)


def check_odev():
    path = shutil.which("odev")
    if not path:
        return Check("required", "odev", "fail", "not found",
                     "install it: https://github.com/odoo-odev/odev")
    return Check("required", "odev", "ok", tilde(path))


def check_repositories():
    from .cli import odev_repositories_dir
    root = odev_repositories_dir()
    if not root.is_dir():
        return Check("required", "odev repositories", "fail", f"{tilde(root)} missing",
                     "run odev once (e.g. `odev worktree -l`) so it clones odoo and enterprise")
    present = {p.name for p in root.iterdir() if (p / ".git").exists()}
    missing = [r for r in ("odoo", "enterprise") if r not in present]
    if missing:
        return Check("required", "odev repositories", "fail",
                     f"{tilde(root)}: no {', '.join(missing)}",
                     "let odev clone them, or fix [paths] repositories in ~/.config/odev/odev.cfg")
    return Check("required", "odev repositories", "ok",
                 f"{tilde(root)} ({', '.join(sorted(present))})")


def check_worktrees():
    from .cli import odev_home, worktrees_dir
    folder, odevs = worktrees_dir(), odev_home() / "worktrees"
    if folder != odevs:
        return Check("required", "worktrees folder", "warn",
                     f"{tilde(folder)} (from $ODOO_WT_WORKTREES)",
                     f"odev creates worktrees in {tilde(odevs)}; create and delete will not "
                     "find them here. Unset ODOO_WT_WORKTREES unless you are testing")
    if not folder.is_dir():
        return Check("required", "worktrees folder", "warn",
                     f"{tilde(folder)} does not exist yet",
                     "odev creates it with the first `odoo-wt create <name>`")
    count = sum(1 for p in folder.iterdir() if p.is_dir())
    return Check("required", "worktrees folder", "ok", f"{tilde(folder)} ({count})")


def check_gh():
    if config.get("gh") == "off":
        return Check("recommended", "gh", "off", "turned off in settings")
    if not shutil.which("gh"):
        return Check("recommended", "gh", "warn", "not found: prune shows no PRs",
                     "install it: https://cli.github.com, then `gh auth login`")
    code, _ = _run(["gh", "auth", "status", "--hostname", "github.com"])
    if code != 0:
        return Check("recommended", "gh", "warn", "installed, not logged in",
                     "gh auth login")
    return Check("recommended", "gh", "ok", "installed and logged in")


def check_editor():
    editor = config.get("editor")
    if not shutil.which(editor.split()[0] if editor.split() else editor):
        return Check("recommended", "editor", "warn", f"{editor!r} not found",
                     "install it, or change the editor in settings (odoo-wt settings)")
    return Check("recommended", "editor", "ok", editor)


def check_clipboard():
    found = [t for t in CLIPBOARD_TOOLS if shutil.which(t)]
    if not found:
        return Check("recommended", "clipboard", "warn", "no wl-copy, xclip or xsel",
                     "sudo apt install wl-clipboard  (Wayland)  or  xclip  (X11)")
    return Check("recommended", "clipboard", "ok", found[0])


def check_t3():
    mode = config.get("t3")
    if mode == "off":
        return Check("optional", "t3", "off", "turned off in settings")
    if not shutil.which("t3"):
        if mode == "on":
            return Check("optional", "t3", "warn", "turned on, but not found",
                         "install T3 Code, or set it to auto/off in settings")
        return Check("optional", "t3", "off", "not installed (only needed for T3 Code)")
    _, out = _run(["t3", "--version"])
    v = _version(out)
    if v and v < MIN_T3:
        return Check("optional", "t3", "warn", f"{_fmt(v)}, needs {_fmt(MIN_T3)}+",
                     "upgrade T3 Code")
    return Check("optional", "t3", "ok", _fmt(v) if v else out)


CHECKS = (check_python, check_git, check_odev, check_repositories, check_worktrees,
          check_gh, check_editor, check_clipboard, check_t3)


def run_checks():
    return [check() for check in CHECKS]


def symbol(status, glyphs=True):
    if glyphs:
        return {"ok": "✓", "warn": "!", "fail": "✗", "off": "-"}[status]
    return {"ok": "ok", "warn": "!", "fail": "X", "off": "-"}[status]


def report(checks, glyphs=True, out=sys.stdout):
    """Print the checks grouped, with a fix under each problem."""
    name_w = max(len(c.name) for c in checks) + 2
    for group in ("required", "recommended", "optional"):
        rows = [c for c in checks if c.group == group]
        if not rows:
            continue
        print(group.upper(), file=out)
        for c in rows:
            print(f"  {symbol(c.status, glyphs)} {c.name:<{name_w}}{c.detail}", file=out)
            if c.fix and c.status in ("warn", "fail"):
                print(f"    {'':<{name_w}}-> {c.fix}", file=out)
        print(file=out)
    where = tilde(config.CONFIG_FILE) + ("" if config.exists() else " (not created yet)")
    print(f"settings: {where}", file=out)


def failed(checks):
    return any(c.status == "fail" for c in checks)
