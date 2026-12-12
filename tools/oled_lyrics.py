#!/usr/bin/env python3
"""
oled_lyrics.py -- animated, synced song lyrics on the Desk Buddy's OLED.

Hardware: Raspberry Pi 5 + 0.96" SSD1306 (128 x 64, yellow/blue two-tone,
I2C address 0x3C). Same wiring and setup as tools/oled_face.py, but this
file doesn't need oled_face.py: it only needs pixelfont.py next to it.

The look copies the example lyric video: words pop in one at a time in
stacked columns, big lines slide across the bottom (with a karaoke fill as
each word is sung), single words slam in with a screen shake, and each
section leaves with a glitchy zoom. The buddy's eyes sit in the middle and
look at each word as it appears (or a spinning clock, like the video), with
flickering "ripple" lines under them.

Usage (from the repo root, inside the venv):
    python tools/oled_lyrics.py --demo                 # the demo song in songs/demo.lrc
    python tools/oled_lyrics.py songs/mysong.lrc       # press SPACE when you press play on the music
    python tools/oled_lyrics.py songs/mysong.lrc --audio mysong.mp3   # also plays the file (USB/BT speaker)
    python tools/oled_lyrics.py songs/demo.lrc --preview out/demo.mp4 # render a video; no OLED needed
    python tools/oled_lyrics.py --tap lyrics.txt --out songs/mysong.lrc  # make a timing file by tapping along
Options:
    --motif eyes|clock|none   what sits between the lyric columns (default: eyes)
    --invert                  lit background with dark letters (the example video's look)
    --loop  --start SECONDS  --no-wait  --stats

Keys while playing:
    space  play / pause              .  lyrics 0.1 s earlier (if they lag the music)
    [  ]   jump back / ahead 5 s     ,  lyrics 0.1 s later   (if they run ahead)
    r      restart                   m  eyes / clock / nothing
    i      invert the screen         h  help        q  quit

Lyrics file (.lrc, the standard synced-lyrics format, plus two small extras):
    [ti:Song title]  [ar:Artist]  [bpm:100]  [offset:+250]   <- optional header tags
    [00:12.50] words of this line           <- this line starts at 0 min 12.5 s
    [00:15.10] {slide} a big line           <- {mode} picks the animation (optional)
    [00:19.00] {slam!} <00:19.00>SHIP <00:19.60>IT   <- <time> before a word = exact word time
    [00:22.00]                              <- empty line: "the previous line ends here"
    # lines starting with # are comments
  Modes: stack (next free column), left, right, slide, type, slam.
  "!" after the mode flashes the screen. No mode = picked automatically.
  Without <time> tags, the words are spread over the line by syllable count.

Screen layout on the two-tone panel:
    rows 0-15   yellow band: song title (scrolls if long), equalizer bars, progress bar
    rows 16-63  blue area: the lyrics, the eyes (or clock) and the ripple lines
    Nothing from the lyrics or the eyes ever goes into the yellow band.

How it works: what's on screen is a function of the song time t and nothing
else (Show.frame(t)). Pausing, seeking, the sync keys and --preview all just
ask for a different t, so the preview video shows exactly what the OLED shows.
"""

from __future__ import annotations

import argparse
import bisect
import math
import os
import random
import re
import select
import shutil
import subprocess
import sys
import termios
import time
import tty
from dataclasses import dataclass, field
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, ".."))
sys.path.insert(0, HERE)            # so "import pixelfont" works from any folder
import pixelfont as pf  # noqa: E402

DEMO_SONG = os.path.join(REPO, "songs", "demo.lrc")

# ---------------------------------------------------------------------------
# Screen layout (pixels)
# ---------------------------------------------------------------------------
W, H = 128, 64
I2C_PORT, I2C_ADDRESS = 1, 0x3C   # Pi I2C bus 1 (GPIO 2/3), the OLED's address
BAND_H = 16           # rows 0-15 are yellow on this panel: HUD only
FPS = 30              # frames per second we aim for (one frame takes ~24 ms to send)

COL_X = {"left": 1, "right": 79}   # left edge of each lyric column
COL_W = 48            # column width; the 30 px between the columns is the eyes' spot
STACK_TOP = 18        # top row of the first stacked word
ROW_PITCH = 9         # 7 px letters + 2 px gap
MAX_ROWS = 5          # 5 rows x 9 px fit in the blue area
WORD_GAP = 4          # space between two words on the same row

IDLE_SPOT = (64, 38)  # where the eyes/clock sit when no lyrics are up
STACK_SPOT = (64, 38) # ...between two stacked columns
SLIDE_SPOT = (64, 27) # ...above a big sliding line

EYE_W, EYE_H, EYE_R, EYE_DX = 9, 13, 4, 6    # mini buddy eyes: size, corner radius, offset from centre
GAZE_X, GAZE_Y = 2, 2                         # how far (px) the eyes shift to look at a word

SLIDE_SIZE = 24                  # font size of sliding lines (capitals ~17 px tall)
SLAM_SIZES = range(48, 19, -2)   # slam tries the biggest size that fits, from 48 down to 20

# ---------------------------------------------------------------------------
# Animation timing (seconds)
# ---------------------------------------------------------------------------
POP = 0.14            # a stacked word drops + wipes in
SLAM_POP = 0.12       # a slam word shrinks from 1.8x to full size
SHAKE = 0.30          # screen shake after a slam word
FLASH = 0.07          # "!" inverts the screen this long (~2 frames)
EXIT = 0.35           # exit animation (glitch zoom or drop)
MIN_SHOW = 0.25       # the last word stays up at least this long before the exit starts
LINGER = 4.0          # if nothing comes next, lyrics leave this long after the last word
SLIDE_LEAD = 0.35     # a sliding line starts coming in this long before its first word
WORD_FILL_MAX = 0.6   # the karaoke fill crosses one word in at most this long
MOTIF_MOVE = 0.30     # the eyes glide to a new spot in this long
HAPPY = 1.5           # happy ^ ^ eyes last this long after a "!" moment

# Blink shape from oled_test.py: (seconds into the blink, eye height factor).
BLINK = ((0.00, 1.0), (0.05, 0.5), (0.09, 0.05), (0.13, 0.5), (0.18, 1.07), (0.24, 1.0))

MODES = ("auto", "stack", "left", "right", "slide", "type", "slam")


# ---------------------------------------------------------------------------
# Small math helpers
# ---------------------------------------------------------------------------

def clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    """Limit x to the range [lo, hi]. Returns the limited value."""
    return lo if x < lo else hi if x > hi else x


def ease_out(p: float) -> float:
    """Fast start, gentle stop. p and the result both go from 0 to 1."""
    return 1 - (1 - p) ** 3


def ease_out_back(p: float) -> float:
    """Like ease_out but overshoots a little past 1 before settling (a bounce)."""
    c = 1.7
    return 1 + (c + 1) * (p - 1) ** 3 + c * (p - 1) ** 2


def smoothstep(p: float) -> float:
    """Gentle start and gentle stop; p is clamped to 0..1 first."""
    p = clamp(p)
    return p * p * (3 - 2 * p)


def interp(keys, t: float) -> float:
    """Piecewise-linear lookup in a list of (time, value) points.

    Args:
        keys: list of (time, value) tuples sorted by time.
        t: the time to look up.
    Returns:
        the value at t, joining the points with straight lines; before the
        first point it's the first value, after the last point the last value.
    """
    if t <= keys[0][0]:
        return keys[0][1]
    if t >= keys[-1][0]:
        return keys[-1][1]
    for (t0, v0), (t1, v1) in zip(keys, keys[1:]):
        if t0 <= t < t1:
            return v0 if t1 <= t0 else v0 + (v1 - v0) * (t - t0) / (t1 - t0)
    return keys[-1][1]


# ---------------------------------------------------------------------------
# Big font (Anton) for sliding and slam words
# ---------------------------------------------------------------------------

FONT_CANDIDATES = (
    os.path.join(REPO, "assets", "fonts", "Anton-Regular.ttf"),       # shipped with the repo
    "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf",  # fallbacks on Raspberry Pi OS
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


@lru_cache(maxsize=None)
def big_font(size: int):
    """Load the big display font at `size` (cached).

    Args:
        size: font size in pixels (roughly the height of the tallest letters
            plus some room above).
    Returns:
        a PIL ImageFont, or None if none of FONT_CANDIDATES exists (then the
        pixel font, scaled up, is used instead).
    """
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return None


def _fallback_scale(size: int) -> int:
    """Pixel-font scale used in place of the big font at `size`."""
    return max(1, round(size / 10))


@lru_cache(maxsize=None)
def big_metrics(size: int) -> tuple[int, int]:
    """Where capitals sit in the big font, so every word lines up on one baseline.

    Args:
        size: font size.
    Returns:
        (top, height): `top` is how far below the drawing origin the top of
        a capital H is, `height` is the image height that fits capitals plus
        Q's tail and commas, with 1 px of padding above and below.
    """
    font = big_font(size)
    if font is None:
        return 0, pf.HEIGHT * _fallback_scale(size)
    top = font.getbbox("H", stroke_width=1)[1]
    bottom = font.getbbox("HQ,", stroke_width=1)[3]
    return top, bottom - top + 2


def cap_height(size: int) -> int:
    """Height in pixels of a capital letter in the big font at `size`.

    In images from render_big() a capital fills rows 1 .. cap_height (the
    hollow version reaches one row further, row cap_height + 1).
    """
    font = big_font(size)
    if font is None:
        return pf.HEIGHT * _fallback_scale(size)
    _, top, _, bottom = font.getbbox("H")
    return bottom - top


def big_length(text: str, size: int) -> float:
    """Width of `text` in the big font (capitals), trailing spaces included."""
    font = big_font(size)
    if font is None:
        return pf.text_width(text, True, _fallback_scale(size))
    return font.getlength(text.upper())


@lru_cache(maxsize=512)
def render_big(text: str, size: int, outline: bool = False) -> Image.Image:
    """Draw `text` in capitals in the big font, on its own mode "1" image (cached).

    Args:
        text: the word or line.
        size: font size; all words of the same size share one baseline.
        outline: if True, draw only the outline of the letters (hollow). Used
            for the not-yet-sung part of a sliding line, so the karaoke fill
            shows as hollow -> solid.
    Returns:
        an image as tall as big_metrics(size) says and as wide as the text
        (+3 px). The text starts 1 px in from the left edge.
    """
    text = text.upper()
    font = big_font(size)
    if font is None:
        return pf.render_text(text, bold=True, scale=_fallback_scale(size))
    top, height = big_metrics(size)
    width = int(math.ceil(font.getlength(text))) + 3
    img = Image.new("1", (max(1, width), height), 0)
    d = ImageDraw.Draw(img)
    d.fontmode = "1"                       # no anti-aliasing: pixels are on or off
    xy = (1, 1 - top)
    if outline:
        d.text(xy, text, font=font, fill=1, stroke_width=1, stroke_fill=1)  # fat letters...
        d.text(xy, text, font=font, fill=0)                                 # ...minus the inside
    else:
        d.text(xy, text, font=font, fill=1)
    return img


# ---------------------------------------------------------------------------
# Reading .lrc files
# ---------------------------------------------------------------------------

@dataclass
class Word:
    text: str                 # the word as written in the file
    t: float | None = None    # when it's sung (seconds); None until filled in


@dataclass
class Line:
    t: float                  # when the line starts
    words: list               # list of Word
    mode: str = "auto"        # which animation (see MODES)
    flash: bool = False       # "!" given: flash the screen
    end: float | None = None  # set by an empty timestamp line after it


@dataclass
class Song:
    title: str = ""
    artist: str = ""
    bpm: float | None = None  # beats per minute: makes the eyes bounce on the beat
    beat0: float = 0.0        # time of one beat, so the bounce lines up ([beat:mm:ss.xx])
    length: float | None = None
    lines: list = field(default_factory=list)


TIME_TAG = re.compile(r"\[(\d+):(\d+(?:[.:]\d+)?)\]")       # [mm:ss.xx]
META_TAG = re.compile(r"^\[([A-Za-z]+):(.*)\]$")            # [ti:Title]
WORD_TAG = re.compile(r"<(\d+):(\d+(?:[.:]\d+)?)>")         # <mm:ss.xx>
WORD_SPLIT = re.compile(r"(<\d+:\d+(?:[.:]\d+)?>)")         # same, kept when splitting
DIRECTIVE = re.compile(r"^\{\s*([A-Za-z]*)\s*(!?)\s*\}")    # {slide} or {slam!}


def tag_time(minutes: str, seconds: str) -> float:
    """Turn the two parts of a [mm:ss.xx] tag into seconds.

    Args:
        minutes: e.g. "01".
        seconds: e.g. "12.50" (some files write "12:50"; that works too).
    Returns:
        seconds as a float, e.g. 72.5.
    """
    return int(minutes) * 60 + float(seconds.replace(":", "."))


def parse_clock(text: str) -> float:
    """Turn "3:20", "00:01.5" or "200" into seconds (for header tags)."""
    secs = 0.0
    for part in text.strip().replace(",", ".").split(":"):
        secs = secs * 60 + float(part)
    return secs


def syllables(word: str) -> int:
    """Rough syllable count, used to spread untimed words over a line.

    Counts groups of vowels ("beau-ti-ful" -> 3) and drops a silent final e.
    Args:
        word: one word.
    Returns:
        an int, at least 1.
    """
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return 1
    n = len(re.findall(r"[aeiouy]+", w))
    if w.endswith("e") and not w.endswith(("le", "ee")) and n > 1:
        n -= 1
    return max(1, n)


def parse_body(t: float, body: str, offset: float) -> Line | None:
    """Parse what comes after the [mm:ss.xx] tag(s) of one lyric line.

    Args:
        t: the line's start time (offset already applied).
        body: e.g. "{slam!} <00:19.00>SHIP <00:19.60>IT".
        offset: the [offset:] value in seconds, applied to <word> tags too.
    Returns:
        a Line, or None if there are no words (that means "line ends here").
    """
    mode, flash = "auto", False
    m = DIRECTIVE.match(body)
    if m:
        mode = (m.group(1) or "auto").lower()
        flash = bool(m.group(2))
        body = body[m.end():].strip()
        if mode not in MODES:
            print(f"warning: unknown mode {{{mode}}} at {t:.2f}s, using auto", file=sys.stderr)
            mode = "auto"
    words, pending = [], None
    for piece in WORD_SPLIT.split(body):      # text, tag, text, tag, ...
        tag = WORD_TAG.fullmatch(piece)
        if tag:
            pending = tag_time(*tag.groups()) - offset
            continue
        for text in piece.split():
            words.append(Word(text, pending))
            pending = None                    # a tag only times the word right after it
    return Line(t, words, mode, flash) if words else None


def fill_word_times(line: Line, next_t: float | None) -> None:
    """Give every word of `line` a time, keeping any <time> tags it already has.

    Untimed words between two timed ones are spread between them by syllable
    count. Untimed words at the end go ~0.28 s per syllable (about how fast
    people sing), squeezed if needed so the line is done within 80% of the
    time until the next line.

    Args:
        line: the Line to fill in (changed in place).
        next_t: start of the next line, or None for the last line.
    Returns:
        nothing.
    """
    words = line.words
    limits = [x for x in (next_t, line.end) if x is not None]
    gap = max(0.3, (min(limits) if limits else line.t + 4.0) - line.t)
    if words[0].t is None:
        words[0].t = line.t
    weights = [syllables(w.text) for w in words]
    known = [i for i, w in enumerate(words) if w.t is not None]
    for a, b in zip(known, known[1:]):                     # gaps between timed words
        total = sum(weights[a:b])
        acc = 0
        for i in range(a + 1, b):
            acc += weights[i - 1]
            words[i].t = words[a].t + (words[b].t - words[a].t) * acc / total
    last = known[-1]
    if last < len(words) - 1:                              # untimed words at the end
        before = sum(weights[last:-1])                     # syllables before the last word
        room = max(0.2, line.t + 0.8 * gap - words[last].t)
        per = min(0.28, room / max(1, before))
        acc = 0
        for i in range(last + 1, len(words)):
            acc += weights[i - 1]
            words[i].t = words[last].t + per * acc
    for a, b in zip(words, words[1:]):                     # never go backwards in time
        b.t = max(b.t, a.t)


def parse_lrc(text: str) -> Song:
    """Read a whole .lrc file.

    Args:
        text: the file's contents.
    Returns:
        a Song with its lines sorted by time and every word timed.
    """
    song, offset, entries = Song(), 0.0, []
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        meta = META_TAG.match(s)
        if meta:
            key, val = meta.group(1).lower(), meta.group(2).strip()
            try:
                if key == "ti":
                    song.title = val
                elif key == "ar":
                    song.artist = val
                elif key == "bpm":
                    song.bpm = float(val) or None
                elif key == "beat":
                    song.beat0 = parse_clock(val)
                elif key == "length":
                    song.length = parse_clock(val)
                elif key == "offset":
                    offset = float(val) / 1000.0     # LRC offsets are in milliseconds
            except ValueError:
                print(f"warning: couldn't read [{key}:{val}]", file=sys.stderr)
            continue                                  # other tags ([al:], [by:]...) are ignored
        times, pos = [], 0
        while (m := TIME_TAG.match(s, pos)):          # a line can have several times (repeats)
            times.append(tag_time(*m.groups()))
            pos = m.end()
        if times:
            entries.extend((t, s[pos:].strip()) for t in times)
    entries.sort(key=lambda e: e[0])
    for t, body in entries:
        line = parse_body(t - offset, body, offset)
        if line is None:                              # empty line = previous line ends here
            if song.lines and song.lines[-1].end is None:
                song.lines[-1].end = t - offset
            continue
        song.lines.append(line)
    for i, line in enumerate(song.lines):
        nxt = song.lines[i + 1].t if i + 1 < len(song.lines) else None
        fill_word_times(line, nxt)
    return song


# ---------------------------------------------------------------------------
# Planning: turn lines into "pages" (what's on screen together)
# ---------------------------------------------------------------------------

@dataclass
class Item:
    """One word placed on the screen."""
    text: str
    t: float                 # when it appears
    img: Image.Image         # the pre-drawn word
    x: int
    y: int
    dur: float = 0.0         # type mode: how long typing the word takes

    @property
    def center(self) -> tuple[float, float]:
        return self.x + self.img.width / 2, self.y + self.img.height / 2


@dataclass
class Page:
    """Everything shown between two exits: one or two stacked columns, one
    sliding line, one typed line, or one slam."""
    kind: str                                  # "stack" | "slide" | "type" | "slam"
    items: list = field(default_factory=list)  # Items sorted by time (not used by slide)
    right_free: bool = False                   # stack: the right column is still empty
    hold_until: float | None = None            # an empty .lrc line ended it here
    motif: tuple | None = STACK_SPOT           # where the eyes go (None = hidden)
    ripple_rows: int = 3                       # ripple lines under the eyes
    exit: str = "glitch"                       # "glitch" (zoom) or "drop" (fall)
    flashes: list = field(default_factory=list)  # times of "!" flashes
    lead: float = 0.0                          # starts animating this long before `start`
    start: float = 0.0                         # first word time
    last: float = 0.0                          # last word time
    exit_start: float = 0.0
    exit_end: float = 0.0
    item_times: list = field(default_factory=list)
    # slide pages only:
    strip: Image.Image | None = None           # the whole line, solid
    strip_outline: Image.Image | None = None   # the whole line, hollow
    strip_y: int = 0
    fill_keys: list = field(default_factory=list)  # [(time, x)]: karaoke fill edge over time

    @property
    def enter(self) -> float:
        return self.start - self.lead


def pack_rows(words, max_w: int, bold: bool, one_per_row: bool):
    """Split words into rows that are at most `max_w` pixels wide.

    Args:
        words: list of Word.
        max_w: row width limit in pixels.
        bold: measure with the bold pixel font.
        one_per_row: put every word on its own row (the video's look).
    Returns:
        a list of rows; each row is a list of (Word, width_in_px).
        A single word wider than max_w still gets its own row.
    """
    rows = []
    for w in words:
        width = pf.text_width(w.text, bold)
        if rows and not one_per_row:
            used = sum(x for _, x in rows[-1]) + WORD_GAP * len(rows[-1])
            if used + width <= max_w:
                rows[-1].append((w, width))
                continue
        rows.append([(w, width)])
    return rows


def fit_column(words):
    """Find a way to fit a line into one 48 px column.

    Tries, in order: bold one-word-per-row, bold packed, regular one-per-row,
    regular packed.
    Args:
        words: list of Word.
    Returns:
        (rows, bold) as from pack_rows, or None if it can't fit in MAX_ROWS rows.
    """
    for bold in (True, False):
        if max(pf.text_width(w.text, bold) for w in words) > COL_W:
            continue
        for one in (True, False):
            rows = pack_rows(words, COL_W, bold, one)
            if len(rows) <= MAX_ROWS:
                return rows, bold
    return None


def add_column(page: Page, line: Line, side: str) -> None:
    """Lay out `line` as a stacked column on the left or right of `page`.

    Args:
        page: a "stack" Page (changed in place: Items are added).
        line: the Line to place.
        side: "left" or "right".
    Returns:
        nothing.
    """
    fit = fit_column(line.words)
    rows, bold = fit if fit else (pack_rows(line.words, COL_W, False, False), False)
    for r, row in enumerate(rows):
        x, y = COL_X[side], STACK_TOP + r * ROW_PITCH
        for word, width in row:
            text = pf.normalize(word.text)
            page.items.append(Item(text, word.t, pf.render_text(text, bold), x, y))
            x += width + WORD_GAP
    if line.flash:
        page.flashes.append(line.words[0].t)


def make_slide(line: Line) -> Page:
    """Make a page where the whole line is one big strip that slides in from the
    right, fills in word by word (hollow -> solid) and scrolls to keep the
    word being sung on screen.

    Args:
        line: the Line.
    Returns:
        the new Page. fill_keys holds (time, x) points: at each word's time
        the fill edge is at the word's left side, and it reaches the word's
        right side at the next word's time (or WORD_FILL_MAX later, if sooner).
    """
    page = Page("slide", motif=SLIDE_SPOT, ripple_rows=1, exit="drop")
    texts = [w.text for w in line.words]
    full = " ".join(texts)
    page.strip = render_big(full, SLIDE_SIZE)
    page.strip_outline = render_big(full, SLIDE_SIZE, outline=True)
    page.strip_y = H - 2 - cap_height(SLIDE_SIZE)   # capitals end on the bottom row; Q's tail/commas get clipped
    for i, w in enumerate(line.words):
        x0 = 1 + (big_length(" ".join(texts[:i]) + " ", SLIDE_SIZE) if i else 0)
        x1 = x0 + big_length(w.text, SLIDE_SIZE)
        nxt = line.words[i + 1].t if i + 1 < len(line.words) else w.t + 0.45
        d = max(0.05, min(WORD_FILL_MAX, nxt - w.t))
        page.fill_keys += [(w.t, x0), (w.t + d, x1)]
    page.fill_keys.append((page.fill_keys[-1][0] + 0.01, page.strip.width))
    page.start, page.last = line.words[0].t, line.words[-1].t
    if line.flash:
        page.flashes.append(page.start)
    return page


def make_type(line: Line) -> Page:
    """Make a page where the line is typed out letter by letter, centred near
    the bottom, with a blinking cursor. The eyes move up to make room.

    Args:
        line: the Line.
    Returns:
        the new Page (eyes hidden if the text needs 4+ rows).
    """
    rows = pack_rows(line.words, W - 6, False, False)
    y0 = max(STACK_TOP, H - len(rows) * ROW_PITCH + 1)
    my = min(38, y0 - 12)                    # leaves room for the clock (it's taller than the eyes)
    page = Page("type", motif=(64, my) if my - EYE_H // 2 >= STACK_TOP else None,
                ripple_rows=0, exit="glitch")
    words = line.words
    for r, row in enumerate(rows):
        row_w = sum(wd for _, wd in row) + WORD_GAP * (len(row) - 1)
        x, y = (W - row_w) // 2, y0 + r * ROW_PITCH
        for word, width in row:
            i = words.index(word)
            nxt = words[i + 1].t if i + 1 < len(words) else word.t + 0.5
            text = pf.normalize(word.text)
            dur = min(0.06 * len(text), max(0.05, nxt - word.t))
            page.items.append(Item(text, word.t, pf.render_text(text), x, y, dur))
            x += width + WORD_GAP
    if line.flash:
        page.flashes.append(words[0].t)
    return page


def make_slam(line: Line) -> Page:
    """Make a page where each word lands huge, with a pop and a screen shake.

    Picks the biggest font size (48 down to 20) at which the line fits on one
    row; if it can't, splits it into two rows.
    Args:
        line: the Line (best with 1-3 words).
    Returns:
        the new Page (eyes hidden while it's up), or None if the line doesn't
        fit even in two rows at size 20 (plan() then makes it a slide).
    """
    texts = [w.text for w in line.words]
    stage_h = H - STACK_TOP
    layout = None
    for size in SLAM_SIZES:                           # one row?
        if big_length(" ".join(texts), size) + 4 <= W - 2 and big_metrics(size)[1] <= stage_h:
            layout = (size, [line.words])
            break
    if layout is None and len(texts) > 1:             # two rows, split where it's most even
        best = min(range(1, len(texts)), key=lambda k: max(
            big_length(" ".join(texts[:k]), 20), big_length(" ".join(texts[k:]), 20)))
        rows = [line.words[:best], line.words[best:]]
        for size in SLAM_SIZES:
            if (2 * big_metrics(size)[1] <= stage_h and
                    all(big_length(" ".join(w.text for w in r), size) + 4 <= W - 2 for r in rows)):
                layout = (size, rows)
                break
    if layout is None:
        return None                                    # too long for a slam
    size, rows = layout
    row_h = big_metrics(size)[1]
    y = STACK_TOP + (stage_h - row_h * len(rows)) // 2
    page = Page("slam", motif=None, ripple_rows=0, exit="glitch")
    for row in rows:
        row_texts = [w.text for w in row]
        x_start = (W - big_length(" ".join(row_texts), size)) / 2
        for i, w in enumerate(row):
            x0 = x_start + (big_length(" ".join(row_texts[:i]) + " ", size) if i else 0)
            page.items.append(Item(w.text.upper(), w.t, render_big(w.text, size), round(x0) - 1, y))
            if line.flash:
                page.flashes.append(w.t)
        y += row_h
    return page


def schedule(pages) -> None:
    """Work out when each page comes in and when it leaves (changes pages in place).

    A page's exit animation ends right when the next page comes in, but it
    never starts until the page's last word has been up for MIN_SHOW (lines
    sung back to back just cut). With nothing coming soon, the page leaves
    LINGER seconds after its last word, or where an empty .lrc line says.
    Args:
        pages: the list of Pages, in order.
    Returns:
        nothing.
    """
    for p in pages:
        if p.kind != "slide":
            p.items.sort(key=lambda it: it.t)
            p.item_times = [it.t for it in p.items]
            p.start, p.last = p.item_times[0], p.item_times[-1]
    for i, p in enumerate(pages):
        if p.kind == "slide":
            free_from = pages[i - 1].last + MIN_SHOW if i else -1e9
            p.lead = clamp(p.start - free_from, 0.0, SLIDE_LEAD)
    for i, p in enumerate(pages):
        nxt = pages[i + 1].enter if i + 1 < len(pages) else math.inf
        end = min(nxt, p.last + LINGER + (WORD_FILL_MAX if p.kind == "slide" else 0.0))
        if p.hold_until is not None and p.hold_until > p.last:
            end = min(end, p.hold_until)
        p.exit_end = end
        show = MIN_SHOW * (2 if p.kind == "slide" else 1)
        p.exit_start = max(end - EXIT, min(end, p.last + show))
        if p.exit_end - p.exit_start < 0.08:          # no room for an exit: just cut
            p.exit_start = p.exit_end


def plan(song: Song):
    """Decide each line's animation and group the lines into pages.

    "auto" lines become: a slam if they have "!" and 1-3 words; a stacked
    column if they fit in one; otherwise a slide, or a typed line right
    after a slide (for variety). Two stacked lines in a row share a page
    (left column, then right), like the video.
    Args:
        song: the parsed Song.
    Returns:
        a list of scheduled Pages.
    """
    pages, prev_big = [], None
    for line in song.lines:
        kind = line.mode
        if kind == "auto":
            if line.flash and len(line.words) <= 3:
                kind = "slam"
            elif fit_column(line.words):
                kind = "stack"
            elif prev_big == "slide" and len(pack_rows(line.words, W - 6, False, False)) <= 3:
                kind = "type"
            else:
                kind = "slide"
        if kind in ("slide", "type"):
            prev_big = kind
        cur = pages[-1] if pages else None
        if kind in ("stack", "left", "right"):
            if (kind != "left" and cur is not None and cur.kind == "stack" and cur.right_free
                    and cur.hold_until is None
                    and line.t - max(it.t for it in cur.items) < 6.0):
                add_column(cur, line, "right")
                cur.right_free = False
            else:
                side = "right" if kind == "right" else "left"
                page = Page("stack", right_free=(side == "left"))
                add_column(page, line, side)
                pages.append(page)
        elif kind == "slide":
            pages.append(make_slide(line))
        elif kind == "type":
            pages.append(make_type(line))
        else:
            pages.append(make_slam(line) or make_slide(line))   # too long to slam: slide it
        if line.end is not None:
            pages[-1].hold_until = line.end
    schedule(pages)
    return pages


# ---------------------------------------------------------------------------
# Drawing pieces
# ---------------------------------------------------------------------------

def draw_eyes(img: Image.Image, cx: float, cy: float, openness: float,
              squash: float, happy: bool) -> None:
    """Draw the mini buddy eyes (same shape as the rest face, scaled down).

    Args:
        img: mode "1" image to draw on.
        cx, cy: centre point between the two eyes.
        openness: 1 = open, 0 = shut (blinks and appearing use this).
        squash: 0..1, the beat "bounce": eyes get a bit wider and shorter.
        happy: draw ^ ^ arcs instead.
    Returns:
        nothing.
    """
    d = ImageDraw.Draw(img)
    w = EYE_W * (1 + 0.08 * squash)
    h = EYE_H * openness * (1 - 0.15 * squash)
    for side in (-1, 1):
        ex = cx + side * EYE_DX
        if happy:
            d.arc((round(ex - 5), round(cy - 3), round(ex + 5), round(cy + 8)), 200, 340, fill=1, width=3)
        elif h < 2.5:                                   # (nearly) shut: a 2 px line
            d.rectangle((round(ex - w / 2), round(cy), round(ex + w / 2) - 1, round(cy) + 1), fill=1)
        else:
            x0, y0 = round(ex - w / 2), round(cy - h / 2)
            x1, y1 = round(ex + w / 2) - 1, round(cy + h / 2) - 1
            r = min(EYE_R, (y1 - y0) // 2, (x1 - x0) // 2)
            d.rounded_rectangle((x0, y0, x1, y1), radius=r, fill=1)


def draw_clock(img: Image.Image, cx: float, cy: float, t: float, openness: float,
               energy: float, bpm: float | None) -> None:
    """Draw the drifting clock from the example video.

    Args:
        img: mode "1" image to draw on.
        cx, cy: its spot (it drifts a couple of pixels around it).
        t: song time; turns the hands (minute hand: one turn per bar of 4
            beats, or every 2 s without a bpm).
        openness: 0..1 size factor (it grows in when it appears).
        energy: 0..1+, makes it pulse a pixel bigger on words/beats.
        bpm: the song's tempo, or None.
    Returns:
        nothing.
    """
    d = ImageDraw.Draw(img)
    cx += 2 * math.sin(t * 0.9)
    cy += math.sin(t * 1.3 + 1)
    r = (9 + min(1.0, energy)) * openness
    if r < 1.5:
        return
    d.ellipse((round(cx - r), round(cy - r), round(cx + r), round(cy + r)), outline=1, width=1)
    turn = 240 / bpm if bpm else 2.0
    for angle, length, width in ((2 * math.pi * t / turn, 0.78 * r, 1),
                                 (2 * math.pi * t / (turn * 12), 0.48 * r, 2)):
        d.line((round(cx), round(cy), round(cx + length * math.sin(angle)),
                round(cy - length * math.cos(angle))), fill=1, width=width)


def draw_ripple(img: Image.Image, mx: float, top: float, rows: int, t: float, energy: float) -> None:
    """Draw the flickering dashed "reflection" lines under the eyes/clock.

    The dash pattern changes 12 times a second; more energy (a word just
    sung, or a beat) = more dashes lit.
    Args:
        img: mode "1" image.
        mx: the eyes'/clock's x; the lines are centred under it.
        top: y of the first line; the others follow 3 px apart.
        rows: how many lines (each one shorter than the one above).
        t: song time (picks the dash pattern).
        energy: 0..1+.
    Returns:
        nothing.
    """
    if rows <= 0:
        return
    d = ImageDraw.Draw(img)
    rng = random.Random(int(t * 12) * 31 + 7)
    density = 0.25 + 0.65 * min(1.0, energy)
    for k in range(rows):
        y = round(top) + 3 * k
        if y > H - 1:
            break
        half = 12 - 3 * k
        x, end = round(mx) - half, round(mx) + half
        while x < end:
            seg = rng.randint(1, 4)
            if rng.random() < density:
                d.line((x, y, min(x + seg - 1, end), y), fill=1)
            x += seg + rng.randint(1, 2)


def glitch_exit(layer: Image.Image, p: float, t: float, center) -> Image.Image:
    """The video's exit: zoom in on `center` while horizontal slices jump
    sideways and drop out.

    Args:
        layer: the lyrics image to break up.
        p: progress 0..1 through the exit.
        t: song time (picks which slices glitch, new every frame).
        center: (x, y) point that stays put while zooming.
    Returns:
        a new mode "1" image.
    """
    s = 1 + 1.2 * p * p
    cx, cy = center
    box = (cx - cx / s, cy - cy / s, cx + (W - cx) / s, cy + (H - cy) / s)
    zoomed = layer.resize((W, H), Image.NEAREST, box=box)
    rng = random.Random(int(t * FPS) * 7919 + 13)
    out = Image.new("1", (W, H), 0)
    y = 0
    while y < H:
        band = rng.randint(1, 4)
        if rng.random() >= p * 0.7:                  # later in the exit, more slices vanish
            dx = 0
            if rng.random() < 0.25 + 0.6 * p:
                m = 1 + int(10 * p)
                dx = rng.randint(-m, m)
            out.paste(zoomed.crop((0, y, W, min(H, y + band))), (dx, y))
        y += band
    return out


def drop_exit(layer: Image.Image, p: float) -> Image.Image:
    """Exit for sliding lines: everything falls off the bottom, speeding up.

    Args:
        layer: the lyrics image.
        p: progress 0..1.
    Returns:
        a new mode "1" image.
    """
    out = Image.new("1", (W, H), 0)
    out.paste(layer, (0, round(60 * p * p)))
    return out


# ---------------------------------------------------------------------------
# The show: everything precomputed for one song, then frame(t) draws any moment
# ---------------------------------------------------------------------------

class Show:
    def __init__(self, song: Song, motif: str = "eyes", seed: int = 7):
        """Plan the song and precompute everything frame() needs.

        Args:
            song: the parsed Song.
            motif: "eyes", "clock" or "none".
            seed: random seed for blinks and glances (same seed = same show).
        """
        self.song, self.motif = song, motif
        self.pages = plan(song)
        self.page_enters = [p.enter for p in self.pages]
        self.onsets = sorted(w.t for line in song.lines for w in line.words)
        self.flashes = sorted(t for p in self.pages for t in p.flashes)
        last_exit = self.pages[-1].exit_end if self.pages else 0.0
        self.length = max(song.length or 0.0, last_exit + 1.0)

        # Where the eyes are over time: (time, spot) keyframes, spot None = hidden.
        keys = [(-1e9, IDLE_SPOT)]
        for i, p in enumerate(self.pages):
            keys.append((p.enter, p.motif))
            nxt = self.pages[i + 1].enter if i + 1 < len(self.pages) else math.inf
            if nxt - p.exit_end > 0.4:
                keys.append((p.exit_end, IDLE_SPOT))
        self.motif_keys = keys
        self.motif_key_times = [k[0] for k in keys]

        # Happy eyes after a "!" (after the page is gone, if it hid the eyes).
        self.happy_windows = []
        for p in self.pages:
            if p.flashes:
                t0 = p.exit_end if p.motif is None else p.flashes[0]
                self.happy_windows.append((t0, t0 + HAPPY))

        rng = random.Random(seed)
        blinks, t = [], 1.2
        while t < self.length + 120:               # +120 s so the ready screen keeps blinking
            blinks.append(t)
            t += rng.uniform(2.5, 5.5)
        self.blinks = sorted(blinks + [p.enter for p in self.pages])
        self.glances, t = [(0.0, 0, 0)], 2.0      # idle "looking around": (time, dx, dy)
        while t < self.length + 120:
            self.glances.append((t, rng.choice((-2, -1, 0, 0, 1, 2)), rng.choice((-1, 0, 0, 1))))
            t += rng.uniform(1.5, 4.0)
        self.glance_times = [g[0] for g in self.glances]

        name = song.title or "DESK BUDDY"
        self.title_img = pf.render_text(f"{name} - {song.artist}" if song.artist else name)

    # -- lookups -------------------------------------------------------------

    def active_page(self, t: float) -> Page | None:
        """The page on screen at time t, or None between pages."""
        i = bisect.bisect_right(self.page_enters, t) - 1
        if i >= 0 and t < self.pages[i].exit_end:
            return self.pages[i]
        return None

    def motif_state(self, t: float):
        """Where the eyes are at time t and how open they are.

        Returns:
            (spot, openness): spot is (x, y) or None when hidden; openness is
            0..1 (eyes open up when they reappear, close when they leave).
        """
        i = bisect.bisect_right(self.motif_key_times, t) - 1
        k_t, spot = self.motif_keys[i]
        prev = self.motif_keys[i - 1][1] if i > 0 else spot
        dt = t - k_t
        if spot is None:
            if prev is not None and dt < 0.1:
                return prev, 1 - dt / 0.1
            return None, 0.0
        if prev is None:
            return spot, min(1.0, dt / 0.15)
        if prev == spot or dt >= MOTIF_MOVE:
            return spot, 1.0
        e = smoothstep(dt / MOTIF_MOVE)
        return (prev[0] + (spot[0] - prev[0]) * e, prev[1] + (spot[1] - prev[1]) * e), 1.0

    def blink(self, t: float) -> float:
        """Eye height factor from the blink schedule (1 = not blinking)."""
        i = bisect.bisect_right(self.blinks, t) - 1
        if i < 0 or t - self.blinks[i] >= BLINK[-1][0]:
            return 1.0
        return interp(BLINK, t - self.blinks[i])

    def energy(self, t: float) -> float:
        """How "loud" this moment looks: each sung word adds a spike that fades
        over ~0.35 s; with a bpm, every beat adds one too.
        Returns: a float, 0 when quiet, capped at 1.5."""
        e = 0.0
        j = bisect.bisect_right(self.onsets, t) - 1
        while j >= 0 and t - self.onsets[j] < 1.2:
            e += math.exp(-(t - self.onsets[j]) / 0.35)
            j -= 1
        if self.song.bpm:
            beat = 60.0 / self.song.bpm
            e += 0.6 * math.exp(-(((t - self.song.beat0) % beat) / 0.12))
        return min(1.5, e)

    def squash(self, t: float) -> float:
        """Beat bounce 0..1: a sharp hit on each beat (or each word without a bpm)."""
        if self.song.bpm:
            beat = 60.0 / self.song.bpm
            return (1 - ((t - self.song.beat0) / beat) % 1.0) ** 6
        j = bisect.bisect_right(self.onsets, t) - 1
        if j < 0 or t - self.onsets[j] > 0.4:
            return 0.0
        return math.exp(-(t - self.onsets[j]) / 0.07)

    def idle_gaze(self, t: float) -> tuple[float, float]:
        """Eye offset when there's no word to look at: little glances around."""
        i = bisect.bisect_right(self.glance_times, t) - 1
        t1, x1, y1 = self.glances[max(0, i)]
        _, x0, y0 = self.glances[max(0, i - 1)]
        e = smoothstep((t - t1) / 0.15)
        return x0 + (x1 - x0) * e, y0 + (y1 - y0) * e

    def is_happy(self, t: float) -> bool:
        return any(a <= t < b for a, b in self.happy_windows)

    def flash_on(self, t: float) -> bool:
        i = bisect.bisect_right(self.flashes, t) - 1
        return i >= 0 and t - self.flashes[i] < FLASH

    # -- drawing a page ------------------------------------------------------

    def draw_slide(self, layer: Image.Image, page: Page, t: float):
        """Draw a sliding line: solid up to the karaoke fill edge, hollow after.

        Returns:
            the screen point the eyes should look at (the fill edge).
        """
        fx = interp(page.fill_keys, t)
        width = page.strip.width

        def target(fill_x):            # scroll so the fill edge sits around x = 54
            if width <= W - 6:
                return (W - width) // 2                   # short line: just centre it
            return clamp(54 - fill_x, W - 4 - width, 4)

        if t < page.start and page.lead > 0:             # sliding in from the right
            p = clamp((t - page.enter) / page.lead)
            xoff = round(W + (target(interp(page.fill_keys, page.start)) - W) * ease_out(p))
        else:
            xoff = round(target(fx))
        fxi, h, y = int(round(fx)), page.strip.height, page.strip_y
        if fxi < width:
            layer.paste(1, (xoff + fxi, y), page.strip_outline.crop((fxi, 0, width, h)))
        if fxi > 0:
            layer.paste(1, (xoff, y), page.strip.crop((0, 0, fxi, h)))
        return xoff + fx, y + h / 2

    def draw_page(self, layer: Image.Image, page: Page, t: float):
        """Draw the words of `page` that have appeared by time t.

        Args:
            layer: empty mode "1" image to draw on.
            page: the active Page.
            t: song time.
        Returns:
            (look_at, shake): look_at is the (x, y) point the eyes should look
            at, or None; shake is the (dx, dy) screen-shake offset in pixels.
        """
        if page.kind == "slide":
            return self.draw_slide(layer, page, t), (0, 0)
        n = bisect.bisect_right(page.item_times, t)       # how many words are out
        if n == 0:
            return None, (0, 0)
        shake, cursor = (0, 0), None
        for it in page.items[:n]:
            age = t - it.t
            if page.kind == "stack":
                if age >= POP:
                    layer.paste(1, (it.x, it.y), it.img)
                else:                                     # drop in from 3 px up + wipe left to right
                    p = age / POP
                    w = max(1, math.ceil(it.img.width * ease_out(p)))
                    dy = round(-3 * (1 - ease_out_back(p)))
                    layer.paste(1, (it.x, it.y + dy), it.img.crop((0, 0, w, it.img.height)))
            elif page.kind == "type":
                k = len(it.text) if age >= it.dur else max(1, math.ceil(len(it.text) * age / it.dur))
                w = it.img.width if k == len(it.text) else max(1, pf.text_width(it.text[:k]))
                layer.paste(1, (it.x, it.y), it.img.crop((0, 0, w, it.img.height)))
                cursor = (it.x + w + 1, it.y)
            else:                                         # slam
                if age < SLAM_POP:
                    s = 1.8 - 0.8 * ease_out(age / SLAM_POP)
                    big = it.img.resize((max(1, round(it.img.width * s)),
                                         max(1, round(it.img.height * s))), Image.NEAREST)
                    cx, cy = it.center
                    layer.paste(1, (round(cx - big.width / 2), round(cy - big.height / 2)), big)
                else:
                    layer.paste(1, (it.x, it.y), it.img)
                if age < SHAKE:
                    amp = 3 * (1 - age / SHAKE)
                    rng = random.Random(int(t * FPS))
                    shake = (round(rng.uniform(-amp, amp)), round(rng.uniform(-amp, amp)))
        if cursor and t < page.exit_start:                # type: solid while typing, then blinks
            done = t - page.items[-1].t > page.items[-1].dur
            if not done or int(t * 5) % 2 == 0:
                layer.paste(1, (cursor[0], cursor[1], cursor[0] + 2, cursor[1] + pf.HEIGHT))
            return cursor, shake
        cur = page.items[n - 1]                           # eyes glide toward the newest word
        prev = page.items[n - 2] if n > 1 else cur
        e = smoothstep((t - cur.t) / 0.15)
        (x0, y0), (x1, y1) = prev.center, cur.center
        return (x0 + (x1 - x0) * e, y0 + (y1 - y0) * e), shake

    # -- the whole frame -----------------------------------------------------

    def draw_motif(self, img: Image.Image, t: float, page: Page | None, look_at, playing: bool) -> None:
        """Draw the eyes (or clock) and the ripple lines.

        Args:
            img: the frame being built.
            t: song time (or screen time on the ready screen).
            page: the active Page or None.
            look_at: (x, y) for the eyes to look at, or None to glance around.
            playing: False on the ready screen (no beat bounce, no energy).
        Returns:
            nothing.
        """
        if self.motif == "none":
            return
        spot, openness = self.motif_state(t) if playing else (IDLE_SPOT, 1.0)
        if spot is None:
            return
        mx, my = spot
        energy = self.energy(t) if playing else 0.0
        if self.motif == "clock":
            draw_clock(img, mx, my, t, openness, energy, self.song.bpm)
        else:
            if look_at is not None:
                dx = clamp(round((look_at[0] - mx) / 12), -GAZE_X, GAZE_X)
                dy = clamp(round((look_at[1] - my) / 10), -GAZE_Y, GAZE_Y)
            else:
                dx, dy = self.idle_gaze(t)
            squash = self.squash(t) if playing else 0.0
            draw_eyes(img, mx + round(dx), my + round(dy) + round(squash),
                      openness * self.blink(t), squash, playing and self.is_happy(t))
        gap = 10 if page is not None and page.kind == "slide" else 13   # slide: tuck it above the letters
        draw_ripple(img, mx, my + gap, page.ripple_rows if page else 3, t, energy)

    def draw_hud(self, img: Image.Image, t: float, ui_t: float, playing: bool, msg: str | None) -> None:
        """Draw the yellow band: note + title (or a message), equalizer, progress.

        Args:
            img: the frame being built (rows 0-15 are already blank).
            t: song time (progress bar, equalizer energy).
            ui_t: screen time (scrolls the title even while paused).
            playing: False = flat equalizer, empty progress bar.
            msg: short text shown instead of the title (e.g. "SYNC +0.2"), or None.
        Returns:
            nothing.
        """
        pf.draw_text(img, 0, 1, "♪")
        text_img = pf.render_text(msg) if msg else self.title_img
        area = Image.new("1", (92, pf.HEIGHT), 0)
        if text_img.width <= area.width:
            area.paste(text_img, (0, 0))
        else:                                    # marquee: two copies, 24 px apart, 18 px/s
            loop = text_img.width + 24
            off = int(ui_t * 18) % loop
            area.paste(text_img, (-off, 0))
            area.paste(text_img, (loop - off, 0))
        img.paste(area, (7, 1))
        energy = self.energy(t) if playing else 0.0
        for i in range(6):                       # equalizer: 6 bars, x 104-126, bottom on row 9
            level = energy * (0.55 + 0.45 * math.sin(ui_t * (5.0 + 1.7 * i) + i * 1.3))
            bar = 1 + int(clamp(level) * 8)
            x = 104 + 4 * i
            img.paste(1, (x, 10 - bar, x + 3, 10))
        for x in range(0, W, 2):                 # progress: dotted track on row 13...
            img.putpixel((x, 13), 1)
        if playing:                              # ...and a 2 px fill on rows 12-13
            fill = int(W * clamp(t / self.length))
            if fill:
                img.paste(1, (0, 12, fill, 14))

    def frame(self, t: float, ui_t: float | None = None, state: str = "play",
              invert: bool = False, msg: str | None = None) -> Image.Image:
        """Draw the whole screen for song time t.

        Args:
            t: song time in seconds.
            ui_t: screen time for things that move even when paused (title
                scroll, ready-screen blinks). Defaults to t.
            state: "play" (normal) or "ready" (waiting for SPACE).
            invert: swap lit and dark pixels for the whole screen.
            msg: text to show in the yellow band instead of the title.
        Returns:
            a 128 x 64 mode "1" PIL image.
        """
        ui_t = t if ui_t is None else ui_t
        img = Image.new("1", (W, H), 0)
        if state == "play":
            page = self.active_page(t)
            look_at, shake = None, (0, 0)
            if page is not None:
                layer = Image.new("1", (W, H), 0)
                look_at, shake = self.draw_page(layer, page, t)
                if t >= page.exit_start and page.exit_end > page.exit_start:
                    p = (t - page.exit_start) / (page.exit_end - page.exit_start)
                    if page.exit == "glitch":
                        layer = glitch_exit(layer, p, t, page.motif or (64, 40))
                    else:
                        layer = drop_exit(layer, p)
                img.paste(layer, shake)
            self.draw_motif(img, t, page, look_at, playing=True)
        else:
            self.draw_motif(img, ui_t, None, None, playing=False)
            if int(ui_t * 2) % 2 == 0:
                label = "PRESS SPACE"
                pf.draw_text(img, (W - pf.text_width(label)) // 2, 56, label)
        img.paste(0, (0, 0, W, BAND_H))           # nothing but the HUD in the yellow band
        self.draw_hud(img, t, ui_t, state == "play", msg)
        if invert != (state == "play" and self.flash_on(t)):
            # XOR with an all-lit image flips every pixel. (ImageChops.invert
            # treats "1" images as greyscale and would light everything.)
            img = ImageChops.logical_xor(img, Image.new("1", (W, H), 1))
        return img


# ---------------------------------------------------------------------------
# Sending frames to the OLED
# ---------------------------------------------------------------------------

def make_device():
    """Open I2C bus 1 and start the SSD1306 driver (same as oled_face.py).

    luma is imported here instead of at the top, so --preview works on a
    laptop that doesn't have luma installed.
    Returns:
        the luma ssd1306 device (has .command(), .data(), .clear()).
    """
    from luma.core.interface.serial import i2c
    from luma.oled.device import ssd1306
    return ssd1306(i2c(port=I2C_PORT, address=I2C_ADDRESS), width=128, height=64)


class KeyReader:
    """Read single key presses without waiting for Enter, without blocking
    (same as oled_face.py).

    Use it as `with KeyReader() as keys:`. Entering puts the terminal in
    "cbreak" mode (each key arrives right away, Ctrl+C still works); leaving
    the block puts the terminal back the way it was, even after an error.
    If stdin isn't a terminal (e.g. running over a pipe), keys are disabled.
    """

    def __enter__(self):
        self.enabled = sys.stdin.isatty()
        if self.enabled:
            self.fd = sys.stdin.fileno()
            self.saved = termios.tcgetattr(self.fd)   # remember the old settings
            tty.setcbreak(self.fd)
        return self

    def __exit__(self, *exc):
        if self.enabled:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)
        return False

    def get(self):
        """Return one waiting key as a 1-character string, or None right away.

        select.select([stdin], [], [], 0) asks "is there input ready?" with a
        timeout of 0 seconds, so it never waits.
        """
        if not self.enabled:
            return None
        ready, _, _ = select.select([sys.stdin], [], [], 0)
        return sys.stdin.read(1) if ready else None


ROTATE_270 = getattr(Image, "Transpose", Image).ROTATE_270


def to_ssd1306(img: Image.Image) -> bytes:
    """Pack a 128 x 64 mode "1" image into the SSD1306's 1024-byte layout.

    The chip stores 8 "pages" of 128 bytes; each byte is one column of 8
    pixels, bit 0 on top. Rotating the image 90 degrees clockwise turns those
    columns into rows, and PIL's tobytes() packs each row 8 pixels per byte
    (first pixel = top bit), so after the rotation byte (x * 8 + 7 - p) is
    exactly column x of page p. The slicing below just puts them in order.
    It's the same result as luma's own conversion, done in C instead of a
    Python loop over 8192 pixels.
    Args:
        img: the frame.
    Returns:
        1024 bytes, page 0 first.
    """
    rotated = img.transpose(ROTATE_270).tobytes()
    return b"".join(rotated[7 - p::8] for p in range(8))


def send(device, img: Image.Image) -> None:
    """Write one frame to the screen (same commands as oled_face.send_frame)."""
    device.command(0x21, 0, 127,    # COLUMNADDR: start 0, end 127
                   0x22, 0, 7)      # PAGEADDR:   start 0, end 7
    device.data(list(to_ssd1306(img)))


# ---------------------------------------------------------------------------
# Playback: song clock and optional audio
# ---------------------------------------------------------------------------

class Clock:
    """A song-time stopwatch that can pause and jump."""

    def __init__(self):
        self.base = 0.0           # song time when it last started / paused
        self.started_at = None    # time.monotonic() when it started, None while paused

    @property
    def running(self) -> bool:
        return self.started_at is not None

    def now(self) -> float:
        """Current song time in seconds."""
        return self.base + (time.monotonic() - self.started_at if self.running else 0.0)

    def play(self) -> None:
        if not self.running:
            self.started_at = time.monotonic()

    def pause(self) -> None:
        if self.running:
            self.base, self.started_at = self.now(), None

    def seek(self, t: float) -> None:
        """Jump to song time t (stays paused or running as it was)."""
        running = self.running
        self.base = max(0.0, t)
        self.started_at = time.monotonic() if running else None


class Audio:
    """Plays an audio file with whichever command-line player is installed.

    There's no pause in these players from the outside, so pausing stops the
    player and playing again restarts it at the right spot (--start).
    """

    PLAYERS = (
        ("mpv", lambda path, t: ["mpv", "--no-video", "--really-quiet", f"--start={t:.2f}", path]),
        ("ffplay", lambda path, t: ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet",
                                    "-ss", f"{t:.2f}", path]),
        ("cvlc", lambda path, t: ["cvlc", "--play-and-exit", "--quiet", f"--start-time={t:.2f}", path]),
    )

    def __init__(self, path: str):
        """Args: path: the audio file. Exits with a message if it's missing or
        no player is installed."""
        if not os.path.exists(path):
            raise SystemExit(f"audio file not found: {path}")
        for name, make_cmd in self.PLAYERS:
            if shutil.which(name):
                self.name, self.make_cmd = name, make_cmd
                break
        else:
            raise SystemExit("no audio player found -- install one with: sudo apt install mpv")
        self.path, self.proc = path, None

    def play(self, t: float) -> None:
        """Start playing from t seconds (stops any earlier playback first)."""
        self.stop()
        self.proc = subprocess.Popen(self.make_cmd(self.path, max(0.0, t)), stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None


KEYS_HELP = """keys:  space play/pause   . lyrics earlier   , lyrics later   [ ] back/ahead 5 s
       r restart   m eyes/clock/none   i invert   h help   q quit"""


class LyricsPlayer:
    """Runs a Show on the OLED: keyboard, song clock, audio, 30 FPS loop."""

    def __init__(self, show: Show, args):
        self.show, self.args = show, args
        self.device = make_device()
        self.audio = Audio(args.audio) if args.audio else None
        self.clock = Clock()
        self.clock.seek(args.start)
        self.sync = 0.0                               # added to the clock: the , and . keys
        self.invert = args.invert
        self.state = "play" if (self.audio or args.no_wait) else "ready"
        self.msg, self.msg_until = None, 0.0
        self.t0 = time.monotonic()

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
        elif key == "m":
            order = ("eyes", "clock", "none")
            self.show.motif = order[(order.index(self.show.motif) + 1) % 3]
            self.say(self.show.motif.upper())
        elif key == "i":
            self.invert = not self.invert
        elif key == "h":
            print(KEYS_HELP)
        return True

    def run(self) -> None:
        """The main loop: keys -> song time -> frame -> screen, ~30 times a second."""
        print(f"{self.show.song.title}: {len(self.show.pages)} pages, {self.show.length:.1f} s")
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
                    if self.state == "play" and t > self.show.length:   # song over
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
                    img = self.show.frame(t, now - self.t0, self.state, self.invert, msg)
                    b = time.perf_counter()
                    send(self.device, img)
                    c = time.perf_counter()
                    render_ms += (b - a) * 1000
                    send_ms += (c - b) * 1000
                    frames += 1
                    if self.args.stats and now - last_report >= 5:
                        print(f"render {render_ms / frames:.1f} ms  send {send_ms / frames:.1f} ms  "
                              f"({frames / (now - last_report):.1f} FPS)")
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
# --preview: render to a video file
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


def render_preview(show: Show, path: str, fps: int | None, invert: bool, start: float) -> None:
    """Render the song to an .mp4 (needs ffmpeg) or .gif, without any OLED.

    Args:
        show: the Show.
        path: output file; the extension picks the format.
        fps: frames per second (default 30 for .mp4, 15 for .gif).
        invert: render the inverted look.
        start: start this many seconds in.
    Returns:
        nothing (prints where it saved).
    """
    gif = path.lower().endswith(".gif")
    fps = fps or (15 if gif else 30)
    scale = 4
    n = int((show.length - start) * fps)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    frames = (colorize(show.frame(start + i / fps, invert=invert), scale) for i in range(n))
    if gif:
        first = next(frames)
        first.save(path, save_all=True, append_images=list(frames), duration=round(1000 / fps), loop=0)
    else:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise SystemExit("ffmpeg not found -- install it (sudo apt install ffmpeg) or use a .gif path")
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-s", f"{W * scale}x{H * scale}", "-r", str(fps), "-i", "-",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", path]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        for f in frames:
            proc.stdin.write(f.tobytes())
        proc.stdin.close()
        proc.wait()
    print(f"saved {path} ({n} frames, {show.length - start:.1f} s)")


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
    ap.add_argument("--audio", help="also play this audio file (uses mpv, ffplay or cvlc)")
    ap.add_argument("--preview", metavar="OUT", help="render an .mp4 or .gif instead of using the OLED")
    ap.add_argument("--fps", type=int, help="preview frame rate (default 30 for .mp4, 15 for .gif)")
    ap.add_argument("--tap", metavar="TXT", help="make an .lrc by tapping SPACE at each line of TXT")
    ap.add_argument("--out", help="where --tap saves the .lrc (default: next to the .txt)")
    ap.add_argument("--title", help="song title (overrides [ti:])")
    ap.add_argument("--artist", help="artist (overrides [ar:])")
    ap.add_argument("--bpm", type=float, help="tempo for the beat bounce (overrides [bpm:])")
    ap.add_argument("--motif", choices=("eyes", "clock", "none"), default="eyes",
                    help="what sits between the lyric columns (default: eyes)")
    ap.add_argument("--invert", action="store_true", help="lit background, dark letters")
    ap.add_argument("--loop", action="store_true", help="start over when the song ends")
    ap.add_argument("--start", type=float, default=0.0, help="start this many seconds in")
    ap.add_argument("--no-wait", action="store_true", help="start right away instead of waiting for SPACE")
    ap.add_argument("--stats", action="store_true", help="print render/send times every 5 s")
    args = ap.parse_args(argv)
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
    if args.tap:
        run_tap(args)
        return
    show = Show(load_song(args.lrc, args), motif=args.motif)
    if args.preview:
        render_preview(show, args.preview, args.fps, args.invert, args.start)
        return
    LyricsPlayer(show, args).run()


if __name__ == "__main__":
    main()