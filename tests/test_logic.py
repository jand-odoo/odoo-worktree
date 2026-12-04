"""The pure functions: branch and version parsing, argument handling, labels."""

import pytest

from odoo_worktree import cli


@pytest.mark.parametrize("branch, expected", [
    ("saas-19.3-l10n_xx-fix-dev", "saas-19.3"),
    ("19.0-my_feature-dev", "19.0"),
    ("master-l10n_xx-fix-dev", "master"),
    ("18.0", "18.0"),
    ("odev-something", None),
    ("19.0x-nope", None),
])
def test_resolve_target(branch, expected):
    upstreams = {"master", "18.0", "19.0", "saas-19.3", "19.0-my_feature-dev", "saas-19"}
    assert cli.resolve_target(branch, upstreams) == expected


def test_resolve_target_never_matches_a_feature_branch_on_origin():
    # Repos that take feature branches on origin must not match a branch to itself.
    assert cli.resolve_target("19.0-x-dev", {"19.0-x-dev"}) is None


@pytest.mark.parametrize("branch, worktree", [
    ("18.0-odev-l10n_xx", "l10n_xx"),
    ("odev-peppol_sg_c5", "peppol_sg_c5"),
    ("master-odev-a-b", "a-b"),
])
def test_odev_branch_re(branch, worktree):
    assert cli.ODEV_BRANCH_RE.search(branch).group("worktree") == worktree


def test_odev_branch_re_ignores_own_branches():
    assert cli.ODEV_BRANCH_RE.search("master-l10n_xx-fix-dev") is None


@pytest.mark.parametrize("name, ok", [
    ("l10n_xx_fix", True), ("a.b-c_9", True), ("", False), (".hidden", False),
    ("has space", False), ("slash/name", False), ("x" * 101, False),
])
def test_valid_worktree_name(name, ok):
    assert cli.valid_worktree_name(name) is ok


@pytest.mark.parametrize("argv, expected", [
    ([], ["list"]),
    (["--list"], ["prune", "--list"]),
    (["-n"], ["prune", "-n"]),
    (["--json"], ["list", "--json"]),
    (["--version"], ["--version"]),
    (["create", "x"], ["create", "x"]),
    (["pick"], ["pick"]),
])
def test_normalise(argv, expected):
    assert cli.normalise(argv) == expected


def test_parser_accepts_every_subcommand():
    parser = cli.build_parser()
    for argv in (["list"], ["create", "x", "18.0", "--no-code"], ["add", "w", "r"],
                 ["prune", "--list", "--fetch"], ["doctor"], ["setup"], ["settings"],
                 ["pick"]):
        assert parser.parse_args(argv).command == argv[0]


def test_create_code_flag_defaults_to_settings():
    parser = cli.build_parser()
    assert parser.parse_args(["create", "x"]).code is None
    assert parser.parse_args(["create", "x", "--no-code"]).code is False
    assert parser.parse_args(["create", "x", "-v"]).code is True


def test_version_key_orders_versions():
    versions = ["16.0", "saas-17.2", "master", "17.0", "saas-18.4"]
    assert sorted(versions, key=cli.version_key) == \
        ["16.0", "17.0", "saas-17.2", "saas-18.4", "master"]


def test_best_version():
    assert cli.best_version("19.0", ["19.0", "18.0"]) == "19.0"
    assert cli.best_version("19.0", []) is None
    # The most recently committed branch wins when the chosen one is missing.
    dates = {"master": (1600000000, ""), "17.0": (1700000000, "")}
    assert cli.best_version("19.0", ["master", "17.0"], dates) == "17.0"
    # Without dates, the nearest version below.
    assert cli.best_version("saas-18.3", ["18.0", "17.0"]) == "18.0"


@pytest.mark.parametrize("days, label", [
    (0, "today"), (5, "5d"), (59, "59d"), (90, "3mo"), (800, "2y"),
])
def test_age_label(days, label):
    assert cli.age_label(days) == label


def test_repos_label():
    assert cli.repos_label({"repos": [], "extras": []}) == "leftover"
    assert cli.repos_label({"repos": ["odoo", "enterprise"], "extras": []}) == "2"
    assert cli.repos_label({"repos": ["odoo", "iap-apps"], "extras": ["iap-apps"]}) \
        == "2 +iap-apps"


def test_odev_home_prefers_legacy(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.odev_home() == tmp_path / "odoo"
    (tmp_path / "odev").mkdir()
    assert cli.odev_home() == tmp_path / "odev"


def test_worktrees_dir_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("ODOO_WT_WORKTREES", str(tmp_path))
    assert cli.worktrees_dir() == tmp_path
