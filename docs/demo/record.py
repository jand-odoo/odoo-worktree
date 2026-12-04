"""
Record docs/demo.gif: drive odoo-wt in a pseudo-terminal over the made-up
worktrees from build_env.py, render each screen, and stitch them with ffmpeg.

    uv run --no-project --with pyte --with pillow python docs/demo/record.py

Needs ffmpeg, the DejaVu Sans Mono font, and odoo-wt installed on PATH.
Re-run it after a change to the screens; nothing real is touched.
"""

import copy
import fcntl
import os
import pty
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

import pyte
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).parent))
import build_env  # noqa: E402

COLS, ROWS = 92, 26
FONT_DIR = Path("/usr/share/fonts/truetype/dejavu")
FONT_SIZE = 15
PAD, BAR = 18, 34
OUT = Path(__file__).resolve().parents[1] / "demo.gif"

# A dark theme. pyte names the 8 basic colours; "brown" is its yellow.
BG, FG = (13, 17, 23), (201, 209, 217)
COLORS = {
    "black": (72, 79, 88), "red": (255, 123, 114), "green": (63, 185, 80),
    "brown": (210, 153, 34), "yellow": (210, 153, 34), "blue": (88, 166, 255),
    "magenta": (188, 140, 255), "cyan": (57, 197, 207), "white": (230, 237, 243),
}


class DemoScreen(pyte.Screen):
    """pyte without SU/SD (CSI n S / CSI n T), which ncurses uses to scroll a
    region when a filter shrinks the list. Emulated with index/reverse_index."""

    def _margins(self):
        return (self.margins.top, self.margins.bottom) if self.margins else (0, self.lines - 1)

    def scroll_up(self, count=None, *_, **__):
        x, y = self.cursor.x, self.cursor.y
        self.cursor.y = self._margins()[1]
        for _ in range(count or 1):
            self.index()
        self.cursor.x, self.cursor.y = x, y

    def scroll_down(self, count=None, *_, **__):
        x, y = self.cursor.x, self.cursor.y
        self.cursor.y = self._margins()[0]
        for _ in range(count or 1):
            self.reverse_index()
        self.cursor.x, self.cursor.y = x, y


pyte.Stream.csi = {**pyte.Stream.csi, "S": "scroll_up", "T": "scroll_down"}


class Terminal:
    def __init__(self, env):
        self.screen = DemoScreen(COLS, ROWS)
        self.stream = pyte.ByteStream(self.screen)
        self.frames = []          # (time, snapshot)
        self.gaps = []            # (left, entered): curses gone, then back
        self.left_at = None
        self.start = time.time()
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.environ.clear()
            os.environ.update(env)
            os.execvp("bash", ["bash", "--norc", "--noprofile", "-i"])
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))

    def snapshot(self):
        buf = self.screen.buffer
        cells = tuple(tuple((buf[y][x].data, buf[y][x].fg, buf[y][x].bold, buf[y][x].reverse)
                            for x in range(COLS)) for y in range(ROWS))
        cursor = None if self.screen.cursor.hidden else (self.screen.cursor.x, self.screen.cursor.y)
        return cells, cursor

    def pump(self, seconds):
        """Read output for `seconds`, keeping a frame each time the screen goes
        quiet, so a redraw split across reads is never caught half-done."""
        end, fed = time.time() + seconds, False
        while True:
            left = end - time.time()
            if left <= 0:
                break
            ready, _, _ = select.select([self.fd], [], [], min(left, 0.04))
            if ready:
                try:
                    self.feed(os.read(self.fd, 65536))
                    fed = True
                except OSError:
                    break
            elif fed:
                self.capture()
                fed = False
        if fed:
            self.capture()

    def capture(self):
        snap = self.snapshot()
        if not self.frames or self.frames[-1][1] != snap:
            self.frames.append((time.time() - self.start, snap))

    def clean_frames(self):
        """Drop the shell flashing through between two curses screens (the
        manager handing over to the settings page and back)."""
        for left, entered in self.gaps:
            if entered - left < 0.5:
                self.frames = [f for f in self.frames if not left <= f[0] < entered]
        return self.frames

    def feed(self, data):
        """pyte has no alternate screen, so emulate it: a curses program saves
        the shell's screen on entry (?1049h) and gets it back on exit (?1049l)."""
        enter, leave = b"\x1b[?1049h", b"\x1b[?1049l"
        while data:
            cut = min((i for i in (data.find(enter), data.find(leave)) if i >= 0), default=-1)
            if cut < 0:
                self.stream.feed(data)
                return
            self.stream.feed(data[:cut])
            now = time.time() - self.start
            if data.startswith(enter, cut):
                if self.left_at is not None:
                    self.gaps.append((self.left_at, now))
                    self.left_at = None
                self.saved = (copy.deepcopy(self.screen.buffer), self.screen.cursor.x,
                              self.screen.cursor.y)
                self.screen.erase_in_display(2)
            elif getattr(self, "saved", None):
                buffer, x, y = self.saved
                self.screen.buffer.clear()
                self.screen.buffer.update(buffer)
                self.screen.dirty.update(range(ROWS))
                self.screen.cursor_position(y + 1, x + 1)
                self.saved = None
                self.left_at = now
            data = data[cut + len(enter):]

    def keys(self, data, wait=0.6):
        os.write(self.fd, data.encode() if isinstance(data, str) else data)
        self.pump(wait)

    def type(self, text, wait=0.4, speed=0.07):
        for ch in text:
            self.keys(ch, speed)
        self.pump(wait)


def render(snapshot, fonts, cell_w, cell_h):
    cells, cursor = snapshot
    width, height = PAD * 2 + COLS * cell_w, BAR + PAD * 2 + ROWS * cell_h
    img = Image.new("RGB", (width, height), BG)
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, width, BAR), fill=(22, 27, 34))
    for i, color in enumerate(((255, 95, 86), (255, 189, 46), (39, 201, 63))):
        x = PAD + i * 20
        draw.ellipse((x, BAR / 2 - 6, x + 12, BAR / 2 + 6), fill=color)
    draw.text((width / 2, BAR / 2), "odoo-wt", fill=(139, 148, 158), font=fonts[False],
              anchor="mm")
    top = BAR + PAD
    for y, row in enumerate(cells):
        for x, (ch, fg, bold, reverse) in enumerate(row):
            color = COLORS.get(fg, FG)
            back = None
            if reverse:
                color, back = BG, (color if fg != "default" else FG)
            px, py = PAD + x * cell_w, top + y * cell_h
            if back:
                draw.rectangle((px, py, px + cell_w, py + cell_h), fill=back)
            if cursor == (x, y):
                draw.rectangle((px, py, px + cell_w, py + cell_h), fill=FG)
                color = BG
            if ch.strip():
                draw.text((px, py), ch, fill=color, font=fonts[bold])
    return img


def main():
    if not shutil.which("odoo-wt") or not shutil.which("ffmpeg"):
        sys.exit("needs odoo-wt and ffmpeg on PATH")
    work = Path(tempfile.mkdtemp(prefix="odoo-wt-demo-"))
    home, bin_dir = build_env.main(work / "env")
    env = {
        "HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", "TERM": "screen-256color",
        "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PS1": "\\[\\e[1;32m\\]$\\[\\e[0m\\] ",
        "COLUMNS": str(COLS), "LINES": str(ROWS),
    }
    term = Terminal(env)
    term.pump(0.8)

    term.type("odoo-wt\r", wait=2.4)              # the manager; markers fill in
    for _ in range(3):
        term.keys("j", 0.35)
    term.pump(0.6)
    term.keys("/", 0.3)                           # filter
    term.type("l10n", wait=0.5, speed=0.15)
    term.keys("\r", 1.4)
    term.keys("\x1b", 1.0)                        # drop the filter
    term.keys("s", 1.3)                           # sort by name
    term.keys("s", 0.3)
    term.keys("s", 0.8)                           # back to recent
    term.keys("?", 3.2)                           # every key
    term.keys(" ", 0.8)
    term.keys(",", 3.0)                           # settings, with the checks
    term.keys("j", 0.6)
    term.keys("\r", 1.6)                          # toggle "open after create"
    term.keys("\r", 1.0)
    term.keys("q", 0.9)
    term.keys("q", 0.6)
    term.type("odoo-wt doctor\r", wait=3.5)

    regular = ImageFont.truetype(str(FONT_DIR / "DejaVuSansMono.ttf"), FONT_SIZE)
    bold = ImageFont.truetype(str(FONT_DIR / "DejaVuSansMono-Bold.ttf"), FONT_SIZE)
    fonts = {False: regular, True: bold}
    left, top_, right, bottom = regular.getbbox("M")
    cell_w, cell_h = int(regular.getlength("M")), int(FONT_SIZE * 1.35)

    frames = term.clean_frames()
    listing = []
    for i, (when, snap) in enumerate(frames):
        nxt = frames[i + 1][0] if i + 1 < len(frames) else when + 3.0
        path = work / f"f{i:04d}.png"
        render(snap, fonts, cell_w, cell_h).save(path)
        listing.append(f"file '{path}'\nduration {max(0.02, nxt - when):.3f}\n")
    listing.append(f"file '{work / f'f{len(frames) - 1:04d}.png'}'\n")
    (work / "list.txt").write_text("".join(listing))
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
        "-i", str(work / "list.txt"), "-fps_mode", "vfr",
        "-vf", "split[a][b];[a]palettegen=stats_mode=diff:max_colors=64[p];"
               "[b][p]paletteuse=dither=none",
        "-loop", "0", str(OUT)], check=True)
    shutil.rmtree(work)
    print(f"{OUT}  {OUT.stat().st_size // 1024} KB, {len(frames)} frames")


if __name__ == "__main__":
    main()
