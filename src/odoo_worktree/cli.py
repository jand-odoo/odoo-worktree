"""
odoo-worktree - create, browse and clean up odev worktrees.

    odoo-wt                  the manager: everything below is a key in it
    odoo-wt create <name>    make one, asking for the version once
    odoo-wt prune            find the finished ones and remove them

Two things about the Odoo setup shape the merge detection here.

Odoo's mergebot REBASES PR commits onto the target branch, so the merged commit
gets a new SHA and GitHub reports the PR as CLOSED rather than MERGED. Merge
detection therefore works by finding each commit's subject and author instant in
the target branch. Where a repo does merge normally and sets mergedAt, that is
believed too, but it is never the only signal.

odev manages only odoo, enterprise and design-themes. Anything else you clone
into a worktree - iap-apps, odoofin, upgrade - is scanned for merged work the
same way, and is removed properly rather than left registered with git.
"""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import json
import locale
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__, config, doctor, settings

def odev_home():
    """
    odev's home directory, decided the way odev decides it: installs that
    predate the move keep ~/odev for as long as it exists, newer ones use ~/odoo.
    """
    legacy = Path.home() / "odev"
    return legacy if legacy.is_dir() else Path.home() / "odoo"


def worktrees_dir():
    """
    Where odev puts its worktrees. odev offers no setting for this, so neither
    does odoo-wt: pointing it anywhere else would make `create` build in odev's
    folder and then look for the result in this one. $ODOO_WT_WORKTREES is an
    escape hatch for testing, and the doctor warns while it is set.
    """
    override = os.environ.get("ODOO_WT_WORKTREES")
    return Path(override).expanduser() if override else odev_home() / "worktrees"


def t3_enabled():
    """T3 Code is used when it is installed, unless turned off in settings."""
    return config.get("t3") != "off" and shutil.which("t3") is not None


def gh_enabled():
    return config.get("gh") != "off" and shutil.which("gh") is not None


WORKTREES_DIR = worktrees_dir()
CACHE_DIR = Path.home() / ".cache" / "odoo-worktree"
PR_CACHE = CACHE_DIR / "prs.json"
PR_CACHE_TTL = 7 * 24 * 3600
CONFIG_DIR = config.CONFIG_DIR
KEEP_FILE = CONFIG_DIR / "keep"
WORKERS = 12

# Worktrees named after a plain Odoo version are long-lived; never offer them up.
BASE_RE = re.compile(r"^(saas-)?\d+\.\d+$")
# Branches a PR can be merged into. Only these count as targets: odoo/odoofin and
# odoo/iap-apps take feature branches on origin itself rather than through a dev
# fork, so an unrestricted search would match a branch against its own upstream
# copy and conclude the worktree has no work of its own.
TARGET_RE = re.compile(r"^(master|(saas-)?\d+\.\d+)$")
# odev creates placeholder branches like "master-odev-l10n_mm" in repos you did
# not actually touch. They carry no commits of their own and are ignored.
ODEV_BRANCH_RE = re.compile(r"(?:^|-)odev-(?P<worktree>.+)$")
# The three repos odev manages. Anything else in a worktree (iap-apps, odoofin,
# upgrade) is yours, and odev will neither create nor remove it.
ODEV_REPOS = ("odoo", "enterprise", "design-themes")
# The version a branch was cut from, as its leading token: "19.0-odev-foo" is
# on 19.0, "master-l10n_xx-fix-dev" is on master.
VERSION_PREFIX_RE = re.compile(r"^(master|(?:saas-)?\d+\.\d+)(?=-|$)")
NUL = "\x00"  # git emits this via the %x00 format token; split output on it
# The markers are nicer as box glyphs, but a terminal that cannot encode them
# would draw mojibake across every row, so ask before using them.
GLYPHS = (sys.stdout.encoding or "").lower().replace("-", "").startswith("utf")

STATUS_ORDER = ["MERGED", "PARTIAL", "STALE", "ACTIVE", "DIRTY", "LEFTOVER", "BASE"]


def git(repo, *args, timeout=180):
    """
    Run git in `repo`; return (returncode, stdout, stderr) with output stripped.

    --no-optional-locks stops `git status` from refreshing .git/index behind
    our back: that rewrite would bump the index mtime that AGE is read from,
    and every worktree the manager checked would turn "today".
    """
    try:
        r = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo), *args],
            capture_output=True, text=True, timeout=timeout,
        )
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as exc:
        return 1, "", str(exc)


def git_ok(repo, *args, **kw):
    code, out, _ = git(repo, *args, **kw)
    return out if code == 0 else None


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------

NO_WORKTREES_HINT = "Create one with `odoo-wt create <name>`, or run `odoo-wt doctor`."


def discover_worktrees():
    """Worktree directories, or none when odev has not made the folder yet; the
    manager then offers to create the first one rather than refusing to start."""
    if not WORKTREES_DIR.is_dir():
        return []
    return sorted((p for p in WORKTREES_DIR.iterdir() if p.is_dir()), key=lambda p: p.name)


def discover_repos(worktree: Path):
    """Sub-directories of a worktree that are git repositories."""
    return sorted(p for p in worktree.iterdir() if p.is_dir() and (p / ".git").exists())


def common_dir(repo: Path):
    """The shared .git dir. Worktrees of the same repo share one, so it keys caches."""
    out = git_ok(repo, "rev-parse", "--git-common-dir")
    if not out:
        return None
    p = Path(out)
    return str(p if p.is_absolute() else (repo / p).resolve())


def gh_repo_of(repo: Path):
    url = git_ok(repo, "remote", "get-url", "origin") or ""
    m = re.search(r"github\.com[:/]([^/]+)/([^/\s.]+)", url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def upstream_branches(repo: Path):
    """Names of origin/* branches, used to resolve a branch's target."""
    out = git_ok(repo, "for-each-ref", "--format=%(refname:short)", "refs/remotes/origin")
    if not out:
        return set()
    return {line[len("origin/"):] for line in out.splitlines() if line.startswith("origin/")}


def resolve_target(branch: str, upstreams: set[str]):
    """
    Longest-prefix match, so "saas-19.3-l10n_xx-fix-dev" resolves to "saas-19.3"
    and not to some shorter branch that happens to share a prefix.

    Only version branches are candidates. Repos that take feature branches
    directly on origin publish "19.0-my_feature-dev" there, and
    matching a branch against its own upstream copy would make every commit look
    like it was already on the target.
    """
    best = None
    for cand in upstreams:
        if not TARGET_RE.match(cand):
            continue
        if branch == cand or branch.startswith(cand + "-"):
            if best is None or len(cand) > len(best):
                best = cand
    return best


def infer_target(repo: Path):
    """
    Target for a branch whose name carries no version prefix, such as the bare
    "odev-peppol_sg_c5" odev leaves in a hand-added repo. A version branch that
    already contains HEAD means the branch has no work of its own.
    """
    out = git_ok(repo, "for-each-ref", "--format=%(refname:short)",
                 "--contains", "HEAD", "refs/remotes/origin")
    if not out:
        return None
    for line in out.splitlines():
        name = line[len("origin/"):] if line.startswith("origin/") else line
        if TARGET_RE.match(name):
            return name
    return None


def pushed_ref(repo: Path, branch: str):
    """
    Where this branch lives remotely, or None if nowhere. The Odoo repos push to
    a personal `dev` fork; the smaller ones (iap-apps, odoofin, upgrade) take
    branches on origin itself, so both have to be tried.
    """
    for remote in ("dev", "origin"):
        if git_ok(repo, "rev-parse", "--verify", "-q", f"{remote}/{branch}"):
            return f"{remote}/{branch}"
    return None


def odev_repositories_dir():
    """
    Where odev keeps the base clones the worktrees are carved from, read from
    its own config so a moved checkout is picked up rather than guessed at.
    """
    cfg = Path.home() / ".config" / "odev" / "odev.cfg"
    base = Path.home() / "odoo" / "repositories"
    try:
        import configparser
        parser = configparser.ConfigParser()
        parser.read(cfg)
        base = Path(parser.get("paths", "repositories", fallback=str(base))).expanduser()
    except Exception:
        pass
    return base / "odoo"


def base_repos():
    """The base clones, keyed by name: odoo, enterprise, design-themes, iap-apps..."""
    root = odev_repositories_dir()
    if not root.is_dir():
        return {}
    return {p.name: p for p in sorted(root.iterdir()) if (p / ".git").is_dir()}


def all_odev_branches(repos=None):
    """Map worktree name -> [(repo_name, repo_path, branch)] in one pass over the
    base clones, so classifying 70 worktrees does not re-read every ref 70 times."""
    table = {}
    for repo_name, repo in (repos or base_repos()).items():
        out = git_ok(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
        if not out:
            continue
        for branch in out.splitlines():
            m = ODEV_BRANCH_RE.search(branch)
            if m:
                table.setdefault(m.group("worktree"), []).append((repo_name, repo, branch))
    return table


def leftover_contents(path: Path):
    """What survives in a worktree directory that holds no repos: odev removes
    its own three and leaves everything else, editor state included."""
    keep, meta = [], []
    try:
        for entry in sorted(path.iterdir()):
            (meta if entry.name in (".vscode", ".claude") else keep).append(entry.name)
    except OSError:
        pass
    return keep, meta


def odev_branches_for(name, repos=None):
    """
    Placeholder branches odev created for worktree `name` - "18.0-odev-<name>",
    or a bare "odev-<name>" in a repo added by hand. They track a version branch
    and carry nothing of their own, so removing the worktree should take them
    too; odev only manages to delete some of them.
    """
    found = []
    for repo_name, repo in (repos or base_repos()).items():
        out = git_ok(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
        if not out:
            continue
        for branch in out.splitlines():
            m = ODEV_BRANCH_RE.search(branch)
            if m and m.group("worktree") == name:
                found.append((repo_name, repo, branch))
    return found


# --------------------------------------------------------------------------
# per-repo scan
# --------------------------------------------------------------------------

def scan_repo(worktree: Path, repo: Path):
    """Collect branch, target, own commits and dirty state for one repo."""
    info = {
        "name": repo.name, "path": str(repo), "branch": None, "target": None,
        "commits": [], "uncommitted": 0, "unpushed": 0, "gh_repo": None,
        "common_dir": None, "error": None, "remote_ref": None,
        "odev_repo": repo.name in ODEV_REPOS,
    }
    branch = git_ok(repo, "branch", "--show-current")
    if not branch:
        info["error"] = "detached HEAD or unreadable branch"
        return info
    info["branch"] = branch
    info["gh_repo"] = gh_repo_of(repo)
    info["common_dir"] = common_dir(repo)

    target = resolve_target(branch, upstream_branches(repo)) or infer_target(repo)
    info["target"] = target
    if not target:
        info["error"] = "no matching origin/ target branch"
        return info

    status = git_ok(repo, "status", "--porcelain")
    info["uncommitted"] = len(status.splitlines()) if status else 0

    # Commits this branch has that the target does not. Empty => odev placeholder.
    out = git_ok(repo, "log", "--max-count=200",
                 "--format=%H%x00%s%x00%aI%x00%cI", f"origin/{target}..HEAD")
    if out:
        for line in out.splitlines():
            parts = line.split(NUL)
            if len(parts) == 4:
                info["commits"].append(
                    {"sha": parts[0], "subject": parts[1], "adate": parts[2],
                     "cdate": parts[3], "merged": False, "weak": False, "landed": None}
                )

    if info["commits"]:
        # Anything not yet pushed anywhere can't have been merged.
        info["remote_ref"] = pushed_ref(repo, branch)
        if info["remote_ref"] is None:
            info["unpushed"] = len(info["commits"])  # branch never pushed
        else:
            # Count only this branch's own commits: after a rebase the remote
            # branch can trail HEAD by thousands of unrelated commits, which
            # would otherwise be reported as "unpushed".
            ahead = git_ok(repo, "log", "--format=%H", f"{info['remote_ref']}..HEAD") or ""
            missing = set(ahead.split())
            info["unpushed"] = sum(1 for c in info["commits"] if c["sha"] in missing)
    return info


def iso_ts(s):
    """ISO-8601 to an epoch instant, so the same commit compares equal whatever
    timezone offset git happened to render it with."""
    d = parse_iso(s)
    return d.timestamp() if d else None


def parse_iso(s):
    try:
        return datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None


# --------------------------------------------------------------------------
# upstream subject index
# --------------------------------------------------------------------------

def build_subject_index(jobs):
    """
    jobs: {(common_dir, target): (sample_repo_path, earliest_needed_datetime)}

    One `git log` per (repo, target) instead of one per commit. Returns
    {(common_dir, target): {subject: set(author_dates)}}.
    """
    index = {}

    def work(key, repo_path, since):
        cd, target = key
        out = git_ok(Path(repo_path), "log", f"origin/{target}",
                     f"--since={since.isoformat()}", "--format=%s%x00%aI",
                     timeout=300)
        table = {}
        if out:
            for line in out.splitlines():
                subject, _, adate = line.partition(NUL)
                bucket = table.setdefault(subject, set())
                ts = iso_ts(adate)
                if ts is not None:
                    bucket.add(ts)
        return key, table

    with futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        tasks = [pool.submit(work, k, v[0], v[1]) for k, v in jobs.items()]
        for t in futures.as_completed(tasks):
            key, table = t.result()
            index[key] = table
    return index


# --------------------------------------------------------------------------
# the keep list
# --------------------------------------------------------------------------

def load_keep():
    """
    Worktree names the picker must never tick on its own. One exact name per
    line; everything after a # is a comment.
    """
    try:
        lines = KEEP_FILE.read_text().splitlines()
    except OSError:
        return set()
    return {name for name in (l.split("#")[0].strip() for l in lines) if name}


def save_keep(names):
    """Returns an error string, or None on success."""
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        KEEP_FILE.write_text("".join(f"{n}\n" for n in sorted(names)))
    except OSError as exc:
        return str(exc)
    return None


# --------------------------------------------------------------------------
# pull requests (context only)
# --------------------------------------------------------------------------

def load_pr_cache():
    try:
        return json.loads(PR_CACHE.read_text())
    except (OSError, ValueError):
        return {}


def save_pr_cache(cache):
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        PR_CACHE.write_text(json.dumps(cache))
    except OSError:
        pass


def fetch_prs(pairs, use_cache=True):
    """pairs: set of (gh_repo, branch). Returns {(gh_repo, branch): pr or None}."""
    if not gh_enabled():
        return {}
    cache = load_pr_cache() if use_cache else {}
    now = time.time()
    result, todo = {}, []
    for gh_repo, branch in pairs:
        entry = cache.get(f"{gh_repo}#{branch}")
        if entry and now - entry.get("ts", 0) < PR_CACHE_TTL:
            result[(gh_repo, branch)] = entry.get("pr")
        else:
            todo.append((gh_repo, branch))

    def work(pair):
        gh_repo, branch = pair
        try:
            r = subprocess.run(
                ["gh", "pr", "list", "--repo", gh_repo, "--head", branch,
                 "--state", "all", "--limit", "5",
                 "--json", "number,state,url,title,mergedAt"],
                capture_output=True, text=True, timeout=60,
            )
            if r.returncode != 0:
                return pair, None
            data = json.loads(r.stdout or "[]")
            return pair, (data[0] if data else None)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            return pair, None

    if todo:
        with futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for pair, pr in pool.map(work, todo):
                result[pair] = pr
                cache[f"{pair[0]}#{pair[1]}"] = {"ts": now, "pr": pr}
        save_pr_cache(cache)
    return result


# --------------------------------------------------------------------------
# classification
# --------------------------------------------------------------------------

def classify(wt, stale_days):
    """Assign a status to one scanned worktree. Mutates and returns it."""
    if BASE_RE.match(wt["name"]):
        wt["status"] = "BASE"
        wt["note"] = "version worktree"
        return wt

    repos = wt["repos"]
    if not repos:
        # odev removed its three repos and left the directory standing.
        keep, meta = leftover_contents(Path(wt["path"]))
        bits = []
        if keep:
            bits.append(f"{len(keep)} file{'s' * (len(keep) != 1)} kept")
        if meta and not keep:
            bits.append("editor state only")
        wt["status"] = "LEFTOVER"
        wt["note"] = ", ".join(bits) or "empty"
        return wt

    errors = [r for r in repos if r["error"]]
    uncommitted = sum(r["uncommitted"] for r in repos)
    # Repos with commits of their own; the rest are odev placeholders.
    work_repos = [r for r in repos if r["commits"]]
    unmerged_unpushed = sum(
        r["unpushed"] for r in work_repos
        if not all(c["merged"] for c in r["commits"])
    )

    if uncommitted or unmerged_unpushed:
        bits = []
        if uncommitted:
            bits.append(f"{uncommitted} uncommitted")
        if unmerged_unpushed:
            bits.append(f"{unmerged_unpushed} unpushed")
        wt["status"] = "DIRTY"
        wt["note"] = ", ".join(bits)
        return wt

    if not work_repos:
        wt["status"] = "STALE" if wt["age_days"] >= stale_days else "ACTIVE"
        wt["note"] = "no commits of its own"
        return wt

    fully = [r for r in work_repos if all(c["merged"] for c in r["commits"])]
    if len(fully) == len(work_repos):
        wt["status"] = "MERGED"
        weak = any(c["weak"] for r in work_repos for c in r["commits"])
        n = sum(len(r["commits"]) for r in work_repos)
        wt["note"] = f"{n} commit{'s' * (n != 1)} landed" + (" (subject-only match)" if weak else "")
    elif fully:
        missing = [r["name"] for r in work_repos if r not in fully]
        wt["status"] = "PARTIAL"
        wt["note"] = "not landed in " + ", ".join(missing)
    else:
        wt["status"] = "STALE" if wt["age_days"] >= stale_days else "ACTIVE"
        n = sum(len(r["commits"]) for r in work_repos)
        wt["note"] = f"{n} commit{'s' * (n != 1)} not upstream"

    if errors:
        wt["note"] += f" [{len(errors)} repo error{'s' * (len(errors) != 1)}]"
    return wt


def scan_all(stale_days, do_fetch=True, use_cache=True, quiet=False):
    def say(msg):
        if not quiet:
            print(msg, file=sys.stderr, flush=True)

    worktrees = discover_worktrees()
    if not worktrees:
        sys.exit(f"No odev worktrees found in {WORKTREES_DIR}.\n{NO_WORKTREES_HINT}")
    say(f"Scanning {len(worktrees)} worktrees in {WORKTREES_DIR} ...")

    # ---- pass 1: read every repo in every worktree
    scanned = []
    with futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        jobs = {}
        for wt in worktrees:
            for repo in discover_repos(wt):
                jobs[pool.submit(scan_repo, wt, repo)] = wt
        collected = {}
        for fut in futures.as_completed(jobs):
            collected.setdefault(jobs[fut].name, []).append(fut.result())
    for wt in worktrees:
        scanned.append({"name": wt.name, "path": str(wt),
                        "repos": sorted(collected.get(wt.name, []), key=lambda r: r["name"])})

    # ---- fetch: once per shared object store, not once per worktree
    if do_fetch:
        stores = {}
        for wt in scanned:
            for r in wt["repos"]:
                if r["common_dir"] and r["common_dir"] not in stores:
                    stores[r["common_dir"]] = (r["path"], r["name"])
        if stores:
            say(f"Fetching {len(stores)} repositories ...")
            t0 = time.time()
            with futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
                list(pool.map(
                    lambda pr: git(Path(pr[0]), "fetch", "origin", "--prune", timeout=600),
                    stores.values()))
            say(f"Fetched in {time.time() - t0:.1f}s")
            # refs moved, so re-read commit lists
            with futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
                jobs = {}
                for wt in scanned:
                    for r in wt["repos"]:
                        jobs[pool.submit(scan_repo, Path(wt["path"]), Path(r["path"]))] = wt["name"]
                redone = {}
                for fut in futures.as_completed(jobs):
                    redone.setdefault(jobs[fut], []).append(fut.result())
            for wt in scanned:
                wt["repos"] = sorted(redone.get(wt["name"], wt["repos"]), key=lambda r: r["name"])

    # ---- pass 2: one subject index per (repo, target)
    index_jobs = {}
    for wt in scanned:
        for r in wt["repos"]:
            if not r["commits"] or not r["common_dir"] or not r["target"]:
                continue
            key = (r["common_dir"], r["target"])
            oldest = min(parse_iso(c["adate"]) or datetime.now(timezone.utc)
                         for c in r["commits"]) - timedelta(days=7)
            if key not in index_jobs or oldest < index_jobs[key][1]:
                index_jobs[key] = (r["path"], oldest)
    if index_jobs:
        say(f"Indexing {len(index_jobs)} target branches ...")
    index = build_subject_index(index_jobs)

    # ---- pass 3: mark merged commits
    for wt in scanned:
        for r in wt["repos"]:
            table = index.get((r["common_dir"], r["target"]), {})
            for c in r["commits"]:
                dates = table.get(c["subject"])
                if dates is None:
                    continue
                c["merged"] = True
                # A rebase preserves the author date exactly; matching it too
                # guards against two commits that merely share a subject.
                ts = iso_ts(c["adate"])
                c["weak"] = ts is None or ts not in dates

    # ---- age + PR context
    now = datetime.now(timezone.utc)
    for wt in scanned:
        dates = [parse_iso(c["cdate"]) for r in wt["repos"] for c in r["commits"]]
        dates = [d for d in dates if d]
        if not dates:
            for r in wt["repos"]:
                head = git_ok(Path(r["path"]), "log", "-1", "--format=%cI")
                d = parse_iso(head) if head else None
                if d:
                    dates.append(d)
        wt["age_days"] = (now - max(dates)).days if dates else 0

    pairs = {(r["gh_repo"], r["branch"]) for wt in scanned for r in wt["repos"]
             if r["commits"] and r["gh_repo"] and r["branch"]}
    if pairs:
        say(f"Looking up {len(pairs)} pull requests ...")
    prs = fetch_prs(pairs, use_cache=use_cache)
    for wt in scanned:
        for r in wt["repos"]:
            r["pr"] = prs.get((r["gh_repo"], r["branch"]))

    # ---- pass 4: trust a genuine merge where GitHub reports one.
    # odoo/odoo goes through the mergebot and always reads CLOSED, but the
    # smaller repos merge normally and set mergedAt. Only commits written before
    # the merge are covered, so reusing a branch afterwards is not mistaken for
    # more landed work.
    for wt in scanned:
        for r in wt["repos"]:
            pr = r.get("pr")
            merged_at = iso_ts(pr["mergedAt"]) if pr and pr.get("mergedAt") else None
            if merged_at is None:
                continue
            for c in r["commits"]:
                ts = iso_ts(c["adate"])
                if not c["merged"] and ts is not None and ts <= merged_at:
                    c["merged"] = True
                    c["via_pr"] = pr["number"]

    branch_table = all_odev_branches()
    for wt in scanned:
        wt["odev_branches"] = [
            {"repo": name, "repo_path": str(path), "branch": branch}
            for name, path, branch in branch_table.get(wt["name"], [])
        ]

    kept = load_keep()
    for wt in scanned:
        wt["kept"] = wt["name"] in kept
        classify(wt, stale_days)
    return scanned


# --------------------------------------------------------------------------
# presentation
# --------------------------------------------------------------------------

def pr_label(wt):
    labels = []
    for r in wt["repos"]:
        pr = r.get("pr")
        if pr:
            labels.append(f"#{pr['number']} {pr['state'].lower()}")
    if not labels:
        return "no PR"
    uniq = sorted(set(labels))
    return uniq[0] if len(uniq) == 1 else uniq[0] + f" +{len(uniq) - 1}"


def age_label(days):
    if days < 1:
        return "today"
    if days < 60:
        return f"{days}d"
    if days < 365:
        return f"{days // 30}mo"
    return f"{days // 365}y"


def sort_key(wt):
    try:
        rank = STATUS_ORDER.index(wt["status"])
    except ValueError:
        rank = len(STATUS_ORDER)
    return (rank, -wt["age_days"], wt["name"])


def row_text(wt, name_w):
    return (f"{wt['status']:<9}{'*' if wt.get('kept') else ' '}{wt['name']:<{name_w}}  "
            f"{age_label(wt['age_days']):>6}  {pr_label(wt):<18}  {wt['note']}")


def print_report(worktrees):
    ordered = sorted(worktrees, key=sort_key)
    name_w = max([len(w["name"]) for w in ordered] + [10]) + 2
    current = None
    for wt in ordered:
        if wt["status"] != current:
            current = wt["status"]
            print(f"\n{current}")
        print("  " + row_text(wt, name_w))
    counts = {}
    for wt in ordered:
        counts[wt["status"]] = counts.get(wt["status"], 0) + 1
    print("\n" + ", ".join(f"{counts[s]} {s.lower()}" for s in STATUS_ORDER if s in counts))


def dir_size(path):
    try:
        r = subprocess.run(["du", "-sb", str(path)], capture_output=True,
                           text=True, timeout=120)
        return int(r.stdout.split()[0]) if r.returncode == 0 else 0
    except (subprocess.TimeoutExpired, ValueError, IndexError, OSError):
        return 0


def human(nbytes):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if nbytes < 1024 or unit == "TB":
            return f"{nbytes:.1f} {unit}"
        nbytes /= 1024


# --------------------------------------------------------------------------
# interactive picker
# --------------------------------------------------------------------------

def pick(worktrees):
    """Curses multi-select. Returns the chosen worktree dicts, or [] if cancelled."""
    import curses

    ordered = sorted(worktrees, key=sort_key)
    name_w = max([len(w["name"]) for w in ordered] + [10]) + 2
    # Both are finished work: MERGED landed upstream, LEFTOVER is a directory a
    # previous removal could not finish clearing.
    done = {"MERGED", "LEFTOVER"}

    def prunable():
        """The rows `a` acts on: finished work that is not on the keep list."""
        return {i for i, wt in enumerate(ordered)
                if wt["status"] in done and not wt["kept"]}

    selected = prunable()
    was_kept = {wt["name"] for wt in ordered if wt["kept"]}

    def run(scr):
        curses.curs_set(0)
        if curses.has_colors():
            curses.use_default_colors()
            for i, fg in enumerate(
                (curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_CYAN,
                 curses.COLOR_WHITE, curses.COLOR_RED, curses.COLOR_MAGENTA), start=1
            ):
                curses.init_pair(i, fg, -1)
        colors = {"MERGED": 1, "PARTIAL": 2, "STALE": 3,
                  "ACTIVE": 4, "DIRTY": 5, "BASE": 6, "LEFTOVER": 2}
        pos, top = 0, 0
        while True:
            scr.erase()
            height, width = scr.getmaxyx()
            body = max(1, height - 4)
            if pos < top:
                top = pos
            elif pos >= top + body:
                top = pos - body + 1

            header = (f"{'':5}{'STATUS':<9} {'WORKTREE':<{name_w}}  "
                      f"{'AGE':>6}  {'PR':<18}  NOTE")
            scr.addnstr(0, 0, header, width - 1, curses.A_BOLD)

            for row in range(body):
                idx = top + row
                if idx >= len(ordered):
                    break
                wt = ordered[idx]
                mark = " [x] " if idx in selected else " [ ] "
                line = mark.ljust(4) + row_text(wt, name_w)
                attr = curses.color_pair(colors.get(wt["status"], 0))
                if idx == pos:
                    attr |= curses.A_REVERSE
                scr.addnstr(row + 1, 0, line.ljust(width - 1), width - 1, attr)

            scr.addnstr(height - 2, 0,
                        f"{len(selected)} selected of {len(ordered)}",
                        width - 1, curses.A_BOLD)
            scr.addnstr(height - 1, 0,
                        "space toggle  a merged+leftover  n none  "
                        "w keep  enter confirm  q quit",
                        width - 1, curses.A_DIM)
            scr.refresh()

            key = scr.getch()
            if key in (ord("q"), 27):
                return []
            if key in (curses.KEY_DOWN, ord("j")):
                pos = min(pos + 1, len(ordered) - 1)
            elif key in (curses.KEY_UP, ord("k")):
                pos = max(pos - 1, 0)
            elif key == curses.KEY_NPAGE:
                pos = min(pos + body, len(ordered) - 1)
            elif key == curses.KEY_PPAGE:
                pos = max(pos - body, 0)
            elif key == curses.KEY_HOME:
                pos = 0
            elif key == curses.KEY_END:
                pos = len(ordered) - 1
            elif key == ord(" "):
                selected.symmetric_difference_update({pos})
            elif key == ord("a"):
                merged = prunable()
                # Off when they are all already on, so the key works both ways.
                # In-place methods, not `-=` / `|=`: augmented assignment would
                # rebind `selected` as a local and shadow the enclosing one.
                if merged and merged <= selected:
                    selected.difference_update(merged)
                else:
                    selected.update(merged)
            elif key == ord("w"):
                wt = ordered[pos]
                wt["kept"] = not wt["kept"]
                if wt["kept"]:
                    selected.discard(pos)
            elif key == ord("n"):
                selected.clear()
            elif key in (curses.KEY_ENTER, 10, 13):
                return [ordered[i] for i in sorted(selected)]

    chosen = curses.wrapper(run)

    now_kept = {wt["name"] for wt in ordered if wt["kept"]}
    if now_kept != was_kept:
        # Names for worktrees that are gone stay in the file: this run only
        # knows about the ones on screen.
        on_screen = {wt["name"] for wt in ordered}
        error = save_keep((load_keep() - on_screen) | now_kept)
        if error:
            print(f"! could not write {KEEP_FILE}: {error}", file=sys.stderr)
    return chosen


# --------------------------------------------------------------------------
# removal
# --------------------------------------------------------------------------

def risk_notes(wt):
    """
    Work in this worktree that exists nowhere else. Extra repos are where it
    hides: odev never managed them, so nothing else warns before they go.
    """
    notes = []
    if wt.get("kept"):
        notes.append("on the keep list")
    for r in wt["repos"]:
        if r["uncommitted"]:
            notes.append(f"{r['name']}: {r['uncommitted']} uncommitted file"
                         f"{'s' * (r['uncommitted'] != 1)}")
        stranded = [c for c in r["commits"] if not c["merged"]]
        if stranded and not r["remote_ref"]:
            for c in stranded[:3]:
                notes.append(f"{r['name']}: {c['sha'][:8]} {c['subject']}")
            if len(stranded) > 3:
                notes.append(f"{r['name']}: +{len(stranded) - 3} more, on no remote")
            else:
                notes.append(f"{r['name']}: on no remote")
    keep, _ = leftover_contents(Path(wt["path"]))
    if wt["status"] == "LEFTOVER" and keep:
        shown = ", ".join(n if len(n) <= 34 else n[:31] + "..." for n in keep[:3])
        notes.append(f"keeps {shown}"
                     + (f" +{len(keep) - 3} more" if len(keep) > 3 else ""))
    return notes


def remove_worktree(wt, verbose=True):
    """
    Take a worktree apart completely. odev only knows about odoo, enterprise and
    design-themes: it leaves any repo you added yourself still registered with
    git, leaves some of its own placeholder branches behind, and leaves the
    directory standing with whatever else was in it.
    """
    errors = []

    def say(msg):
        if verbose:
            print(msg)

    path = Path(wt["path"])
    extras = [r for r in wt["repos"] if not r["odev_repo"]]
    odev_owned = [r for r in wt["repos"] if r["odev_repo"]]

    # 1. Deregister repos odev does not manage, so git is not left with a
    #    dangling worktree entry pointing at a deleted directory.
    for r in extras:
        main = Path(r["common_dir"]).parent if r["common_dir"] else None
        if main is None or not main.is_dir():
            errors.append(f"{r['name']}: cannot locate its base clone")
            continue
        say(f"  $ git -C {main.name} worktree remove --force {r['name']}")
        code, _, err = git(main, "worktree", "remove", "--force", r["path"], timeout=300)
        if code != 0:
            errors.append(f"{r['name']}: {err or 'worktree remove failed'}")

    # 2. Hand the repos odev created back to odev.
    if odev_owned:
        cmd = ["odev", "worktree", "-r", wt["name"], "-f"]
        say(f"  $ {' '.join(cmd)}")
        try:
            if subprocess.run(cmd, timeout=900).returncode != 0:
                errors.append("odev worktree -r failed")
        except (subprocess.TimeoutExpired, OSError) as exc:
            errors.append(f"odev: {exc}")

    # Stop here if a repo is still checked out. Carrying on would delete the
    # directory out from under a live registration and leave git holding a
    # prunable entry - the leftover state this command exists to prevent.
    if errors:
        errors.append("stopped before touching branches or the directory")
        return False, errors

    # 3. Placeholder branches. They track a version branch and hold nothing of
    #    their own, but odev only deletes some of them.
    for entry in wt.get("odev_branches", []):
        repo = Path(entry["repo_path"])
        code, _, err = git(repo, "branch", "-D", entry["branch"])
        if code == 0:
            say(f"  - {entry['repo']}: deleted branch {entry['branch']}")
        elif "not found" not in err:
            errors.append(f"{entry['repo']}: {err or 'branch -D failed'}")

    # 4. Whatever is left: editor state, notes, spreadsheets.
    if path.exists() and not errors:
        try:
            shutil.rmtree(path)
            say(f"  - removed {path}")
        except OSError as exc:
            errors.append(f"rmtree: {exc}")

    # 5. Its T3 Code project, threads included: they belong to work that is
    #    being thrown away, and a project left behind points at nothing. Only
    #    once the directory is gone, and a failure here does not fail the
    #    removal - the worktree is already gone either way.
    if not errors:
        status, message = unregister_from_t3(path, force=True)
        if status == "removed":
            say(f"  - {message}")
        elif status == "error":
            say(f"  ! T3: {message}")

    return not errors, errors


def confirm_risky(wt, notes):
    """Ask about one worktree, at the moment its risk is known."""
    print(f"\n  {wt['name']} has work that is not upstream:")
    for note in notes:
        print(f"      {note}")
    try:
        return (input("  Remove it anyway? [y]es / [N]o / [a]ll / [q]uit: ")
                .strip().lower())
    except (EOFError, KeyboardInterrupt):
        print()
        return "q"


def remove(chosen, dry_run=False, force=False):
    print("\nMeasuring ...", file=sys.stderr)
    with futures.ThreadPoolExecutor(max_workers=8) as pool:
        sizes = list(pool.map(lambda wt: dir_size(wt["path"]), chosen))
    total = sum(sizes)

    print(f"\nAbout to remove {len(chosen)} worktree(s), reclaiming ~{human(total)}:\n")
    for wt, size in zip(chosen, sizes):
        branches = len(wt.get("odev_branches", []))
        extra = f"   +{branches} odev branch{'es' * (branches != 1)}" if branches else ""
        print(f"  {wt['name']:<32} {wt['status']:<9} {human(size):>9}   {wt['note']}{extra}")
        for note in risk_notes(wt):
            print(f"      ! {note}")

    if dry_run:
        print("\n--dry-run: nothing removed.")
        return 0

    try:
        with_t3 = ", with their T3 projects and threads" if t3_enabled() else ""
        answer = input(f"\nRemove these {len(chosen)} worktree(s){with_t3}? [y/N] "
                       ).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        answer = ""
    if answer not in ("y", "yes"):
        print("Aborted, nothing removed.")
        return 0

    failed, skipped, removed, done = [], [], [], 0
    approve_rest = force
    for wt in chosen:
        notes = risk_notes(wt)
        if notes and not approve_rest:
            choice = confirm_risky(wt, notes)
            if choice == "q":
                print("Stopped.")
                break
            if choice == "a":
                approve_rest = True
            elif choice not in ("y", "yes"):
                skipped.append(wt["name"])
                continue

        print(f"\n{wt['name']}")
        ok, errors = remove_worktree(wt)
        if ok:
            done += 1
            removed.append(wt["name"])
        else:
            failed.append(wt["name"])
            for err in errors:
                print(f"  ! {err}", file=sys.stderr)

    if any(wt["name"] in removed for wt in chosen if wt.get("kept")):
        save_keep(load_keep() - set(removed))

    print(f"\nRemoved {done}/{len(chosen)} worktree(s).")
    if skipped:
        print("Kept: " + ", ".join(skipped))
    if failed:
        print("Failed: " + ", ".join(failed), file=sys.stderr)
        return 1
    return 0


# --------------------------------------------------------------------------
# fast scan, for the manager
# --------------------------------------------------------------------------

def valid_worktree_name(name):
    """
    Usable both as a directory under the worktrees dir and as the tail of a
    branch name, since odev builds `<version>-odev-<name>` out of it.
    """
    return bool(name) and not name.startswith(".") and len(name) <= 100 \
        and re.fullmatch(r"[A-Za-z0-9._-]+", name) is not None


def copy_to_clipboard(text):
    """None on success, else why not. Whichever of the three is installed."""
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--input"]):
        if not shutil.which(cmd[0]):
            continue
        try:
            subprocess.run(cmd, input=text, text=True, timeout=10, check=True)
            return None
        except (subprocess.SubprocessError, OSError) as exc:
            return str(exc)
    return "no wl-copy, xclip or xsel on PATH"


def repo_gitdir(repo: Path):
    """
    The real git directory of a repo. In a worktree `.git` is a file pointing at
    it, so reaching the refs costs a read rather than the subprocess-per-repo
    the merge scan needs.
    """
    dot = repo / ".git"
    try:
        if not dot.is_file():
            return dot
        gitdir = Path(dot.read_text().partition("gitdir:")[2].strip())
        return gitdir if gitdir.is_absolute() else (repo / gitdir).resolve()
    except (OSError, ValueError):
        return None


def head_branch(repo: Path):
    """Branch name read straight from the ref files."""
    gitdir = repo_gitdir(repo)
    if gitdir is None:
        return None
    try:
        head = (gitdir / "HEAD").read_text().strip()
    except (OSError, ValueError):
        return None
    if head.startswith("ref: refs/heads/"):
        return head[len("ref: refs/heads/"):]
    return f"{head[:8]} (detached)" if head else None


def last_activity(repos, fallback: Path):
    """
    When a worktree was last worked on. Its directory mtime is no use: that only
    moves when an entry is added or removed at that level, so editing a file
    deep inside never touches it and a worktree edited yesterday reads as forty
    days old. Every git operation rewrites .git/index, which makes its mtime the
    honest signal and costs one stat per repo.
    """
    newest = 0
    for repo in repos:
        gitdir = repo_gitdir(repo)
        if gitdir is None:
            continue
        for entry in ("index", "HEAD"):
            try:
                newest = max(newest, (gitdir / entry).stat().st_mtime)
            except OSError:
                pass
    if newest:
        return newest
    try:  # a leftover directory has no repos left to ask
        return fallback.stat().st_mtime
    except OSError:
        return 0


def worktree_state(path):
    """
    Whether a worktree is holding work: uncommitted files, or commits of its
    own. "Of its own" is measured against the version branch it was cut from
    and never against where it was pushed - a rebased branch runs thousands of
    commits ahead of its stale pushed copy, and reporting that as work in
    progress would put a wrong number on most rows. The version is the leading
    token of the branch name, which is how odev names them and how the rest of
    this file reads them back.
    """
    dirty, commits = False, 0
    try:
        repos = discover_repos(Path(path))
    except OSError:
        return {"dirty": False, "commits": 0}
    for repo in repos:
        # Plain --porcelain, untracked included, because that is what
        # scan_repo counts and what prune warns about before deleting. A new
        # module or migration directory is entirely untracked and is the work.
        if git_ok(repo, "status", "--porcelain", timeout=60):
            dirty = True
        m = VERSION_PREFIX_RE.match(head_branch(repo) or "")
        if not m:
            continue
        count = git_ok(repo, "rev-list", "--count", f"origin/{m.group(1)}..HEAD",
                       timeout=60)
        if count and count.isdigit():
            commits += int(count)
    return {"dirty": dirty, "commits": commits}


def state_marker(state):
    """(text, colour) for the gutter. None means it is still being looked up."""
    if state is None:
        return ("\u00b7" if GLYPHS else ".", 0)
    if state["dirty"]:
        return ("\u25cf" if GLYPHS else "*", 5)
    if state["commits"]:
        n = state["commits"]
        return ("\u2191" if GLYPHS else "^") + (str(n) if n < 100 else "99+"), 4
    return "", 0


def quick_scan():
    """Every worktree with its branch and repos, without touching the network."""
    rows = []
    for wt in discover_worktrees():
        repos = discover_repos(wt)
        names = [r.name for r in repos]
        branches = [b for b in (head_branch(r) for r in repos) if b]
        # A placeholder says nothing about the task; prefer the branch you made.
        real = [b for b in branches if not ODEV_BRANCH_RE.search(b)]
        mtime = last_activity(repos, wt)
        rows.append({
            "name": wt.name,
            "path": str(wt),
            "repos": names,
            "extras": [n for n in names if n not in ODEV_REPOS],
            "branch": (real or branches or [None])[0],
            "base": bool(BASE_RE.match(wt.name)),
            "mtime": mtime,
            "fingerprint": (tuple(names), mtime),
            "age_days": max(0, int((time.time() - mtime) / 86400)) if mtime else 0,
        })
    return rows


SORT_MODES = ("recent", "name", "oldest")
# Dirty state survives between screens, so coming back from the editor or a
# rename does not pay for the whole sweep again. A worktree is re-checked when
# its repos or their .git/index change, and in any case once the entry is old:
# editing a file in the editor dirties a repo without touching its index.
STATE_CACHE = {}
STATE_TTL = 60


def sort_rows(rows, mode):
    """`recent` puts what you touched today at the top, which is what you want
    on opening; `oldest` puts the cleanup candidates there instead."""
    if mode == "name":
        return sorted(rows, key=lambda r: r["name"])
    if mode == "oldest":
        return sorted(rows, key=lambda r: (r["mtime"], r["name"]))
    return sorted(rows, key=lambda r: (-r["mtime"], r["name"]))


def worktree_version(path: Path):
    """The version its repos are on, taken from the leading token of a branch."""
    for repo in discover_repos(path):
        m = VERSION_PREFIX_RE.match(head_branch(repo) or "")
        if m:
            return m.group(1)
    return None


def repos_label(row):
    if not row["repos"]:
        return "leftover"
    if not row["extras"]:
        return str(len(row["repos"]))
    return f"{len(row['repos'])} +{','.join(row['extras'])}"


def scan_one(path: Path):
    """
    Enough of a worktree to decide whether removing it would lose anything.
    Merge state is not resolved here, so a commit that is pushed nowhere counts
    as at risk - which is the safe way to be wrong.
    """
    repos = [scan_repo(path, r) for r in discover_repos(path)]
    wt = {
        "name": path.name, "path": str(path), "repos": repos,
        "status": "LEFTOVER" if not repos else "",
        "note": "", "age_days": 0,
        "odev_branches": [
            {"repo": name, "repo_path": str(repo), "branch": branch}
            for name, repo, branch in odev_branches_for(path.name)
        ],
    }
    return wt


# --------------------------------------------------------------------------
# rename
# --------------------------------------------------------------------------

def rename_worktree(old_path: Path, new_name: str):
    """
    Move every repo with `git worktree move` so the registration follows, carry
    the loose files across, then rename odev's placeholder branches to match.
    """
    if not valid_worktree_name(new_name):
        return False, ["not a usable worktree name"]
    new_path = old_path.parent / new_name
    if new_path.exists():
        return False, [f"{new_name} already exists"]

    repos = discover_repos(old_path)
    errors = []
    try:
        new_path.mkdir(parents=True)
    except OSError as exc:
        return False, [str(exc)]

    moved = []
    for repo in repos:
        common = common_dir(repo)
        main = Path(common).parent if common else None
        if main is None or not main.is_dir():
            errors.append(f"{repo.name}: cannot locate its base clone")
            break
        code, _, err = git(main, "worktree", "move", str(repo),
                           str(new_path / repo.name), timeout=300)
        if code != 0:
            errors.append(f"{repo.name}: {err or 'worktree move failed'}")
            break
        moved.append((main, repo))

    if errors:
        # Put back what already moved, so a half-done rename does not survive.
        for main, repo in reversed(moved):
            git(main, "worktree", "move", str(new_path / repo.name), str(repo), timeout=300)
        shutil.rmtree(new_path, ignore_errors=True)
        return False, errors

    for entry in list(old_path.iterdir()):
        try:
            shutil.move(str(entry), str(new_path / entry.name))
        except OSError as exc:
            errors.append(f"{entry.name}: {exc}")
    try:
        old_path.rmdir()
    except OSError:
        pass

    for repo_name, repo, branch in odev_branches_for(old_path.name):
        m = ODEV_BRANCH_RE.search(branch)
        renamed = branch[:m.start("worktree")] + new_name
        code, _, err = git(repo, "branch", "-m", branch, renamed)
        if code != 0:
            errors.append(f"{repo_name}: {err or 'branch -m failed'}")

    return not errors, errors


# --------------------------------------------------------------------------
# manager
# --------------------------------------------------------------------------

def manager_screen(rows, message="", sort_mode="recent"):
    """
    One pass of the manager. Returns (action, row, sort_mode); action is one of
    quit, path, code, add, delete, rename, create, prune. `create` carries the
    filter text rather than a row, because a search that found nothing is
    exactly when you want to make the thing you were looking for.
    """
    import curses

    gutter = 5
    state = {"pos": 0, "top": 0, "filter": "", "before": "", "typing": False,
             "sort": sort_mode if sort_mode in SORT_MODES else SORT_MODES[0]}
    kept = load_keep()
    was_kept = set(kept)
    longest_branch = max([len(r["branch"] or "") for r in rows] + [12])
    # Whether a worktree is dirty costs a git call per repo, far too slow to
    # hold up the first frame. The list is worth reading without it, so it is
    # filled in behind the screen and the rows redraw as the answers land -
    # and a still-good answer from the last screen is reused rather than asked
    # for again, which is what makes coming back from the editor instant.
    states, pending = {}, {}
    pool = futures.ThreadPoolExecutor(max_workers=WORKERS)
    for r in rows:
        hit = STATE_CACHE.get(r["path"])
        if hit and hit[0] == r["fingerprint"] and time.time() - hit[1] < STATE_TTL:
            states[r["name"]] = hit[2]
        else:
            pending[pool.submit(worktree_state, r["path"])] = r

    def drain():
        for fut in [f for f in pending if f.done()]:
            row = pending.pop(fut)
            try:
                found = fut.result()
            except Exception:
                found = {"dirty": False, "commits": 0}
            states[row["name"]] = found
            STATE_CACHE[row["path"]] = (row["fingerprint"], time.time(), found)

    def visible():
        ordered = sort_rows(rows, state["sort"])
        needle = state["filter"].lower()
        if not needle:
            return ordered
        return [r for r in ordered
                if needle in r["name"].lower()
                or needle in (r["branch"] or "").lower()]

    def help_screen(scr):
        keys = [
            ("enter, v", f"open the worktree in the editor ({config.get('editor')})"),
            ("t", "open it in T3 Code, registering it as a project"
                  if t3_enabled() else "T3 Code (not in use: see settings)"),
            ("c", "create a new worktree"),
            ("a", "add a repository to this one"),
            ("r", "rename it"),
            ("d", "delete it, after showing what would be lost"),
            ("g", "prune: scan every worktree, remove the finished ones"),
            ("p", "print its path and exit"),
            ("/", "filter by name or branch"),
            ("s", "cycle the sort: recent, name, oldest"),
            ("y", "copy its branch name to the clipboard"),
            ("w", "keep it: never ticked for removal by prune"),
            (",", "settings, and a check of what is installed"),
            ("j k, arrows, pgup, pgdn, home, end", "move"),
            ("q, esc", "quit"),
        ]
        marks = [
            ("\u25cf" if GLYPHS else "*", "uncommitted changes"),
            (("\u2191" if GLYPHS else "^") + "3",
             "3 commits of its own, on top of its version branch"),
            ("\u00b7" if GLYPHS else ".", "still being checked"),
            ("*", "on the keep list, before the name"),
            ("magenta", "a version worktree (18.0, master): long-lived"),
            ("yellow", "leftover: no repositories left in the directory"),
        ]
        scr.erase()
        height, width = scr.getmaxyx()
        line = 0

        def put(text="", attr=curses.A_NORMAL, indent=0):
            nonlocal line
            if line < height - 1 and text:
                scr.addnstr(line, indent, text, max(1, width - indent - 1), attr)
            line += 1

        put("keys", curses.A_BOLD)
        for key, what in keys:
            put(f"{key:<38}{what}", indent=2)
        put()
        put("markers", curses.A_BOLD)
        for key, what in marks:
            put(f"{key:<38}{what}", indent=2)
        scr.addnstr(height - 1, 0, "any key to go back", width - 1, curses.A_DIM)
        scr.refresh()
        scr.timeout(-1)
        scr.getch()

    def run(scr):
        curses.curs_set(0)
        if curses.has_colors():
            curses.use_default_colors()
            for i, fg in enumerate((curses.COLOR_WHITE, curses.COLOR_MAGENTA,
                                    curses.COLOR_YELLOW, curses.COLOR_CYAN,
                                    curses.COLOR_RED), start=1):
                curses.init_pair(i, fg, -1)
        name_w = max([len(r["name"]) for r in rows] + [10]) + 2
        nonlocal message
        while True:
            drain()
            shown = visible()
            state["pos"] = max(0, min(state["pos"], len(shown) - 1))
            scr.erase()
            height, width = scr.getmaxyx()
            body = max(1, height - 4)
            if state["pos"] < state["top"]:
                state["top"] = state["pos"]
            elif state["pos"] >= state["top"] + body:
                state["top"] = state["pos"] - body + 1
            if state["top"] > max(0, len(shown) - body):
                state["top"] = max(0, len(shown) - body)

            text_w = max(1, width - gutter - 1)
            # Everything but BRANCH is a fixed width, so BRANCH gets the rest:
            # these names run past fifty characters and a fixed column turns
            # ...payroll-fix_taxable_ and ...payroll-employer_cos into one row.
            # BRANCH takes whatever the fixed columns leave, since these names
            # run past fifty characters and a fixed width turns
            # ...payroll-fix_taxable_ and ...payroll-employer_cos into one row.
            # Narrow terminals give up REPOS before AGE and shorten the name,
            # rather than letting the right-hand columns fall off the edge.
            def layout(with_repos):
                # gutter, keep mark, two gaps, AGE, and the last column curses
                # will not write into; REPOS costs its width and a gap.
                free = width - (gutter + 1 + 2 + 2 + 6 + 1) - (16 if with_repos else 0)
                name_c = min(name_w, max(14, free - 12))
                return name_c, min(longest_branch, free - name_c)

            name_c, branch_w = layout(True)
            repos_w = 14
            if branch_w < 12:
                name_c, branch_w = layout(False)
                repos_w = 0
            branch_w = max(6, branch_w)
            repos_head = f"{'REPOS':<{repos_w}}  " if repos_w else ""
            scr.addnstr(0, 0, f"{'':<{gutter}} {'WORKTREE':<{name_c}}  "
                              f"{'BRANCH':<{branch_w}}  {repos_head}AGE",
                        width - 1, curses.A_BOLD)
            for row in range(body):
                idx = state["top"] + row
                if idx >= len(shown):
                    break
                r = shown[idx]
                repos_col = (f"{repos_label(r):<{repos_w}.{repos_w}}  "
                             if repos_w else "")
                line = (f"{'*' if r['name'] in kept else ' '}"
                        f"{r['name']:<{name_c}.{name_c}}  "
                        f"{(r['branch'] or '-'):<{branch_w}.{branch_w}}  "
                        f"{repos_col}{age_label(r['age_days']):>6}")
                attr = curses.color_pair(2 if r["base"] else 3 if not r["repos"] else 1)
                mark, mark_color = state_marker(states.get(r["name"]))
                mark_attr = curses.color_pair(mark_color) if mark_color else attr
                if idx == state["pos"]:
                    attr |= curses.A_REVERSE
                    mark_attr |= curses.A_REVERSE
                scr.addnstr(row + 1, 0, f" {mark}".ljust(gutter), gutter, mark_attr)
                scr.addnstr(row + 1, gutter, line.ljust(text_w), text_w, attr)

            if state["typing"]:
                status = f"filter: {state['filter']}_"
            elif message:
                status = message
            elif not rows:
                status = f"nothing in {WORKTREES_DIR} yet - press c to create one"
            elif state["filter"]:
                status = f"filter: {state['filter']}   ({len(shown)} match)"
            else:
                status = f"{len(shown)} worktrees, newest first" \
                    if state["sort"] == "recent" else \
                    f"{len(shown)} worktrees, by {state['sort']}"
            if pending:
                status += f"   checking {len(pending)}"
            scr.addnstr(height - 2, 0, status, width - 1, curses.A_BOLD)
            scr.addnstr(height - 1, 0,
                        "enter open   c new   / filter   , settings   ? keys   q quit",
                        width - 1, curses.A_DIM)
            # Wake up to collect background results, but block once they are all
            # in so an idle manager is not spinning on a timer.
            scr.timeout(120 if pending else -1)
            scr.refresh()

            key = scr.getch()
            if key in (-1, curses.KEY_RESIZE):
                continue
            message = ""
            if state["typing"]:
                if key in (curses.KEY_ENTER, 10, 13):
                    state["typing"] = False
                elif key == 27:  # esc abandons the edit, not the filter you had
                    state["filter"] = state["before"]
                    state["typing"] = False
                elif key == 21:  # ctrl-u
                    state["filter"] = ""
                elif key in (curses.KEY_BACKSPACE, 127, 8):
                    state["filter"] = state["filter"][:-1]
                elif 32 <= key < 127:
                    state["filter"] += chr(key)
                state["pos"] = 0
                continue

            if key == 27 and state["filter"]:
                # One esc drops the filter, the next leaves. q always leaves.
                state["filter"] = ""
                state["pos"] = 0
                continue
            if key in (ord("q"), 27):
                return "quit", None
            if key in (curses.KEY_DOWN, ord("j")):
                state["pos"] += 1
            elif key in (curses.KEY_UP, ord("k")):
                state["pos"] -= 1
            elif key == curses.KEY_NPAGE:
                state["pos"] += body
            elif key == curses.KEY_PPAGE:
                state["pos"] -= body
            elif key == curses.KEY_HOME:
                state["pos"] = 0
            elif key == curses.KEY_END:
                state["pos"] = len(shown) - 1
            elif key == ord("/"):
                # Keeps what is already typed so a filter can be narrowed;
                # ctrl-u clears it, esc puts it back.
                state["typing"] = True
                state["before"] = state["filter"]
            elif key == ord("?"):
                help_screen(scr)
            elif key == ord("s"):
                state["sort"] = SORT_MODES[
                    (SORT_MODES.index(state["sort"]) + 1) % len(SORT_MODES)]
                state["pos"], state["top"] = 0, 0
            # These three act on the whole list, so they still work when a
            # filter has emptied it - which is when `c` is most wanted.
            elif key == ord("c"):
                return "create", {"name": state["filter"]}
            elif key == ord("g"):
                return "prune", None
            elif key == ord(","):
                return "settings", None
            elif shown:
                current = shown[state["pos"]]
                if key in (curses.KEY_ENTER, 10, 13, ord("v")):
                    return "code", current
                if key == ord("t"):
                    return "t3", current
                if key == ord("p"):
                    return "path", current
                if key == ord("d"):
                    return "delete", current
                if key == ord("r"):
                    return "rename", current
                if key == ord("a"):
                    return "add", current
                if key == ord("y"):
                    branch = current["branch"] or current["name"]
                    failed = copy_to_clipboard(branch)
                    message = f"copied {branch}" if not failed else f"copy failed: {failed}"
                if key == ord("w"):
                    if current["name"] in kept:
                        kept.discard(current["name"])
                        message = f"{current['name']} off the keep list"
                    else:
                        kept.add(current["name"])
                        message = f"{current['name']} kept: prune will not tick it"

    try:
        action, row = curses.wrapper(run)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if kept != was_kept:
        # Names for worktrees that are not on this screen stay in the file.
        on_screen = {r["name"] for r in rows}
        failed = save_keep((load_keep() - on_screen) | kept)
        if failed:
            print(f"! could not write {KEEP_FILE}: {failed}", file=sys.stderr)
    return action, row, state["sort"]


def pause(prompt="\n[enter] back to the list "):
    try:
        input(prompt)
    except (EOFError, KeyboardInterrupt):
        print()


def open_in_editor(row):
    editor = config.get("editor")
    cmd = shlex.split(editor) or ["code"]
    if not shutil.which(cmd[0]):
        return f"{cmd[0]} is not on PATH - change the editor in settings (,)"
    try:
        subprocess.Popen([*cmd, row["path"]],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError as exc:
        return str(exc)
    return f"opened {row['name']} in {editor}"


def register_in_t3(path):
    """
    Add the worktree to T3 Code as a project that tracks each of its repos.

    T3 only finds repositories whose `.git` is a directory, and every repo in an
    odev worktree has a `.git` file, so left to itself it registers the project
    with no repos at all. `--track` names them. It only works when the project
    is created: for one that already exists t3 refuses (with exit status 0), and
    the CLI has no way to change its tracked folders, so that case is a no-op.
    Returns (ok, message).
    """
    if not t3_enabled():
        return False, ("T3 Code is turned off in settings" if config.get("t3") == "off"
                       else "t3 is not on PATH")
    repos = discover_repos(Path(path))
    cmd = ["t3", "project", "add", str(path)]
    for repo in repos:
        cmd += ["--track", str(repo)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, f"t3 project add failed: {exc}"
    out = r.stdout + r.stderr
    if "ProjectAlreadyExistsError" in out:
        return True, "already a T3 project"
    added = [line for line in out.splitlines() if line.startswith("Added project")]
    if r.returncode != 0 or not added:
        errors = [line for line in out.splitlines() if "Error" in line]
        return False, (errors or ["t3 project add failed"])[-1].strip()
    return True, f"registered in T3 with {len(repos)} repos"


def unregister_from_t3(path, force=False):
    """
    Remove the worktree's T3 Code project. Without `force` t3 refuses a project
    that still has threads; with it the threads go too. Returns (status,
    message), status one of "removed", "absent", "kept" (has threads, no force)
    or "error". "absent" covers t3 not being installed: nothing to undo then.
    """
    if not t3_enabled():
        return "absent", "t3 is not in use"
    cmd = ["t3", "project", "remove", str(path)]
    if force:
        cmd.insert(3, "--force")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return "error", f"t3 project remove failed: {exc}"
    out = r.stdout + r.stderr
    if any(line.startswith("Removed project") for line in out.splitlines()):
        return "removed", "removed its T3 project" + (" and threads" if force else "")
    if "ProjectNotFoundError" in out:
        return "absent", "no T3 project"
    if not force and "invalid_command" in out:
        return "kept", "its T3 project has threads, so it was kept"
    errors = [line for line in out.splitlines() if "Error" in line]
    return "error", (errors or ["t3 project remove failed"])[-1].strip()


def follow_rename_in_t3(old_path, new_path):
    """
    A T3 project is bound to its folder, and the t3 CLI cannot move one, so a
    renamed worktree gets a new project. The old one goes only if it has no
    threads: a rename is not the end of the work, unlike a removal.
    """
    status, _ = unregister_from_t3(old_path)
    if status == "absent":
        return "not in T3"
    ok, message = register_in_t3(new_path)
    if status == "kept":
        return (f"{message}; the old T3 project has threads and still points at "
                f"{old_path.name} - remove it in T3 when done with them")
    return message


def open_in_t3(row):
    # Registered first, so the project comes with its repos tracked; then
    # `t3 app` opens it, which is safe to press repeatedly. The project root is
    # not a git repo (odoo, enterprise... are below it), so threads run in
    # local mode, and any number of them can share the worktree.
    ok, message = register_in_t3(row["path"])
    if not ok:
        return message
    try:
        r = subprocess.run(["t3", "app", row["path"]], capture_output=True,
                           text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"t3 failed: {exc}"
    if r.returncode != 0:
        return (r.stderr.strip() or r.stdout.strip() or "t3 failed").splitlines()[-1]
    return f"opened {row['name']} in T3 Code"


def manage(pick_out=None):
    """
    Browse the worktrees and act on one at a time. Every command the tool has is
    reachable from here, so this is the only thing that has to be remembered.
    Anything that prints - create, prune, delete - runs on the plain terminal
    after curses has unwound, and the list comes back afterwards.

    With `pick_out` (a file), Enter and p both choose: the path is written there
    and the manager exits. That is what `odoo-wt pick` uses for `cd`.
    """
    global WORKTREES_DIR
    message = ""
    sort_mode = config.get("sort")
    while True:
        rows = quick_scan()
        action, row, sort_mode = manager_screen(rows, message, sort_mode)
        message = ""

        if action == "quit":
            return 0
        if action == "create":
            # Pre-filled from the filter: searching for something that is not
            # there is exactly when you want to make it.
            suggested = (row or {}).get("name", "").strip()
            hint = f" [{suggested}]" if suggested else ""
            try:
                new_name = input(f"\nName for the new worktree{hint}: ").strip()
            except (EOFError, KeyboardInterrupt):
                # An interrupt is a no. Falling back to the suggestion here
                # would build a worktree out of a keystroke meant to escape.
                print()
                new_name = None
            if new_name is None or not (new_name or suggested):
                message = "create cancelled"
                continue
            new_name = new_name or suggested
            if cmd_create(new_name, None) == 0:
                message = f"created {new_name}"
            else:
                message = f"could not create {new_name}"
                pause()  # the reason is in the output about to be wiped
            continue
        if action == "prune":
            cmd_prune(build_parser().parse_args(["prune"]))
            pause()
            continue
        if action == "settings":
            if settings.run_settings(GLYPHS):
                WORKTREES_DIR = worktrees_dir()
                message = "settings saved"
            continue
        if row is None:
            continue
        if action == "path" or (pick_out and action == "code"):
            print(row["path"], file=pick_out or sys.stdout, flush=True)
            return 0
        if action == "code":
            message = open_in_editor(row)
        elif action == "t3":
            message = open_in_t3(row)
        elif action == "delete":
            wt = scan_one(Path(row["path"]))
            notes = risk_notes(wt)
            size = dir_size(row["path"])
            print(f"\n{row['name']}   {human(size)}   {repos_label(row)}")
            for note in notes:
                print(f"  ! {note}")
            if wt["odev_branches"]:
                print(f"  + {len(wt['odev_branches'])} odev placeholder branch"
                      f"{'es' * (len(wt['odev_branches']) != 1)}")
            try:
                with_t3 = ", with its T3 project and threads" if t3_enabled() else ""
                answer = input(f"Remove it{with_t3}? [y/N] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                answer = ""
            if answer in ("y", "yes"):
                ok, errors = remove_worktree(wt)
                message = (f"removed {row['name']}" if ok
                           else "failed: " + "; ".join(errors))
            else:
                message = f"kept {row['name']}"
        elif action == "add":
            candidates = {name: path for name, path in extra_repo_candidates().items()
                          if name not in row["repos"]}
            if not candidates:
                message = f"{row['name']} already has every extra repository"
                continue
            plan = choose_extra_repos(row["name"],
                                      worktree_version(Path(row["path"])) or "master",
                                      candidates)
            if not plan:
                message = "nothing added"
                continue
            results = []
            for repo_name, repo_path, repo_version in plan:
                ok, note = add_repo(Path(row["path"]), repo_name, repo_path, repo_version)
                results.append(note if ok else f"failed: {note}")
            message = "; ".join(results)
        elif action == "rename":
            try:
                new_name = input(f"\nRename {row['name']} to: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                new_name = ""
            if not new_name or new_name == row["name"]:
                message = "rename cancelled"
            else:
                ok, errors = rename_worktree(Path(row["path"]), new_name)
                message = (f"renamed to {new_name}" if ok
                           else "failed: " + "; ".join(errors))
                if ok:
                    message += "; " + follow_rename_in_t3(Path(row["path"]),
                                                          Path(row["path"]).parent / new_name)


# --------------------------------------------------------------------------
# create
# --------------------------------------------------------------------------

def version_key(v):
    if v == "master":
        return (2, 0, 0)
    m = re.match(r"^(saas-)?(\d+)\.(\d+)$", v)
    return (1, int(m.group(2)), int(m.group(3))) if m else (0, 0, 0)


def common_versions():
    """Version branches all three odev repos have, newest first. odev asks per
    repo; one answer only makes sense for a version they all carry."""
    repos = base_repos()
    sets = []
    for name in ODEV_REPOS:
        repo = repos.get(name)
        if not repo:
            continue
        out = git_ok(repo, "for-each-ref", "--format=%(refname:short)",
                     "refs/remotes/origin")
        sets.append({line[len("origin/"):] for line in (out or "").splitlines()
                     if line.startswith("origin/") and TARGET_RE.match(line[len("origin/"):])})
    if not sets:
        return []
    return sorted(set.intersection(*sets), key=version_key, reverse=True)


def select_version(versions, prompt="Version for all repositories", initial=None,
                   labels=None):
    import curses

    start = versions.index(initial) if initial in versions else 0
    state = {"pos": start, "top": 0, "filter": ""}

    def run(scr):
        curses.curs_set(0)
        while True:
            shown = [v for v in versions if state["filter"].lower() in v.lower()]
            state["pos"] = max(0, min(state["pos"], len(shown) - 1))
            scr.erase()
            height, width = scr.getmaxyx()
            body = max(1, height - 3)
            if state["pos"] < state["top"]:
                state["top"] = state["pos"]
            elif state["pos"] >= state["top"] + body:
                state["top"] = state["pos"] - body + 1

            scr.addnstr(0, 0, f"{prompt}: {state['filter']}_", width - 1, curses.A_BOLD)
            for row in range(body):
                idx = state["top"] + row
                if idx >= len(shown):
                    break
                attr = curses.A_REVERSE if idx == state["pos"] else curses.A_NORMAL
                text = (labels or {}).get(shown[idx], shown[idx])
                scr.addnstr(row + 1, 0, ("  " + text).ljust(width - 1),
                            width - 1, attr)
            scr.addnstr(height - 1, 0, "type to filter   enter select   esc cancel",
                        width - 1, curses.A_DIM)
            scr.refresh()

            key = scr.getch()
            if key == 27:
                return None
            if key in (curses.KEY_ENTER, 10, 13):
                return shown[state["pos"]] if shown else None
            if key == curses.KEY_DOWN:
                state["pos"] += 1
            elif key == curses.KEY_UP:
                state["pos"] -= 1
            elif key in (curses.KEY_BACKSPACE, 127, 8):
                state["filter"] = state["filter"][:-1]
                state["pos"] = 0
            elif 32 <= key < 127:
                state["filter"] += chr(key)
                state["pos"] = 0

    return curses.wrapper(run)


def is_git_clone(path: Path):
    """A directory with a .git entry is not necessarily readable: `tutorials`
    has one with no HEAD or refs, and git refuses it."""
    return git_ok(path, "rev-parse", "--git-dir") is not None


def extra_repo_candidates():
    """Repos alongside the three odev manages, that odev will never offer."""
    return {name: path for name, path in base_repos().items()
            if name not in ODEV_REPOS and is_git_clone(path)}


def repo_versions(repo: Path):
    """Version branches this repo actually has, newest first. They do not follow
    Odoo's scheme: odoofin has no saas-*, iap-apps has no master."""
    out = git_ok(repo, "for-each-ref", "--format=%(refname:short)", "refs/remotes/origin")
    found = {line[len("origin/"):] for line in (out or "").splitlines()
             if line.startswith("origin/") and TARGET_RE.match(line[len("origin/"):])}
    return sorted(found, key=version_key, reverse=True)


def branch_dates(repo: Path, versions):
    """Last commit date per branch, as (epoch, YYYY-MM-DD)."""
    dates = {}
    for v in versions:
        out = git_ok(repo, "log", "-1", "--format=%ct %cs", f"origin/{v}")
        if out:
            epoch, _, day = out.partition(" ")
            try:
                dates[v] = (int(epoch), day)
            except ValueError:
                pass
    return dates


def best_version(chosen, available, dates=None):
    """
    What to suggest for a repo that may not carry `chosen`. Falling back by
    version number does not work here: upgrade keeps everything on master and
    its version branches died in 2023, while odoofin's master died in 2023 and
    the work is on 19.0. The maintained branch is the one committed to most
    recently, so that is the one offered.
    """
    if not available:
        return None
    if chosen in available:
        return chosen
    if dates:
        live = max(available, key=lambda v: dates.get(v, (0, ""))[0])
        if dates.get(live, (0, ""))[0]:
            return live
    key = version_key(chosen)
    below = [v for v in available if version_key(v) <= key]
    return (below or available)[0]


def pick_repos(candidates, chosen_version):
    """Multi-select over the extra repos. Returns a list of names, or None if
    cancelled."""
    import curses

    names = sorted(candidates)
    rows = []
    for name in names:
        available = repo_versions(candidates[name])
        dates = branch_dates(candidates[name], available)
        suggestion = best_version(chosen_version, available, dates)
        day = dates.get(suggestion, (0, "?"))[1] if suggestion else "?"
        if not available:
            hint = "no version branches"
        elif suggestion == chosen_version:
            hint = f"{suggestion}   (last commit {day})"
        else:
            hint = f"{suggestion}   (no {chosen_version} here, last commit {day})"
        rows.append((name, hint, bool(available)))

    state = {"pos": 0, "selected": set()}

    def run(scr):
        curses.curs_set(0)
        if curses.has_colors():
            curses.use_default_colors()
            curses.init_pair(1, curses.COLOR_YELLOW, -1)
        width_name = max([len(n) for n in names] + [8]) + 2
        while True:
            scr.erase()
            height, width = scr.getmaxyx()
            scr.addnstr(0, 0, f"Extra repositories for this worktree "
                              f"(odoo, enterprise, design-themes on {chosen_version}):",
                        width - 1, curses.A_BOLD)
            for i, (name, hint, usable) in enumerate(rows):
                mark = "[x] " if i in state["selected"] else "[ ] "
                line = f"  {mark}{name:<{width_name}}{hint}"
                attr = curses.color_pair(1) if not usable else curses.A_NORMAL
                if i == state["pos"]:
                    attr |= curses.A_REVERSE
                scr.addnstr(i + 2, 0, line.ljust(width - 1), width - 1, attr)
            scr.addnstr(height - 2, 0,
                        f"{len(state['selected'])} selected", width - 1, curses.A_BOLD)
            scr.addnstr(height - 1, 0,
                        "space toggle   enter confirm   n none   esc skip",
                        width - 1, curses.A_DIM)
            scr.refresh()

            key = scr.getch()
            if key == 27:
                return None
            if key in (curses.KEY_ENTER, 10, 13):
                return [rows[i][0] for i in sorted(state["selected"])]
            if key in (curses.KEY_DOWN, ord("j")):
                state["pos"] = min(state["pos"] + 1, len(rows) - 1)
            elif key in (curses.KEY_UP, ord("k")):
                state["pos"] = max(state["pos"] - 1, 0)
            elif key == ord("n"):
                state["selected"].clear()
            elif key == ord(" ") and rows[state["pos"]][2]:
                state["selected"].symmetric_difference_update({state["pos"]})

    return curses.wrapper(run)


def add_repo(worktree: Path, repo_name: str, repo_path: Path, version: str):
    """
    Give a worktree a repo odev does not manage. The branch follows odev's own
    naming so the rest of this tool treats it as the placeholder it is.
    """
    target = worktree / repo_name
    if target.exists():
        return False, f"{repo_name} is already in {worktree.name}"

    branch = f"{version}-odev-{worktree.name}"
    git(repo_path, "fetch", "origin", version, timeout=600)  # best effort

    exists = git_ok(repo_path, "rev-parse", "--verify", "-q", f"refs/heads/{branch}")
    if exists:
        args = ["worktree", "add", str(target), branch]
    else:
        args = ["worktree", "add", str(target), "-b", branch, f"origin/{version}"]
    print(f"  $ git -C {repo_name} {' '.join(args)}")
    code, _, err = git(repo_path, *args, timeout=900)
    if code != 0:
        return False, f"{repo_name}: {err or 'worktree add failed'}"
    return True, f"{repo_name} on {branch}"


def choose_extra_repos(name, version, candidates=None):
    """
    Pick extra repos, then a version for each. The version picker opens on the
    sensible default, so agreeing with it costs one Enter.
    """
    candidates = extra_repo_candidates() if candidates is None else candidates
    if not candidates:
        return []
    picked = pick_repos(candidates, version)
    if not picked:
        return []

    plan = []
    for repo_name in picked:
        available = repo_versions(candidates[repo_name])
        dates = branch_dates(candidates[repo_name], available)
        suggestion = best_version(version, available, dates)
        labels = {v: f"{v:<12} last commit {dates.get(v, (0, '?'))[1]}"
                  for v in available}
        chosen = select_version(available, f"Version for {repo_name!r}",
                                initial=suggestion, labels=labels)
        if chosen:
            plan.append((repo_name, candidates[repo_name], chosen))
    return plan


def cmd_create(name, version, open_editor=None, repos=None, no_extras=False):
    if not valid_worktree_name(name):
        print(f"{name!r} is not a usable worktree name; letters, digits, dot, "
              "dash and underscore only.", file=sys.stderr)
        return 1
    target = WORKTREES_DIR / name
    if target.exists():
        print(f"{name} already exists at {target}", file=sys.stderr)
        return 1
    if open_editor is None:
        open_editor = config.get("open_after_create")

    versions = common_versions()
    if not versions:
        print("Could not read version branches from the base clones; "
              "is odev's repositories path correct?", file=sys.stderr)
        return 1

    if version:
        if version not in versions:
            near = [v for v in versions if v.startswith(version[:6])][:5]
            print(f"No branch {version!r} in all of {', '.join(ODEV_REPOS)}.",
                  file=sys.stderr)
            if near:
                print("Did you mean: " + ", ".join(near), file=sys.stderr)
            return 1
    else:
        if not sys.stdout.isatty():
            print("No version given and no terminal to ask on.", file=sys.stderr)
            return 1
        version = select_version(versions)
        if not version:
            print("Cancelled.")
            return 0

    # Everything is asked before the slow part, so the build runs uninterrupted.
    candidates = extra_repo_candidates()
    plan = []
    if repos:
        for repo_name in repos:
            if repo_name not in candidates:
                print(f"No repository {repo_name!r} in {odev_repositories_dir()}. "
                      f"Available: {', '.join(sorted(candidates))}", file=sys.stderr)
                return 1
            available = repo_versions(candidates[repo_name])
            pick = best_version(version, available,
                                branch_dates(candidates[repo_name], available))
            if not pick:
                print(f"{repo_name} has no version branches", file=sys.stderr)
                return 1
            plan.append((repo_name, candidates[repo_name], pick))
    elif not no_extras and sys.stdout.isatty():
        plan = choose_extra_repos(name, version, candidates)

    # -V answers odev's per-repo prompt once, for every repo.
    cmd = ["odev", "worktree", "-C", name, "-V", version]
    print(f"$ {' '.join(cmd)}")
    try:
        # Run from home: a shell whose directory was deleted would otherwise pass
        # a broken cwd down and odev would report getcwd() failures.
        rc = subprocess.run(cmd, timeout=1800, cwd=str(Path.home())).returncode
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(f"! {exc}", file=sys.stderr)
        return 1
    if rc != 0:
        return rc

    failed = []
    for repo_name, repo_path, repo_version in plan:
        ok, message = add_repo(target, repo_name, repo_path, repo_version)
        print(f"  {'-' if ok else '!'} {message}")
        if not ok:
            failed.append(repo_name)

    # Registered now, while its repos are known, so the project T3 gets is not
    # an empty one; `--track` cannot be added to a project after the fact.
    if t3_enabled():
        ok, message = register_in_t3(target)
        print(f"  {'-' if ok else '!'} {message}")

    print(f"\n{target}")
    # Opening it is the point of making one. A scripted run has no editor to
    # open into and wants the path that was just printed instead.
    if open_editor and sys.stdout.isatty():
        print(open_in_editor({"name": name, "path": str(target)}))
    return 1 if failed else 0


def cmd_add(worktree_name, repo_name, version=None):
    worktree = WORKTREES_DIR / worktree_name
    if not worktree.is_dir():
        print(f"no worktree named {worktree_name!r}", file=sys.stderr)
        return 1

    candidates = extra_repo_candidates()
    if repo_name not in candidates:
        print(f"No repository {repo_name!r} in {odev_repositories_dir()}. "
              f"Available: {', '.join(sorted(candidates))}", file=sys.stderr)
        return 1

    available = repo_versions(candidates[repo_name])
    if not available:
        print(f"{repo_name} has no version branches", file=sys.stderr)
        return 1

    if version and version not in available:
        print(f"{repo_name} has no {version!r}. It has: {', '.join(available)}",
              file=sys.stderr)
        return 1
    if not version:
        # Match whatever the worktree's other repos are already on. Their
        # version is the leading token of the branch name, "19.0-odev-<name>".
        current = None
        for repo in discover_repos(worktree):
            m = VERSION_PREFIX_RE.match(head_branch(repo) or "")
            if m:
                current = m.group(1)
                break
        version = best_version(current or "master", available,
                               branch_dates(candidates[repo_name], available))
        if current and version != current:
            print(f"  {repo_name} has no {current}, using {version}")

    ok, message = add_repo(worktree, repo_name, candidates[repo_name], version)
    print(f"  {'-' if ok else '!'} {message}")
    return 0 if ok else 1


# --------------------------------------------------------------------------

PRUNE_FLAGS = {"-l", "--list", "-n", "--dry-run", "--no-fetch", "--fetch", "--no-cache",
               "--stale-days", "--force"}
SUBCOMMANDS = {"list", "ls", "create", "new", "prune", "gc", "add",
               "doctor", "setup", "settings", "pick"}


def build_parser():
    ap = argparse.ArgumentParser(
        prog="odoo-wt",
        description="Create, browse and clean up odev worktrees. Linux only.",
        epilog=f"Worktrees are read from {WORKTREES_DIR}, where odev keeps them. "
               "Run `odoo-wt doctor` to check your setup.",
    )
    ap.add_argument("-V", "--version", action="version",
                    version=f"%(prog)s {__version__}")
    subs = ap.add_subparsers(dest="command")

    listing = subs.add_parser("list", aliases=["ls"],
                              help="browse the worktrees and act on one (default)")
    listing.add_argument("--json", action="store_true", help="machine-readable output")
    listing.add_argument("-p", "--path", metavar="NAME",
                         help="print one worktree's path and exit")

    create = subs.add_parser("create", aliases=["new"], help="create a worktree")
    create.add_argument("name", help="name for the new worktree")
    create.add_argument("version", nargs="?",
                        help="branch for every repository; asked for if omitted")
    # Kept so the old spelling still works; opening is the default now.
    create.add_argument("-v", "--code", dest="code", action="store_true",
                        help="open it in the editor once created (the default, "
                             "unless turned off in settings)")
    create.add_argument("--no-code", dest="code", action="store_false",
                        help="do not open it in the editor once created")
    create.set_defaults(code=None)
    create.add_argument("-r", "--repo", action="append", metavar="NAME",
                        help="also add this repository; repeatable, skips the picker")
    create.add_argument("--no-extras", action="store_true",
                        help="do not offer the extra repositories")

    add = subs.add_parser("add", help="add a repository to an existing worktree")
    add.add_argument("worktree", help="worktree to add it to")
    add.add_argument("repo", help="repository under odev's repositories path")
    add.add_argument("version", nargs="?",
                     help="branch to track; matched to the worktree if omitted")

    prune = subs.add_parser("prune", aliases=["gc"],
                            help="find finished worktrees and remove them",
                            epilog="Merge detection matches commit subjects against "
                                   "the target branch, because Odoo's mergebot "
                                   "rebases and GitHub then reports the PR as closed.")
    prune.add_argument("-l", "--list", action="store_true",
                       help="print the report and exit, no picker")
    prune.add_argument("--json", action="store_true", help="machine-readable output")
    prune.add_argument("-n", "--dry-run", action="store_true",
                       help="run the picker but never remove anything")
    prune.add_argument("--no-fetch", action="store_true",
                       help="skip git fetch (faster, may report stale results)")
    prune.add_argument("--fetch", action="store_true",
                       help="git fetch even when turned off in settings")
    prune.add_argument("--no-cache", action="store_true",
                       help="ignore the cached pull-request lookups")
    prune.add_argument("--force", action="store_true",
                       help="do not stop to confirm worktrees holding unpushed work")
    prune.add_argument("--stale-days", type=int, default=config.get("stale_days"),
                       metavar="N",
                       help="days without an upstream landing before STALE "
                            f"(default: {config.get('stale_days')})")

    subs.add_parser("pick", help="choose a worktree and print its path, for a cd "
                                 "shell function (see the README)")
    subs.add_parser("doctor", help="check what odoo-wt needs and how to fix what is missing")
    subs.add_parser("setup", help="first-run setup: check the machine, choose the settings")
    subs.add_parser("settings", help="change the settings (also , in the manager)")
    return ap


def normalise(argv):
    """Bare `odoo-wt` opens the manager, and the flags that used to mean prune
    still do."""
    if not argv:
        return ["list"]
    if argv[0] in SUBCOMMANDS or argv[0] in ("-h", "--help", "-V", "--version"):
        return argv
    if argv[0].startswith("-"):
        return ["prune", *argv] if PRUNE_FLAGS.intersection(argv) else ["list", *argv]
    return argv


def first_run():
    """Offer the setup once. Saying no still writes the defaults, so the
    question is not asked on every launch."""
    try:
        answer = input("odoo-wt is not set up yet. Run the setup now? [Y/n] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        answer = "n"
    if answer in ("", "y", "yes"):
        settings.run_setup(GLYPHS)
        pause("\n[enter] open the manager ")
    else:
        config.save({}, mark_only=True)
        print(f"Defaults written to {config.CONFIG_FILE}; `odoo-wt setup` any time.")


def cmd_list(args):
    if args.path:
        target = WORKTREES_DIR / args.path
        if not target.is_dir():
            print(f"no worktree named {args.path!r}", file=sys.stderr)
            return 1
        print(target)
        return 0
    if not config.exists() and sys.stdin.isatty() and sys.stdout.isatty():
        first_run()
    rows = quick_scan()
    if args.json:
        json.dump(rows, sys.stdout, indent=2, default=str)
        print()
        return 0
    if not sys.stdout.isatty():
        name_w = max([len(r["name"]) for r in rows] + [10]) + 2
        for r in sorted(rows, key=lambda r: r["name"]):
            print(f"{r['name']:<{name_w}}  {(r['branch'] or '-'):<38.38}  "
                  f"{repos_label(r):<14}  {age_label(r['age_days']):>6}")
        return 0
    return manage()


def cmd_pick():
    """
    Open the manager and print the path of the worktree picked with Enter or p,
    for a shell function to `cd` into. Inside `$(...)` stdout is a pipe, so the
    screen is drawn on the terminal itself and only the path reaches the pipe.
    """
    try:
        tty = os.open("/dev/tty", os.O_RDWR)
    except OSError:
        print("odoo-wt pick needs a terminal", file=sys.stderr)
        return 1
    sys.stdout.flush()
    pick_out = os.fdopen(os.dup(1), "w")
    os.dup2(tty, 1)
    if not sys.stdin.isatty():
        os.dup2(tty, 0)
    os.close(tty)
    try:
        return manage(pick_out=pick_out)
    finally:
        sys.stdout.flush()
        pick_out.close()


def cmd_prune(args):
    worktrees = scan_all(
        stale_days=args.stale_days,
        do_fetch=(args.fetch or config.get("fetch")) and not args.no_fetch,
        use_cache=not args.no_cache,
        quiet=args.json,
    )

    if args.json:
        json.dump(sorted(worktrees, key=sort_key), sys.stdout, indent=2, default=str)
        print()
        return 0

    if args.list or not sys.stdout.isatty():
        print_report(worktrees)
        return 0

    chosen = pick(worktrees)
    if not chosen:
        print("Nothing selected.")
        return 0
    return remove(chosen, dry_run=args.dry_run, force=args.force)


def run():
    # ncurses will not render anything outside ASCII until the locale is set.
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    parser = build_parser()
    args = parser.parse_args(normalise(sys.argv[1:]))
    command = args.command or "list"
    if command in ("list", "ls"):
        return cmd_list(args)
    if command in ("create", "new"):
        return cmd_create(args.name, args.version, open_editor=args.code,
                          repos=args.repo, no_extras=args.no_extras)
    if command == "add":
        return cmd_add(args.worktree, args.repo, args.version)
    if command in ("prune", "gc"):
        return cmd_prune(args)
    if command == "pick":
        return cmd_pick()
    if command == "doctor":
        checks = doctor.run_checks()
        doctor.report(checks, GLYPHS)
        return 1 if doctor.failed(checks) else 0
    if command == "setup":
        return settings.run_setup(GLYPHS)
    if command == "settings":
        settings.run_settings(GLYPHS)
        return 0
    parser.print_help()
    return 1


def main():
    """Console entry point: `odoo-wt` and `odoo-worktree` both land here."""
    try:
        sys.exit(run())
    except KeyboardInterrupt:
        sys.exit(130)
