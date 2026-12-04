"""Point HOME at an empty folder before the package is imported, so tests
never read or write the real ~/.config/odoo-worktree or see real worktrees."""

import os
import tempfile

_HOME = tempfile.mkdtemp(prefix="odoo-wt-home-")
os.environ["HOME"] = _HOME
for var in ("ODOO_WT_EDITOR", "ODOO_WT_WORKTREES"):
    os.environ.pop(var, None)
os.environ.update({
    "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
})
