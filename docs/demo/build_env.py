"""
Build a throwaway odev setup full of made-up worktrees, for recording the demo.

    python docs/demo/build_env.py /tmp/odoo-wt-demo

Creates <dir>/home, laid out the way odev lays out a real one: base clones
under ~/odoo/repositories/odoo, worktrees under ~/odoo/worktrees, plus stub
`odev`, `gh` and `code` commands in ~/.local/bin so `doctor` is all green.
Nothing here touches your real home, worktrees or settings.
"""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

VERSIONS = ("master", "saas-19.4", "19.0", "18.0")
REPOS = ("odoo", "enterprise", "design-themes", "iap-apps")
HOUR, DAY = 3600, 86400

# name, version, own branch in odoo (None: odev placeholder only), commits of
# its own, uncommitted work, extra repos, age in seconds
WORKTREES = [
    ("l10n_xx_einvoice", "master", "master-l10n_xx-einvoice-dev", 3, True, (), 2 * HOUR),
    ("account_reports_perf", "19.0", "19.0-account_reports-perf-dev", 1, False, (), 5 * HOUR),
    ("peppol_sync", "18.0", "18.0-peppol_sync-dev", 2, False, ("iap-apps",), 1 * DAY),
    ("master", "master", "master", 0, False, (), 2 * DAY),
    ("hr_payroll_fix", "saas-19.4", "saas-19.4-hr_payroll-fix-dev", 0, True, (), 3 * DAY),
    ("stock_barcode_ux", "master", "master-stock_barcode-ux-dev", 5, False, (), 6 * DAY),
    ("19.0", "19.0", "19.0", 0, False, (), 9 * DAY),
    ("website_slides_quiz", "19.0", None, 0, False, (), 21 * DAY),
    ("l10n_yy_tax", "18.0", "18.0-l10n_yy-tax-dev", 2, False, (), 45 * DAY),
]
LEFTOVER = ("old_migration", 70 * DAY)
KEEP = ("stock_barcode_ux",)

ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "demo", "GIT_AUTHOR_EMAIL": "demo@example.com",
    "GIT_COMMITTER_NAME": "demo", "GIT_COMMITTER_EMAIL": "demo@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, env=ENV,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stub(bin_dir, name, body):
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def age(repo, seconds):
    """Make a repo look last touched `seconds` ago: odoo-wt reads the age from
    the mtime of its git index and HEAD."""
    gitdir_file = repo / ".git"
    gitdir = Path(gitdir_file.read_text().split("gitdir:")[1].strip()) \
        if gitdir_file.is_file() else gitdir_file
    when = time.time() - seconds
    for entry in ("index", "HEAD"):
        if (gitdir / entry).exists():
            os.utime(gitdir / entry, (when, when))


def main(root):
    root = Path(root).resolve()
    if root.exists():
        shutil.rmtree(root)
    home = root / "home"
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    base_dir = home / "odoo" / "repositories" / "odoo"
    worktrees = home / "odoo" / "worktrees"
    worktrees.mkdir(parents=True)

    for name in REPOS:
        repo = base_dir / name
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "master")
        git(repo, "remote", "add", "origin", f"git@github.com:odoo/{name}.git")
        (repo / "README.md").write_text(f"{name}\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "[ADD] initial")
        for version in VERSIONS:
            git(repo, "update-ref", f"refs/remotes/origin/{version}", "HEAD")
        # Free `master` so a worktree can check it out, as in a real odev base clone.
        git(repo, "checkout", "-q", "--detach")
        git(repo, "branch", "-q", "-D", "master")

    for name, version, own, commits, dirty, extras, seconds in WORKTREES:
        wt = worktrees / name
        for repo_name in ("odoo", "enterprise", "design-themes", *extras):
            branch = f"{version}-odev-{name}"
            if repo_name == "odoo" and own:
                branch = own
            if repo_name == "iap-apps":
                branch = f"18.0-odev-{name}"
            target = wt / repo_name
            git(base_dir / repo_name, "worktree", "add", "-q", "-b", branch, str(target),
                f"origin/{'18.0' if repo_name == 'iap-apps' else version}")
            if repo_name == "odoo" or (repo_name in extras and commits):
                for i in range(commits if repo_name == "odoo" else 1):
                    (target / f"change_{i}.py").write_text(f"# {i}\n")
                    git(target, "add", ".")
                    git(target, "commit", "-q", "-m", f"[IMP] {name}: step {i + 1}")
            if repo_name == "odoo" and dirty:
                (target / "new_module").mkdir()
                (target / "new_module" / "__init__.py").write_text("")
            git(target, "status", "--porcelain")  # settle the index before ageing it
            age(target, seconds)

    name, seconds = LEFTOVER
    (worktrees / name).mkdir()
    (worktrees / name / "notes.txt").write_text("half-finished migration notes\n")
    when = time.time() - seconds
    os.utime(worktrees / name, (when, when))

    (home / ".config" / "odev").mkdir(parents=True)
    (home / ".config" / "odev" / "odev.cfg").write_text(
        f"[paths]\nrepositories = {home / 'odoo' / 'repositories'}\n")
    (home / ".config" / "odoo-worktree").mkdir(parents=True)
    (home / ".config" / "odoo-worktree" / "config.ini").write_text("[odoo-wt]\n")
    (home / ".config" / "odoo-worktree" / "keep").write_text("".join(f"{k}\n" for k in KEEP))

    stub(bin_dir, "odev", 'echo "odev (demo stub)"')
    stub(bin_dir, "gh", 'exit 0')
    stub(bin_dir, "code", 'exit 0')
    odoo_wt = shutil.which("odoo-wt")
    if odoo_wt:
        (bin_dir / "odoo-wt").symlink_to(odoo_wt)
    print(f"HOME={home}")
    print(f"PATH={bin_dir}:/usr/bin:/bin")
    return home, bin_dir


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
