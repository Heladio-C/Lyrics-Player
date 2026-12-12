#!/usr/bin/env python3
"""
oled_lyrics.py -- animated, synced song lyrics on the Desk Buddy's OLED.

Hardware: Raspberry Pi 5 + 0.96" SSD1306 (128 x 64, yellow/blue two-tone,
I2C address 0x3C). Needs lyrics_core.py, lyric_styles.py and pixelfont.py
next to it, and the fonts in ../assets/fonts.

Usage (from the repo root, inside the venv):
    python tools/oled_lyrics.py --demo                         # the demo song, kinetic style
    python tools/oled_lyrics.py --demo --style vhs             # pick a style
    python tools/oled_lyrics.py --list-styles                  # what styles there are
    python tools/oled_lyrics.py songs/mysong.lrc               # press SPACE when you press play on the music
    python tools/oled_lyrics.py songs/mysong.lrc --audio mysong.mp3   # also plays the file (USB/BT speaker)
    python tools/oled_lyrics.py songs/demo.lrc --style arcade --preview out/arcade.mp4   # video, no OLED
    python tools/oled_lyrics.py songs/demo.lrc --preview-all out/all_styles.mp4         # every style at once
    python tools/oled_lyrics.py --tap lyrics.txt --out songs/mysong.lrc   # make a timing file by tapping along
Options:
    --style NAME              kinetic arcade terminal vhs synthwave ledsign flap script poem focus
    --motif eyes|clock|none   centrepiece of the kinetic style (default: eyes)
    --invert                  lit background with dark letters
    --loop  --start SECONDS  --no-wait  --stats

Keys while playing:
    space  play / pause              .  lyrics 0.1 s earlier (if they lag the music)
    s / S  next / previous style     ,  lyrics 0.1 s later   (if they run ahead)
    [  ]   jump back / ahead 5 s     r  restart
    m      eyes / clock / nothing (kinetic style)    i  invert the screen
    h      help                      q  quit

Lyrics file (.lrc, the standard synced-lyrics format, plus two small extras):
    [ti:Song title]  [ar:Artist]  [bpm:100]  [offset:+250]   <- optional header tags
    [00:12.50] words of this line           <- this line starts at 0 min 12.5 s
    [00:15.10] {slide} a big line           <- {mode} picks the kinetic animation (optional)
    [00:19.00] {slam!} <00:19.00>SHIP <00:19.60>IT   <- <time> before a word = exact word time
    [00:22.00]                              <- empty line: "the previous line ends here"
    # lines starting with # are comments
  Modes (kinetic style): stack, left, right, slide, type, slam. "!" flashes the
  screen. The other styles treat {slam} and "!" lines as "make this one big".
"""

from __future__ import annotations

import argparse
import math
import os
import shutil
import subprocess
import sys
import time
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)            # so the other tools/ modules import from any folder
import pixelfont as pf  # noqa: E402
from lyrics_core import (BAND_H, DEMO_SONG, DIRECTIVE, FPS, H, W, Audio, Clock,  # noqa: E402
                         KeyReader, Song, Word, make_device, parse_lrc, send)
from lyric_styles import ROW_PITCH, STYLES, make_style, pack_rows  # noqa: E402

KEYS_HELP = """keys:  space play/pause   . lyrics earlier   , lyrics later   [ ] back/ahead 5 s
       s/S next/previous style   r restart   m eyes/clock/none   i invert   h help   q quit"""


class LyricsPlayer:
    """Runs the lyrics on the OLED: keyboard, song clock, audio, styles, 30 FPS loop."""

    def __init__(self, song, args):
        """Open the screen (and audio), build the starting style.

        Args:
            song: the parsed Song.
            args: the command line (uses style, motif, audio, start, invert,
                no_wait, loop, stats).
        """
        self.song, self.args = song, args
        self.device = make_device()
        self.audio = Audio(args.audio) if args.audio else None
        self.clock = Clock()
        self.clock.seek(args.start)
        self.sync = 0.0                               # added to the clock: the , and . keys
        self.invert = args.invert
        self.motif = args.motif
        self.styles = {}
        for name in STYLES:                           # build them all now, so switching styles
            self.get_style(name)                      # mid-song (s key) never stutters
        self.style = self.get_style(args.style)
        self.state = "play" if (self.audio or args.no_wait) else "ready"
        self.msg, self.msg_until = None, 0.0
        self.t0 = time.monotonic()

    def get_style(self, name: str):
        """The Style object for `name`, made on first use and then kept."""
        if name not in self.styles:
            self.styles[name] = make_style(name, self.song, motif=self.motif)
        return self.styles[name]

    def say(self, text: str, secs: float = 1.2) -> None:
        """Show `text` in the yellow band for `secs` seconds."""
        self.msg, self.msg_until = text, time.monotonic() + secs

    def song_time(self) -> float:
        return self.clock.now() + self.sync

    def play(self) -> None:
        self.state = "play"
        self.clock.play()
        if self.audio:
            self.audio.play(self.clock.now())

    def pause(self) -> None:
        self.clock.pause()
        if self.audio:
            self.audio.stop()

    def seek(self, t: float) -> None:
        self.clock.seek(t)
        if self.audio and self.clock.running:
            self.audio.play(self.clock.now())

    def handle(self, key: str) -> bool:
        """React to one key press. Returns False when it's time to quit."""
        if key == "q":
            return False
        if key == " ":
            if self.state == "ready" or not self.clock.running:
                self.play()
            else:
                self.pause()
        elif key in ".,":
            self.sync += 0.1 if key == "." else -0.1
            self.say(f"SYNC {self.sync:+.1f}S")
        elif key in "[]":
            self.seek(self.clock.now() + (5 if key == "]" else -5))
        elif key == "r":
            self.seek(0.0)
        elif key in "sS":
            names = list(STYLES)
            step = 1 if key == "s" else -1
            self.style = self.get_style(names[(names.index(self.style.name) + step) % len(names)])
            self.say(self.style.label, 1.5)
        elif key == "m" and self.style.motifs:
            order = self.style.motifs
            self.motif = self.style.motif = order[(order.index(self.style.motif) + 1) % len(order)]
            self.say(self.style.motif.upper())
        elif key == "i":
            self.invert = not self.invert
        elif key == "h":
            print(KEYS_HELP)
        return True

    def run(self) -> None:
        """The main loop: keys -> song time -> frame -> screen, ~30 times a second."""
        print(f"{self.song.title}: {len(self.song.lines)} lines, style {self.style.name} "
              f"(s = next style: {', '.join(STYLES)})")
        print("press SPACE when you press play on the music" if self.state == "ready" else "playing")
        print(KEYS_HELP)
        if self.state == "play":
            self.play()
        render_ms, send_ms, frames, last_report = 0.0, 0.0, 0, time.monotonic()
        next_frame = time.monotonic()
        try:
            with KeyReader() as keys:
                while True:
                    key = keys.get()
                    while key:
                        if not self.handle(key):
                            return
                        key = keys.get()
                    t = self.song_time()
                    if self.state == "play" and t > self.style.length:   # song over
                        if self.args.loop:
                            self.seek(0.0)
                        else:
                            self.pause()
                            self.clock.seek(0.0)
                            self.state = "ready"
                    now = time.monotonic()
                    msg = self.msg if now < self.msg_until else None
                    if msg is None and self.state == "play" and not self.clock.running:
                        msg = "PAUSED"
                    a = time.perf_counter()
                    img = self.style.frame(t, now - self.t0, self.state, self.invert, msg)
                    b = time.perf_counter()
                    send(self.device, img)
                    c = time.perf_counter()
                    render_ms += (b - a) * 1000
                    send_ms += (c - b) * 1000
                    frames += 1
                    if self.args.stats and now - last_report >= 5:
                        print(f"[{self.style.name}] render {render_ms / frames:.1f} ms  "
                              f"send {send_ms / frames:.1f} ms  ({frames / (now - last_report):.1f} FPS)")
                        render_ms, send_ms, frames, last_report = 0.0, 0.0, 0, now
                    next_frame += 1 / FPS
                    delay = next_frame - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)
                    elif delay < -0.1:                  # fell behind: don't try to catch up
                        next_frame = time.monotonic()
        finally:
            if self.audio:
                self.audio.stop()
            self.device.clear()
            if abs(self.sync) > 1e-6:
                print(f"tip: add [offset:{self.sync * 1000:+.0f}] to the .lrc header to keep this sync")


# ---------------------------------------------------------------------------
# --preview / --preview-all: render to a video file
# ---------------------------------------------------------------------------

YELLOW, BLUE, OFF = (255, 214, 10), (40, 170, 255), (8, 8, 12)


def colorize(img: Image.Image, scale: int) -> Image.Image:
    """Make a frame look like the real panel: yellow top band, blue below,
    blown up `scale` times with thin dark gaps between pixels.

    Args:
        img: a 128 x 64 mode "1" frame.
        scale: how many screen pixels per OLED pixel.
    Returns:
        an RGB image (128*scale x 64*scale).
    """
    color = Image.new("RGB", (W, H), BLUE)
    color.paste(YELLOW, (0, 0, W, BAND_H))
    out = Image.composite(color, Image.new("RGB", (W, H), OFF), img.convert("L"))
    out = out.resize((W * scale, H * scale), Image.NEAREST)
    if scale >= 3:
        grid = _grid(scale)
        out = ImageChops.multiply(out, grid)
    return out


@lru_cache(maxsize=4)
def _grid(scale: int) -> Image.Image:
    """A multiply mask that darkens the last row/column of every pixel block."""
    g = Image.new("RGB", (W * scale, H * scale), (255, 255, 255))
    d = ImageDraw.Draw(g)
    for x in range(scale - 1, W * scale, scale):
        d.line((x, 0, x, H * scale), fill=(90, 90, 90))
    for y in range(scale - 1, H * scale, scale):
        d.line((0, y, W * scale, y), fill=(90, 90, 90))
    return g


def open_video(path: str, width: int, height: int, fps: int):
    """Start ffmpeg reading raw RGB frames on stdin and writing an .mp4.

    Returns the running process; write frame.tobytes() to proc.stdin, then
    close stdin and wait(). Exits with a message if ffmpeg isn't installed.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg not found -- install it (sudo apt install ffmpeg) or use a .gif path")
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", f"{width}x{height}", "-r", str(fps), "-i", "-",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", path]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE)


def save_frames(path: str, frames, size, fps: int) -> None:
    """Write an iterator of RGB images to `path` (.gif with Pillow, else .mp4 with ffmpeg)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if path.lower().endswith(".gif"):
        first = next(frames)
        first.save(path, save_all=True, append_images=list(frames), duration=round(1000 / fps), loop=0)
        return
    proc = open_video(path, size[0], size[1], fps)
    for f in frames:
        proc.stdin.write(f.tobytes())
    proc.stdin.close()
    proc.wait()


def render_preview(style, path: str, fps: int | None, invert: bool, start: float) -> None:
    """Render one style to an .mp4 (needs ffmpeg) or .gif, without any OLED.

    Args:
        style: a Style object.
        path: output file; the extension picks the format.
        fps: frames per second (default 30 for .mp4, 15 for .gif).
        invert: render the inverted look.
        start: start this many seconds in.
    """
    fps = fps or (15 if path.lower().endswith(".gif") else 30)
    n = int((style.length - start) * fps)
    frames = (colorize(style.frame(start + i / fps, invert=invert), 4) for i in range(n))
    save_frames(path, frames, (W * 4, H * 4), fps)
    print(f"saved {path} ({n} frames, {style.length - start:.1f} s, style {style.name})")


@lru_cache(maxsize=64)
def _label(text: str) -> Image.Image:
    """A style name for the preview grid, in white 2x pixel letters on dark grey."""
    mask = pf.render_text(text, True, 2)
    out = Image.new("RGB", mask.size, (24, 24, 28))
    out.paste((235, 235, 235), (0, 0), mask.convert("L"))
    return out


def render_preview_grid(song, path: str, fps: int | None, invert: bool, motif: str,
                        names=None) -> None:
    """Render every style side by side in one video (2 columns, phone-shaped).

    Args:
        song: the parsed Song.
        path: output .mp4 (or .gif).
        fps: frames per second (default 30, or 12 for .gif).
        invert: render the inverted look.
        motif: kinetic centrepiece.
        names: which styles (default: all of them, in STYLES order).
    """
    names = names or list(STYLES)
    styles = [make_style(n, song, motif=motif) for n in names]
    fps = fps or (12 if path.lower().endswith(".gif") else 30)
    scale, pad, label_h, cols = 3, 14, 20, 2
    pw, ph = W * scale, H * scale
    rows = math.ceil(len(styles) / cols)
    width = cols * pw + (cols + 1) * pad
    height = rows * (ph + label_h) + (rows + 1) * pad
    width, height = width + width % 2, height + height % 2       # x264 needs even sizes
    base = Image.new("RGB", (width, height), (24, 24, 28))
    spots = []
    for i, st in enumerate(styles):
        x = pad + (i % cols) * (pw + pad)
        y = pad + (i // cols) * (ph + label_h + pad)
        base.paste(_label(st.label), (x, y + 2))
        spots.append((x, y + label_h))
    length = max(st.length for st in styles)
    n = int(length * fps)

    def frames():
        for i in range(n):
            t = i / fps
            canvas = base.copy()
            for st, (x, y) in zip(styles, spots):
                canvas.paste(colorize(st.frame(min(t, st.length), invert=invert), scale), (x, y))
            yield canvas

    save_frames(path, frames(), (width, height), fps)
    print(f"saved {path} ({len(styles)} styles, {n} frames, {length:.1f} s)")


# ---------------------------------------------------------------------------
# --tap: make an .lrc by tapping along to the song
# ---------------------------------------------------------------------------

def fmt_time(t: float) -> str:
    """Seconds -> "mm:ss.xx" for .lrc tags, e.g. 72.5 -> "01:12.50"."""
    t = max(0.0, t)
    return f"{int(t // 60):02d}:{t % 60:05.2f}"


def tap_frame(next_text: str | None, done: int, total: int, t: float, started: bool) -> Image.Image:
    """The OLED screen in tap mode: progress in the yellow band, next line below.

    Args:
        next_text: the line the next SPACE will time, or None when all are done.
        done, total: lines tapped so far / in the file.
        t: seconds since the song started.
        started: False before the first SPACE.
    Returns:
        a 128 x 64 mode "1" image.
    """
    img = Image.new("1", (W, H), 0)
    pf.draw_text(img, 0, 1, f"TAP {done}/{total}")
    clock = fmt_time(t)[:5]
    pf.draw_text(img, W - pf.text_width(clock), 1, clock)
    if total:
        img.paste(1, (0, 12, int(W * done / total), 14))
    if not started:
        label, text = "SPACE = START", next_text or ""
    elif next_text is None:
        label, text = "SPACE = END", "(last line done)"
    else:
        label, text = "NEXT:", next_text
    pf.draw_text(img, 1, 18, label)
    text = DIRECTIVE.sub("", text).strip()            # don't show {mode} tags
    for r, row in enumerate(pack_rows([Word(x) for x in text.split()], W - 2, True, False)[:4]):
        pf.draw_text(img, 1, 28 + r * ROW_PITCH, " ".join(w.text for w, _ in row), bold=True)
    return img


def run_tap(args) -> None:
    """Tap SPACE at the start of each lyric line while the song plays; writes an .lrc.

    Keys: SPACE = start the clock / time the next line / end the last line,
    e = mark an instrumental break here, b = undo the last tap, q = save and quit.
    Lines in the text file can already have {mode} tags; they're kept.
    Args:
        args: parsed command line (uses tap, out, audio, title, artist, bpm).
    Returns:
        nothing (writes the .lrc file).
    """
    with open(args.tap, encoding="utf-8") as f:
        lines = [s.strip() for s in f if s.strip() and not s.strip().startswith("#")]
    out = args.out or os.path.splitext(args.tap)[0] + ".lrc"
    try:
        device = make_device()
    except Exception as e:                            # no OLED (e.g. on a laptop): terminal only
        print(f"(no OLED: {e})")
        device = None
    audio = Audio(args.audio) if args.audio else None
    clock, stamps, started = Clock(), [], False
    print(f"{len(lines)} lines. SPACE starts the clock" + (" and the song" if audio else
          " -- press it the moment you press play on the music") + ".")
    print("then SPACE at the start of each line.  e = break here   b = undo   q = save and quit")
    print(f"first line: {lines[0] if lines else '(none)'}")
    try:
        with KeyReader() as keys:
            while True:
                key = keys.get()
                done = sum(1 for _, text in stamps if text)
                if key == "q":
                    break
                if key == " ":
                    if not started:
                        started = True
                        clock.play()
                        if audio:
                            audio.play(0.0)
                    elif done < len(lines):
                        stamps.append((clock.now(), lines[done]))
                        print(f"[{fmt_time(clock.now())}] {lines[done]}")
                    else:
                        stamps.append((clock.now(), ""))
                        print(f"[{fmt_time(clock.now())}] (end)")
                        break
                elif key == "e" and started:
                    stamps.append((clock.now(), ""))
                    print(f"[{fmt_time(clock.now())}] (break)")
                elif key in ("b", "\x7f") and stamps:
                    t, text = stamps.pop()
                    print(f"undid [{fmt_time(t)}] {text or '(break)'}")
                if device is not None:
                    done = sum(1 for _, text in stamps if text)
                    send(device, tap_frame(lines[done] if done < len(lines) else None,
                                           done, len(lines), clock.now(), started))
                time.sleep(1 / FPS)
    finally:
        if audio:
            audio.stop()
        if device is not None:
            device.clear()
    with open(out, "w", encoding="utf-8") as f:
        f.write("# made with: python tools/oled_lyrics.py --tap\n")
        for key, val in (("ti", args.title), ("ar", args.artist), ("bpm", args.bpm)):
            if val:
                f.write(f"[{key}:{val:g}]\n" if key == "bpm" else f"[{key}:{val}]\n")
        for t, text in stamps:
            f.write(f"[{fmt_time(t)}] {text}".rstrip() + "\n")
    print(f"wrote {out} ({sum(1 for _, x in stamps if x)} of {len(lines)} lines timed)")


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    """Read the command line. Returns the argparse Namespace."""
    ap = argparse.ArgumentParser(
        description="Animated, synced song lyrics on the Desk Buddy OLED.",
        epilog=KEYS_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("lrc", nargs="?", help="lyrics file (.lrc)")
    ap.add_argument("--demo", action="store_true", help="play songs/demo.lrc")
    ap.add_argument("--style", choices=list(STYLES), default="kinetic",
                    help="the look (default: kinetic; s/S switch while playing)")
    ap.add_argument("--list-styles", action="store_true", help="list the styles and quit")
    ap.add_argument("--audio", help="also play this audio file (uses mpv, ffplay or cvlc)")
    ap.add_argument("--preview", metavar="OUT", help="render an .mp4 or .gif of --style instead of using the OLED")
    ap.add_argument("--preview-all", metavar="OUT", help="render every style side by side into one video")
    ap.add_argument("--fps", type=int, help="preview frame rate (default 30 for .mp4, 15 for .gif)")
    ap.add_argument("--tap", metavar="TXT", help="make an .lrc by tapping SPACE at each line of TXT")
    ap.add_argument("--out", help="where --tap saves the .lrc (default: next to the .txt)")
    ap.add_argument("--title", help="song title (overrides [ti:])")
    ap.add_argument("--artist", help="artist (overrides [ar:])")
    ap.add_argument("--bpm", type=float, help="tempo for beat effects (overrides [bpm:])")
    ap.add_argument("--motif", choices=("eyes", "clock", "none"), default="eyes",
                    help="centrepiece of the kinetic style (default: eyes)")
    ap.add_argument("--invert", action="store_true", help="lit background, dark letters")
    ap.add_argument("--loop", action="store_true", help="start over when the song ends")
    ap.add_argument("--start", type=float, default=0.0, help="start this many seconds in")
    ap.add_argument("--no-wait", action="store_true", help="start right away instead of waiting for SPACE")
    ap.add_argument("--stats", action="store_true", help="print render/send times every 5 s")
    args = ap.parse_args(argv)
    if args.list_styles:
        return args
    if args.demo and not args.lrc:
        args.lrc = DEMO_SONG
    if not args.tap and not args.lrc:
        ap.error("give a .lrc file, --demo, or --tap lyrics.txt")
    return args


def load_song(path: str, args) -> Song:
    """Read and parse an .lrc file, applying --title/--artist/--bpm.

    Returns: the Song. Exits with a message if the file has no timed lines.
    """
    with open(path, encoding="utf-8") as f:
        song = parse_lrc(f.read())
    if not song.lines:
        raise SystemExit(f"{path}: no timed lyric lines found (they look like: [00:12.50] words)")
    song.title = args.title or song.title or os.path.splitext(os.path.basename(path))[0]
    song.artist = args.artist or song.artist
    if args.bpm:
        song.bpm = args.bpm
    return song


def main() -> None:
    args = parse_args()
    if args.list_styles:
        for name, cls in STYLES.items():
            print(f"  {name:10} {cls.blurb}")
        return
    if args.tap:
        run_tap(args)
        return
    song = load_song(args.lrc, args)
    if args.preview_all:
        render_preview_grid(song, args.preview_all, args.fps, args.invert, args.motif)
        return
    if args.preview:
        render_preview(make_style(args.style, song, motif=args.motif), args.preview,
                       args.fps, args.invert, args.start)
        return
    LyricsPlayer(song, args).run()


if __name__ == "__main__":
    main()
