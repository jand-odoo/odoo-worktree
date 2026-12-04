# odoo-worktree

Create, browse and clean up [odev](https://github.com/odoo-odev/odev) worktrees.

> **Linux only.** It uses `curses` for the screens and the Linux clipboard
> tools (`wl-copy`, `xclip` or `xsel`). macOS and Windows are not supported.

Worktrees are read from odev's own folder: `~/odev/worktrees` on installs that
still have `~/odev`, `~/odoo/worktrees` otherwise, the same rule odev uses. Set
`ODOO_WT_WORKTREES` to point somewhere else.

```
odoo-wt                  the manager: everything below is a key in it
odoo-wt create <name>    make one, asking for the version once
odoo-wt add <wt> <repo>  give an existing worktree another repository
odoo-wt prune            find the finished ones and remove them
```

Every command is reachable from the manager, so `odoo-wt` on its own is the
only thing worth remembering. The subcommands are there for scripts and for
when you already know the name.

Aliased as `odoo-worktree` and `odoo-wt` in `~/.zshrc`. Python 3 standard
library only; `gh` is used for pull-request context when it is on PATH.

## odoo-wt — the manager

The default, and the home page. Opens in well under a second because it reads
branch names from the ref files rather than shelling out to git per repo.
Newest first, so what you touched today is at the top.

| Column | Meaning |
|---|---|
| | the marker — see below |
| `*` | on the keep list |
| `WORKTREE` | directory name under `~/odev/worktrees` |
| `BRANCH` | the branch you made, preferred over an odev placeholder |
| `REPOS` | how many, and which extras — `4 +odoofin`, `leftover` for none |
| `AGE` | since any of its repos last saw a git operation |

| Key | Does |
|---|---|
| `↑` `↓` `j` `k` | move |
| `PgUp` `PgDn` `Home` `End` | move faster |
| `/` | filter by name or branch; it keeps what is already typed, so a filter can be narrowed. `Enter` accepts, `Ctrl-U` clears it, `Esc` puts back what it was |
| `Enter` `v` | open in VS Code (`$ODOO_WT_EDITOR` to change the editor) |
| `t` | open in T3 Code; the first time registers it as a project, with its repos tracked (see [T3 Code](#t3-code)) |
| `c` | create a worktree, and open it |
| `g` | prune |
| `s` | cycle the sort — recent, name, oldest |
| `p` | print the path and exit |
| `a` | add a repository to it |
| `d` | delete it, after showing what would be lost |
| `r` | rename it |
| `y` | copy its branch name to the clipboard |
| `w` | keep it — prune will never tick it for you |
| `?` | the full key list and the marker legend |
| `q` `Esc` | quit — with a filter up, `Esc` drops the filter first |

`c`, `g`, `s` and `?` act on the whole list, so they still work when a filter
has emptied it — which is when `c` is most wanted. It takes the filter text as
the name it offers, so searching for something that is not there and pressing
`c` `Enter` builds it.

Anything that prints — create, prune, delete, rename — drops out of the screen,
runs on the plain terminal, and comes back to the list afterwards.

### The marker

| Mark | Means |
|---|---|
| `●` | uncommitted changes in one of its repos, untracked files included — a new module or migration directory is entirely untracked and is the work |
| `↑3` | 3 commits of its own, on top of the version branch it was cut from |
| `·` | still being checked |
| | clean, and nothing of its own |

Counting against the **version branch** rather than against where the branch was
pushed is the whole trick. A rebased branch sits thousands of commits ahead of
its stale pushed copy — `↑933` for one real commit — so ahead-of-remote would
put a wrong number on most rows.

This costs a `git status` and a `rev-list` per repo, far too slow for the first
frame, so it is filled in behind the screen: the list draws immediately with
`·` everywhere and the rows update as the answers land.

```
quick_scan (first frame)  0.037s
the sweep behind it       1.496s
```

The answers are held for a minute and reused, so coming back from the editor or
a rename repaints at once rather than paying for the sweep again. A worktree is
re-checked early if its repos or their `.git/index` change; the minute is there
because editing a file in the editor dirties a repo without touching its index.

### Widths

Everything but `BRANCH` is a fixed width and `BRANCH` takes the rest, because
these names run past fifty characters. A narrow terminal gives up `REPOS`
before `AGE`, and shortens the name column, rather than letting the right-hand
columns fall off the edge.

### AGE

The directory's own mtime is no use for this. It only moves when an entry is
added or removed at that level, so editing a file deep inside never touches it
and a worktree you worked on yesterday reads as forty days old:

```
18.0                 directory says 40d   git index says 17d
19.0                 directory says 33d   git index says  3d
```

Every git operation rewrites `.git/index`, which makes its mtime the honest
signal, and it costs one `stat` per repo — so it stays on the fast path and the
`recent` sort means something.

`p` prints a path rather than changing directory, because a child process
cannot move your shell. To make it move, add a function to `~/.zshrc` and press
`p` on the worktree you want:

```zsh
wt() { local p; p=$(odoo-wt) && [ -d "$p" ] && cd "$p"; }
```

### Rename

`git worktree move` for every repo, so the registration follows rather than
being left pointing at a directory that no longer exists. Loose files come
across too, and odev's placeholder branches are renamed to match
(`18.0-odev-old` → `18.0-odev-new`). Your own feature branches are left alone.

## odoo-wt create

```
odoo-wt create l10n_id_fix                    # asks for the version once
odoo-wt create l10n_id_fix saas-19.3          # or takes it as an argument
odoo-wt create l10n_id_fix 18.0 -r iap-apps   # no pickers at all
odoo-wt create l10n_id_fix 18.0 --no-code     # and do not open the editor
```

It opens the new worktree in the editor when it is done, which is the point of
making one. `--no-code` stops that, and a run whose output is not a terminal
never opens anything — it prints the path instead, so scripts still work.

odev asks for a branch once per repository, three times for the same answer.
`odev worktree -C <name> -V <version>` skips all three, so this is a picker over
the versions **all three repos have**, and a check that the version exists
before odev starts rather than after two repos are already made.

### Extra repositories

odev only ever makes odoo, enterprise and design-themes. After the version, you
are offered everything else under its repositories path — `iap-apps`, `odoofin`,
`upgrade`, `upgrade-util` — and each one you tick gets its own version picker,
opened on a sensible default so agreeing costs one `Enter`.

They need their own picker because **they do not follow Odoo's version scheme**:

| Repo | Has | Missing |
|---|---|---|
| `odoofin` | 16.0 … 19.0, master | every `saas-*` |
| `iap-apps` | 15.0 … 18.0, saas-19.4 | master, 19.0 |
| `upgrade-util` | master | everything else |

Nor can the gap be filled by falling back to the nearest lower version. In
`upgrade` the version branches died in 2023 and all the work is on master; in
`odoofin` **master** died in 2023 and the work is on 19.0. So the default is the
branch that was **committed to most recently**, and every branch is listed with
its last commit date so a dead one is obvious before you pick it.

A repo whose `.git` cannot be read (`tutorials`) or which is not a repo at all
(`odoofin_cert`) is left out of the list.

Each added repo gets a branch named the way odev names its own,
`<version>-odev-<worktree>`, so rename and removal treat it correctly. Its
version prefix is its own: a 19.0 worktree with iap-apps gets
`18.0-odev-<worktree>` there.

### T3 Code

One worktree is one T3 project, and every thread in it works in the same
folder, so a task can have as many threads as it needs. T3 never creates or
removes these worktrees; odoo-wt does, and the project follows the worktree:

| odoo-wt | T3 project |
|---|---|
| create, `t` | registered, with its repos tracked |
| prune, `d` | removed **with its threads**, once the directory is gone; both confirmations say so |
| `r` rename | a new project for the new folder; the old one is removed if it has no threads, kept (and named in the message) if it has |

A T3 project is bound to its folder and the CLI cannot move one, hence the new
project on rename. A failure on the T3 side never fails the git side.

T3 finds the repositories inside a project only when their `.git` is a
directory. In an odev worktree each one is a `.git` file pointing back at the
base clone, so a plain `t3 app` would register a project with no repos. Create
and `t` therefore register it with `t3 project add <worktree> --track <repo>
...` first, which needs t3 0.1.13 or newer.

`--track` only works when the project is made. For a project that already
exists `t3` refuses, and it has no command for changing tracked folders, so a
repo added later with `odoo-wt add` has to be added in the project's settings
in T3.

## odoo-wt add

The same thing for a worktree that already exists.

```
odoo-wt add peppol_sg_c5 iap-apps         # matches the worktree's version
odoo-wt add peppol_sg_c5 iap-apps 17.0    # or takes one
```

With no version it reads what the worktree's other repos are on and maps it
across, saying so when they differ:

```
  iap-apps has no 19.0, using 18.0
```

Or press `a` on any row in the manager.

## odoo-wt prune

Scans every worktree, works out whether its commits have landed upstream, and
opens a picker. `MERGED` and `LEFTOVER` are ticked when it opens.

| Status | Meaning | Ticked by default |
|---|---|---|
| `MERGED` | every commit is upstream | yes |
| `PARTIAL` | landed in some repos, not others | no |
| `STALE` | own commits, nothing upstream, older than `--stale-days` | no |
| `ACTIVE` | own commits, nothing upstream, recent | no |
| `DIRTY` | uncommitted files, or commits pushed nowhere | no |
| `LEFTOVER` | a directory a previous removal could not finish clearing | yes |
| `BASE` | named after a version (`18.0`, `saas-19.3`) — long-lived | no |

Every status can be toggled; the two ticks are only a starting point. A row
on the keep list is marked `*` and is never ticked for you.

| Key | Does |
|---|---|
| `↑` `↓` `j` `k` | move |
| `PgUp` `PgDn` `Home` `End` | move faster |
| `space` | tick or untick the current row |
| `a` | tick every `MERGED` and `LEFTOVER` row that is not on the keep list, or untick them all if they are already ticked |
| `w` | put the current row on the keep list, or take it off |
| `n` | untick everything |
| `Enter` | confirm the selection |
| `q` `Esc` | quit without removing anything |

| Flag | Does |
|---|---|
| `-l`, `--list` | print the report and exit, no picker |
| `--json` | machine-readable output |
| `-n`, `--dry-run` | run the picker but never remove anything |
| `--force` | do not stop to confirm worktrees holding unpushed work |
| `--no-fetch` | skip `git fetch` — much faster, possibly stale |
| `--no-cache` | ignore the cached pull-request lookups |
| `--stale-days N` | days before `STALE` (default 30) |

The old flag spellings still work without the subcommand: `odoo-wt --list`,
`odoo-wt -n`, `odoo-wt --no-fetch` all reach `prune`.

### The keep list

Worktrees you want to hang on to regardless of what prune makes of them — a
branch you keep returning to, a `MERGED` one whose build you are not finished
with. Press `w` on a row to add it, `w` again to take it off; the change is
written when you leave the picker, whether you confirm or quit.

```
     STATUS    WORKTREE         AGE  PR                  NOTE
 [x] MERGED    l10n_xx_fix       12d  #123456 closed      3 commits landed
 [ ] MERGED   *l10n_yy_feature   40d  #234567 closed      2 commits landed
```

The list lives in `~/.config/odoo-worktree/keep`, one exact worktree name per
line — no globs — and anything after a `#` is a comment, so it is fine to edit
by hand. Names for worktrees that no longer exist are left alone when the
picker writes the file, and a worktree drops off the list once it is actually
removed.

Keeping is a guard, not a lock: tick a kept row yourself and it is still
removable, but it is treated as risky, so prune stops to ask first — `--force`
skips that prompt like any other.

### How merge detection works

Odoo's mergebot **rebases** PR commits onto the target branch. The merged commit
gets a new SHA and GitHub reports the PR as `CLOSED`, never `MERGED` — so PR
state alone would find nothing. A commit counts as landed when its **subject and
author instant** both appear in the target branch; a rebase preserves both, and
requiring the instant as well as the subject stops two unrelated commits that
share a subject from matching. The instants are compared as epoch seconds, since
git renders the same moment with different offsets in different repos.

Where a repo does merge normally and GitHub sets `mergedAt` — `odoo/iap-apps`,
`odoo/odoofin` — that is accepted as well, but only for commits written before
the merge, so reusing a branch afterwards is not mistaken for more landed work.

Only `master`, `N.N` and `saas-N.N` count as merge targets. The smaller repos
take feature branches on `origin` itself rather than through a `dev` fork, so an
unrestricted search would match a branch against its own upstream copy and
conclude the worktree had no work of its own.

### Removal

odev only removes odoo, enterprise and design-themes, which leaves three kinds
of debris. Prune finishes the job:

1. **Extra repos** — cloned in yourself or added by `odoo-wt add` — get
   `git worktree remove`, so git is not left with an entry pointing at a
   deleted directory.
2. **odev placeholder branches** (`18.0-odev-<name>`) are deleted. They track a
   version branch and hold nothing of their own; odev deletes only some of them.
3. **The directory** goes, with whatever else was in it.

Before anything is removed you get one confirmation for the batch. Then, for any
worktree holding work that exists nowhere else — uncommitted files, commits on
no remote, or a `LEFTOVER` directory still holding real files — or any worktree
on the keep list, prune stops and shows you what is at risk, one worktree at a
time:

```
  odoofin has work that is not upstream:
      odoofin: 1a2b3c4 [ADD] my_module: add new feature
      odoofin: on no remote
  Remove it anyway? [y]es / [N]o / [a]ll / [q]uit:
```

`--force` skips those prompts.

If any repo fails to come out — odev errors, or a worktree is still checked out
— removal stops there and leaves the branches and the directory alone. Deleting
the directory over a live registration is what produces a dangling `prunable`
entry, which is the mess this command exists to clear up.

## Notes

- `BASE` worktrees are never ticked for you, but can be selected like anything
  else.
- Pull-request lookups are cached for 7 days in `~/.cache/odoo-worktree`.
- One `git fetch` per shared object store, not one per worktree — worktrees of
  the same repo share one, so 70 worktrees cost a handful of fetches.
