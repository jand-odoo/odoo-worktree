"""
The settings page (`,` in the manager, or `odoo-wt settings`) and the first-run
wizard (`odoo-wt setup`). Both write ~/.config/odoo-worktree/config.ini and
both show the doctor's checks, so a missing tool is visible where it is fixed.
"""

from __future__ import annotations

import concurrent.futures as futures
import sys

from . import config, doctor


# --------------------------------------------------------------------------
# settings page
# --------------------------------------------------------------------------

def _display(setting):
    value = config.raw(setting.key)
    if config.source(setting.key) == "default":
        value += "   (default)"
    if config.source(setting.key) == "env":
        value += f"   (from ${setting.env})"
    return value


def settings_screen(scr, glyphs=True):
    """Draw the settings page on an existing curses screen. Every change is
    written at once. Returns True when anything changed."""
    import curses

    pool = futures.ThreadPoolExecutor(max_workers=1)
    checks = {"future": pool.submit(doctor.run_checks), "result": None}
    state = {"pos": 0, "message": "", "changed": False}
    label_w = max(len(s.label) for s in config.SETTINGS) + 3

    def recheck():
        checks["future"] = pool.submit(doctor.run_checks)

    def store(setting, value, reset=False):
        error = None if reset else config.validate(setting.key, value)
        if error:
            state["message"] = f"{setting.label}: {error}"
            return
        failed = (config.save({}, remove=[setting.key]) if reset
                  else config.save({setting.key: value}))
        if failed:
            state["message"] = f"could not save: {failed}"
            return
        state["changed"] = True
        state["message"] = f"{setting.label}: {value}  saved"
        recheck()

    def edit_text(setting, height, width):
        """A one-line editor on the bottom row, pre-filled with the value."""
        text = config.raw(setting.key)
        curses.curs_set(1)
        scr.timeout(-1)
        try:
            while True:
                prompt = f"{setting.label}: "
                scr.move(height - 1, 0)
                scr.clrtoeol()
                scr.addnstr(height - 1, 0, prompt + text, width - 1, curses.A_BOLD)
                scr.move(height - 1, min(width - 1, len(prompt) + len(text)))
                scr.refresh()
                key = scr.getch()
                if key in (curses.KEY_ENTER, 10, 13):
                    return text.strip()
                if key == 27:
                    return None
                if key == 21:  # ctrl-u
                    text = ""
                elif key in (curses.KEY_BACKSPACE, 127, 8):
                    text = text[:-1]
                elif 32 <= key < 127:
                    text += chr(key)
        finally:
            curses.curs_set(0)

    def change(setting, height, width):
        if config.source(setting.key) == "env":
            state["message"] = f"set by ${setting.env}; unset it to change it here"
            return
        if setting.kind == "bool":
            store(setting, "no" if config.get(setting.key) else "yes")
        elif setting.kind == "choice":
            current = config.raw(setting.key)
            nxt = setting.choices[(setting.choices.index(current) + 1) % len(setting.choices)]
            store(setting, nxt)
        else:
            value = edit_text(setting, height, width)
            if value is not None:
                store(setting, value)

    def draw():
        scr.erase()
        height, width = scr.getmaxyx()
        scr.addnstr(0, 0, f"SETTINGS   {doctor.tilde(config.CONFIG_FILE)}", width - 1, curses.A_BOLD)
        line = 2
        for idx, setting in enumerate(config.SETTINGS):
            if line >= height - 2:
                break
            attr = curses.A_REVERSE if idx == state["pos"] else curses.A_NORMAL
            text = f"  {setting.label:<{label_w}}{_display(setting)}"
            scr.addnstr(line, 0, text.ljust(width - 1), width - 1, attr)
            line += 1
        current = config.SETTINGS[state["pos"]]
        line += 1
        if line < height - 2:
            scr.addnstr(line, 2, current.help, width - 3, curses.A_DIM)
        line += 2

        future = checks["future"]
        if future.done():
            try:
                checks["result"] = future.result()
            except Exception as exc:  # a broken check must not take the page down
                checks["result"] = [doctor.Check("required", "doctor", "fail", str(exc))]
        result = checks["result"]
        if line < height - 2:
            scr.addnstr(line, 0, "CHECKS" + ("" if future.done() else "   checking ..."),
                        width - 1, curses.A_BOLD)
            line += 1
        if result and line < height - 2:
            summary = "  ".join(f"{doctor.symbol(c.status, glyphs)} {c.name}" for c in result)
            scr.addnstr(line, 2, summary, width - 3)
            line += 1
            for c in result:
                if c.status in ("warn", "fail") and line < height - 2:
                    fix = f" -> {c.fix}" if c.fix else ""
                    attr = curses.A_BOLD if c.status == "fail" else curses.A_NORMAL
                    scr.addnstr(line, 2, f"{doctor.symbol(c.status, glyphs)} {c.name}: "
                                         f"{c.detail}{fix}", width - 3, attr)
                    line += 1

        if state["message"]:
            scr.addnstr(height - 2, 0, state["message"], width - 1, curses.A_BOLD)
        scr.addnstr(height - 1, 0,
                    "enter change   r reset to default   q back",
                    width - 1, curses.A_DIM)
        scr.refresh()
        return height, width

    try:
        while True:
            height, width = draw()
            scr.timeout(150 if not checks["future"].done() else -1)
            key = scr.getch()
            if key in (-1, curses.KEY_RESIZE):
                continue
            state["message"] = ""
            if key in (ord("q"), 27, ord(",")):
                return state["changed"]
            if key in (curses.KEY_DOWN, ord("j")):
                state["pos"] = min(len(config.SETTINGS) - 1, state["pos"] + 1)
            elif key in (curses.KEY_UP, ord("k")):
                state["pos"] = max(0, state["pos"] - 1)
            elif key in (curses.KEY_ENTER, 10, 13, ord(" ")):
                change(config.SETTINGS[state["pos"]], height, width)
            elif key == ord("r"):
                setting = config.SETTINGS[state["pos"]]
                if config.source(setting.key) == "env":
                    state["message"] = f"set by ${setting.env}; unset it to change it here"
                else:
                    store(setting, setting.default, reset=True)
    finally:
        pool.shutdown(wait=False)


def run_settings(glyphs=True):
    """The settings page on its own screen. True when anything changed."""
    import curses

    def run(scr):
        curses.curs_set(0)
        return settings_screen(scr, glyphs)

    return curses.wrapper(run)


# --------------------------------------------------------------------------
# first-run wizard
# --------------------------------------------------------------------------

SHELL_HELPER = 'wt() { local p; p=$(odoo-wt pick) && [ -d "$p" ] && cd "$p"; }'

def _ask(prompt, current):
    try:
        answer = input(f"  {prompt} [{current}]: ").strip()
    except EOFError:
        print()
        return current
    return answer or current


def _ask_valid(setting, prompt=None):
    current = config.raw(setting.key)
    while True:
        value = _ask(prompt or setting.label, current)
        error = config.validate(setting.key, value)
        if not error:
            return value
        print(f"    {error}")


def _ask_bool(setting):
    current = config.get(setting.key)
    while True:
        value = _ask(f"{setting.label}? (y/n)", "y" if current else "n").lower()
        if value in ("y", "yes", "n", "no"):
            return "yes" if value.startswith("y") else "no"
        print("    y or n")


def run_setup(glyphs=True):
    """
    Check the machine, then walk through the settings that matter on day one
    and write them. Safe to re-run: every question starts from what is saved.
    """
    print("odoo-wt setup\n")
    print("Checking your machine ...\n")
    checks = doctor.run_checks()
    doctor.report(checks, glyphs)
    print()

    by = config.BY_KEY
    values = {}
    print("Settings - Enter keeps the value in brackets, Ctrl-C quits without saving.\n")
    try:
        if config.source("editor") == "env":
            print(f"  Editor command: {config.raw('editor')} (from $ODOO_WT_EDITOR)")
        else:
            values["editor"] = _ask_valid(by["editor"], "Editor command (code, cursor, ...)")
        values["open_after_create"] = _ask_bool(by["open_after_create"])

        t3_check = next(c for c in checks if c.name == "t3")
        if t3_check.status == "off" and config.raw("t3") != "off":
            print("  T3 Code: not installed, skipped (it switches on by itself once installed)")
        else:
            values["t3"] = _ask_valid(by["t3"], "T3 Code integration (auto/on/off)")

        values["gh"] = _ask_valid(by["gh"], "Use gh for PR info in prune (auto/off)")
    except KeyboardInterrupt:
        print("\n\nNothing saved.")
        return 130

    # Only what was chosen goes in the file; an answer that just kept the
    # default stays a default, so a later version can still change it.
    values = {k: v for k, v in values.items()
              if v != config.BY_KEY[k].default or config.source(k) == "file"}
    failed = config.save(values, mark_only=True)
    if failed:
        print(f"\n! could not write {config.CONFIG_FILE}: {failed}", file=sys.stderr)
        return 1
    print(f"\nSaved to {config.CONFIG_FILE}. Change it any time with `odoo-wt settings`")
    print("or the , key in the manager.")
    print("\nTip: to cd into a worktree, add this to ~/.zshrc or ~/.bashrc, then run `wt`")
    print("and press Enter on the one you want:\n")
    print(f"  {SHELL_HELPER}\n")
    if doctor.failed(checks):
        print("! Some REQUIRED checks failed above. Fix those before using odoo-wt;")
        print("  `odoo-wt doctor` checks again.")
        return 1
    print("All set. Run `odoo-wt` to open the manager.")
    return 0
