"""Against real git repositories laid out the way odev lays them out."""

import subprocess

import pytest

from odoo_worktree import cli, doctor


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture
def layout(tmp_path, monkeypatch):
    """A base clone with two branches, and a worktree folder with one worktree
    whose `odoo` checkout sits on a feature branch."""
    base = tmp_path / "repositories" / "odoo" / "odoo"
    base.mkdir(parents=True)
    git(base, "init", "-q", "-b", "master")
    (base / "README").write_text("x")
    git(base, "add", ".")
    git(base, "commit", "-q", "-m", "init")
    git(base, "branch", "19.0")

    worktrees = tmp_path / "worktrees"
    wt = worktrees / "my_feature"
    wt.mkdir(parents=True)
    git(base, "worktree", "add", "-q", "-b", "19.0-my_feature-dev", str(wt / "odoo"), "19.0")
    (wt / "odoo" / "new_module.py").write_text("work")
    monkeypatch.setattr(cli, "WORKTREES_DIR", worktrees)
    return base, wt


def test_head_branch_reads_the_worktree_ref(layout):
    _, wt = layout
    assert cli.repo_gitdir(wt / "odoo").is_dir()
    assert cli.head_branch(wt / "odoo") == "19.0-my_feature-dev"


def test_quick_scan(layout):
    _, wt = layout
    [row] = cli.quick_scan()
    assert row["name"] == "my_feature"
    assert row["branch"] == "19.0-my_feature-dev"
    assert row["repos"] == ["odoo"]
    assert cli.worktree_version(wt) == "19.0"


def test_worktree_state_sees_untracked_work(layout):
    _, wt = layout
    assert cli.worktree_state(str(wt))["dirty"] is True


def test_checking_a_worktree_does_not_change_its_age(layout):
    import os
    _, wt = layout
    index = cli.repo_gitdir(wt / "odoo") / "index"
    os.utime(index, (1_000_000_000, 1_000_000_000))
    (wt / "odoo" / "README").touch()  # stat data git would want to refresh
    cli.worktree_state(str(wt))
    assert index.stat().st_mtime == 1_000_000_000


def test_missing_worktrees_folder_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "WORKTREES_DIR", tmp_path / "nope")
    assert cli.quick_scan() == []


def test_doctor_runs_without_crashing():
    checks = doctor.run_checks()
    assert {c.name for c in checks} >= {"python", "git", "odev", "gh", "t3"}
    assert all(c.status in ("ok", "warn", "fail", "off") for c in checks)
