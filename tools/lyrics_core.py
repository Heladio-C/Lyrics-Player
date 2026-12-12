"""
lyrics_core.py -- the shared parts of the Desk Buddy lyrics player.

The player is split into three files:
    lyrics_core.py   (this file) everything the styles and the app share
    lyric_styles.py  the looks: kinetic, arcade, terminal, vhs, synthwave, ...
    oled_lyrics.py   the program you run: command line, keys, preview, tap mode

What's in here:
    * screen constants and small math helpers
    * fonts: the bundled fonts and the pixel font, drawn as 1-bit images
    * reading .lrc files into Song / Line / Word objects
    * effects several styles use: dither fades, pixel dissolve, knockout
      outlines, dot-matrix LEDs, 3D block letters, pixel italics
    * paging: splitting a lyric line into screens that fit
    * the Style base class: beat/energy, flashes, the yellow-band HUD and
      frame(), which builds one whole screen for a moment of the song
    * talking to the OLED (make_device, send) and the keyboard (KeyReader),
      the song Clock and Audio playback

A style only has to say how to draw the blue area at time t (stage()), and
optionally its own yellow band (hud()) and waiting screen (ready()).
Everything on screen is a function of the song time t, so pausing, seeking,
switching styles and the preview video all just ask for a different t.
"""

from __future__ import annotations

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

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, ".."))
sys.path.insert(0, HERE)            # so "import pixelfont" works from any folder
import pixelfont as pf  # noqa: E402

DEMO_SONG = os.path.join(REPO, "songs", "demo.lrc")

# ---------------------------------------------------------------------------
# Screen, timing
# ---------------------------------------------------------------------------
W, H = 128, 64
I2C_PORT, I2C_ADDRESS = 1, 0x3C   # Pi I2C bus 1 (GPIO 2/3), the OLED's address
BAND_H = 16           # rows 0-15 are yellow on this panel: HUD only
STAGE_TOP = 17        # first blue row the styles normally draw on (row 16 sits on the colour seam)
FPS = 30              # frames per second we aim for (one frame takes ~24 ms to send)

FLASH = 0.07          # "!" inverts the screen this long (~2 frames)
EXIT = 0.35           # default exit animation length
MIN_SHOW = 0.25       # the last word stays up at least this long before the exit starts
LINGER = 4.0          # if nothing comes next, lyrics leave this long after the last word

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


def ease_in(p: float) -> float:
    """Slow start, fast finish (p and the result go from 0 to 1)."""
    return p * p * p


def lerp(a: float, b: float, p: float) -> float:
    """The point a fraction p of the way from a to b (p=0 -> a, p=1 -> b)."""
    return a + (b - a) * p


def hash01(*parts) -> float:
    """A repeatable "random" number in [0, 1) made from the given numbers.

    Same inputs -> same output, so effects that use it (flicker, noise) look
    the same every time you play or preview the song.
    """
    h = 2166136261
    for p in parts:
        h = ((h ^ (int(p) & 0xFFFFFFFF)) * 16777619) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * 1274126177) & 0xFFFFFFFF
    return (h ^ (h >> 16)) / 4294967296.0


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
# Fonts
# ---------------------------------------------------------------------------
# The big display font (Anton) used by the kinetic style. Its functions stay
# exactly as they were, so the kinetic style looks the same as before.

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


# Other fonts the styles use, by short name. Each name lists files to try in
# order: bundled files (in assets/fonts) first, then fonts that come with
# Raspberry Pi OS, so a style still works if a bundled file is missing.
FONT_DIR = os.path.join(REPO, "assets", "fonts")
_DEJAVU = "/usr/share/fonts/truetype/dejavu/"
FONTS = {
    "inter-black": ("InterDisplay-Black.otf", _DEJAVU + "DejaVuSans-Bold.ttf"),
    "inter-black-italic": ("InterDisplay-BlackItalic.otf", _DEJAVU + "DejaVuSans-BoldOblique.ttf"),
    "crimson": ("CrimsonText-BoldItalic.ttf", _DEJAVU + "DejaVuSerif-BoldItalic.ttf"),
    "chorus": ("texgyrechorus-mediumitalic.otf", _DEJAVU + "DejaVuSerif-Italic.ttf"),
}


@lru_cache(maxsize=None)
def load_font(name: str, size: int):
    """Load font `name` (a key of FONTS) at `size` pixels (cached).

    Args:
        name: e.g. "crimson".
        size: font size in pixels.
    Returns:
        a PIL ImageFont, or None if no file for it exists (callers then fall
        back to the pixel font).
    """
    for path in FONTS[name]:
        path = path if os.path.isabs(path) else os.path.join(FONT_DIR, path)
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return None


@lru_cache(maxsize=None)
def ttf_metrics(name: str, size: int, stroke: int = 0) -> tuple[int, int]:
    """Where a line of text sits in font `name`, so words share one baseline.

    Args:
        name, size: the font.
        stroke: outline thickness the text will be drawn with.
    Returns:
        (top, height): `top` is how far below the drawing origin the tallest
        letters start; `height` fits tall letters down to the bottom of g/j/p/y,
        plus 1 px of padding above and below.
    """
    font = load_font(name, size)
    if font is None:
        return 0, pf.HEIGHT * _fallback_scale(size)
    top = font.getbbox("Hdfhklbt'", stroke_width=stroke)[1]
    bottom = font.getbbox("gjpqy,Q", stroke_width=stroke)[3]
    return top, bottom - top + 2


def ttf_length(text: str, name: str, size: int) -> float:
    """How far the pen moves when writing `text` in font `name` (pixels)."""
    font = load_font(name, size)
    if font is None:
        return pf.text_width(text, True, _fallback_scale(size))
    return font.getlength(text)


@lru_cache(maxsize=4096)
def render_ttf(text: str, name: str, size: int, stroke: int = 0) -> tuple[Image.Image, int]:
    """Draw `text` in font `name` on its own mode "1" image (cached).

    Italic and script letters stick out past where the pen stops (and
    sometimes before where it starts), so the image is made wide enough for
    the ink, and you're told where the pen started inside it.
    Args:
        text: the word or line.
        name, size: the font.
        stroke: outline thickness (0 = none); makes letters bolder.
    Returns:
        (img, x0): x0 is the x inside img where the pen started. To put a word
        whose pen position is px on screen, paste img at px - x0. All words of
        the same font and size line up on one baseline.
    """
    font = load_font(name, size)
    if font is None:
        return pf.render_text(text, True, _fallback_scale(size)), 0
    top, height = ttf_metrics(name, size, stroke)
    left, _, right, _ = font.getbbox(text, stroke_width=stroke)
    x0 = 1 - min(0, left)
    width = max(int(math.ceil(font.getlength(text))) + stroke, right) + x0 + 1
    img = Image.new("1", (max(1, width), height), 0)
    d = ImageDraw.Draw(img)
    d.fontmode = "1"                                  # pixels on or off, no grey
    d.text((x0, 1 - top), text, font=font, fill=1, stroke_width=stroke, stroke_fill=1)
    return img, x0


def trim(img: Image.Image) -> Image.Image:
    """Crop away empty columns on the left and right (keeps the height)."""
    box = img.getbbox()
    return img if box is None else img.crop((box[0], 0, box[2], img.height))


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
# Effects shared by several styles
# ---------------------------------------------------------------------------
# All of them take and return mode "1" images (1 bit per pixel).

ALL_ON = Image.new("1", (W, H), 1)

_BAYER = ((0, 8, 2, 10), (12, 4, 14, 6), (3, 11, 1, 9), (15, 7, 13, 5))


@lru_cache(maxsize=None)
def bayer_mask(level: int) -> Image.Image:
    """A screen-sized mask with level/16 of its pixels lit, spread evenly.

    This is "ordered dithering": a 4x4 pattern of thresholds tiled over the
    screen. Keeping only the text pixels under the mask makes text look
    half-bright on a screen that can only do on/off, which is how the fades
    work.
    Args:
        level: 0 (nothing lit) to 16 (everything lit).
    Returns:
        a 128 x 64 mode "1" image.
    """
    level = max(0, min(16, level))
    img = Image.new("1", (W, H), 0)
    px = img.load()
    for y in range(H):
        row = _BAYER[y % 4]
        for x in range(W):
            if row[x % 4] < level:
                px[x, y] = 1
    return img


def fade(layer: Image.Image, p: float) -> Image.Image:
    """Return `layer` at brightness p (0..1) using the dither pattern."""
    level = round(clamp(p) * 16)
    if level >= 16:
        return layer
    return ImageChops.logical_and(layer, bayer_mask(level))


def paste_faded(img: Image.Image, x: int, y: int, src: Image.Image, p: float) -> None:
    """Light the pixels of `src` on `img` at (x, y), at brightness p (0..1).

    The dither pattern stays fixed to the screen (not to the word), so a word
    that moves while fading doesn't shimmer.
    """
    level = round(clamp(p) * 16)
    if level <= 0:
        return
    if level < 16:
        mask = bayer_mask(level).crop((x, y, x + src.width, y + src.height))
        src = ImageChops.logical_and(src, mask)
    img.paste(1, (x, y), src)


@lru_cache(maxsize=None)
def _block_noise(block: int) -> Image.Image:
    """Random grey levels, one per block x block square (fixed seed)."""
    rng = random.Random(5 + block)
    small = Image.new("L", (W // block + 1, H // block + 1))
    small.putdata([rng.randrange(256) for _ in range(small.width * small.height)])
    return small


@lru_cache(maxsize=None)
def dissolve_mask(level: int, block: int = 2) -> Image.Image:
    """Mask for the pixel dissolve: level/16 of the blocks are gone (dark).

    Args:
        level: 0 (keep everything) to 16 (everything gone).
        block: size of the squares that vanish together.
    Returns:
        a 128 x 64 mode "1" image, lit = keep.
    """
    thr = max(0, min(16, level)) * 16
    small = _block_noise(block).point(lambda v: 255 if v >= thr else 0)
    big = small.resize((small.width * block, small.height * block), Image.NEAREST)
    return big.crop((0, 0, W, H)).point(lambda v: 255 if v > 127 else 0, "1")


def dissolve(layer: Image.Image, p: float, block: int = 2) -> Image.Image:
    """Retro "pixel dissolve": random squares of `layer` vanish as p goes 0 -> 1."""
    return ImageChops.logical_and(layer, dissolve_mask(round(clamp(p) * 16), block))


def dilate(img: Image.Image, r: int = 1) -> Image.Image:
    """Grow every lit shape by r pixels in all directions.

    Returns an image 2r pixels bigger each way (paste it at x - r, y - r).
    Used to cut a black "knockout" border around text, so letters stay
    readable on top of busy backgrounds (stars, grids, noise).
    """
    if r <= 0:
        return img
    pad = Image.new("L", (img.width + 2 * r, img.height + 2 * r), 0)
    pad.paste(img.convert("L"), (r, r))
    grown = pad.filter(ImageFilter.MaxFilter(2 * r + 1))
    return grown.point(lambda v: 255 if v > 127 else 0, "1")


def paste_knockout(img: Image.Image, layer: Image.Image, r: int = 1) -> None:
    """Put a full-screen text `layer` on `img` with an r-pixel black border.

    First everything near the text is turned off (so the background doesn't
    touch the letters), then the text is lit.
    """
    img.paste(0, (-r, -r), dilate(layer, r))
    img.paste(1, (0, 0), layer)


@lru_cache(maxsize=None)
def _dot_grid(width: int, height: int, scale: int, dot: int) -> Image.Image:
    """A pattern of dot x dot squares, one in the top-left of every scale x scale cell."""
    cell = Image.new("1", (scale, scale), 0)
    cell.paste(1, (0, 0, dot, dot))
    grid = Image.new("1", (width, height), 0)
    for y in range(0, height, scale):
        for x in range(0, width, scale):
            grid.paste(cell, (x, y))
    return grid


def dot_matrix(img: Image.Image, scale: int = 3, dot: int = 2) -> Image.Image:
    """Blow `img` up `scale` times and draw every pixel as a separate LED dot.

    Args:
        img: small mode "1" text image (e.g. from pixelfont).
        scale: cell size (3 -> each pixel becomes a 3 x 3 cell).
        dot: lit square per cell (2 -> a 2 x 2 LED with a 1 px gap around it;
            1 -> a tiny "dim" LED).
    Returns:
        the dotted image, scale times bigger.
    """
    big = img.resize((img.width * scale, img.height * scale), Image.NEAREST)
    return ImageChops.logical_and(big, _dot_grid(big.width, big.height, scale, dot))


def extrude(img: Image.Image, depth: int = 2) -> Image.Image:
    """Retro "3D block" letters: the letters, a 1 px gap, then a solid side
    sticking out down-right behind them (like old arcade title screens).

    Returns an image depth + 2 pixels bigger each way.
    """
    w, h = img.width + depth + 2, img.height + depth + 2
    face = Image.new("1", (w, h), 0)
    face.paste(img, (1, 1))
    side = Image.new("1", (w, h), 0)
    for k in range(1, depth + 1):
        side.paste(1, (1 + k, 1 + k), img)
    gap = dilate(face, 1).crop((1, 1, w + 1, h + 1))      # face grown by 1 px, same size
    side = ImageChops.logical_and(side, invert1(gap))       # keep the side only outside that
    return ImageChops.logical_or(face, side)


def invert1(img: Image.Image) -> Image.Image:
    """Flip every pixel of a mode "1" image (lit <-> dark)."""
    return ImageChops.logical_xor(img, Image.new("1", img.size, 1))


def shear(img: Image.Image, slant: float = 0.3) -> Image.Image:
    """Pixel italics: shift each row right by slant x (rows from the bottom)."""
    extra = int(img.height * slant) + 1
    out = Image.new("1", (img.width + extra, img.height), 0)
    for y in range(img.height):
        out.paste(img.crop((0, y, img.width, y + 1)), (int((img.height - 1 - y) * slant), y))
    return out


# ---------------------------------------------------------------------------
# Paging: lyric lines -> screens that fit
# ---------------------------------------------------------------------------

@dataclass
class Slot:
    """One word placed on a paged screen."""
    word: Word
    x: int
    y: int
    img: Image.Image

    @property
    def t(self) -> float:
        return self.word.t

    @property
    def center(self) -> tuple[float, float]:
        return self.x + self.img.width / 2, self.y + self.img.height / 2


@dataclass
class Screen:
    """A group of words shown together. A long line becomes several screens."""
    line: Line
    slots: list
    big: bool = False             # an emphasised line ({slam} or "!")
    start: float = 0.0            # first word time
    last: float = 0.0             # last word time
    exit_start: float = 0.0
    end: float = 0.0              # gone at this time
    last_of_line: bool = True


def wrap_rows(imgs, max_w: int, gap: int) -> list:
    """Split word images into rows no wider than max_w.

    Args:
        imgs: list of word images, in order.
        max_w: row width limit in pixels.
        gap: pixels between two words on a row.
    Returns:
        a list of rows, each a list of indexes into imgs.
    """
    rows, cur, cur_w = [], [], 0
    for i, im in enumerate(imgs):
        need = im.width if not cur else cur_w + gap + im.width
        if cur and need > max_w:
            rows.append(cur)
            cur, cur_w = [i], im.width
        else:
            cur.append(i)
            cur_w = need
    if cur:
        rows.append(cur)
    return rows


def layout_center(imgs, row_ys, gap: int, max_w: int = W - 4):
    """Centre word images in rows, or say they don't fit.

    Args:
        imgs: list of word images.
        row_ys: the y (top) of each available row, e.g. (21, 39).
        gap: pixels between words.
        max_w: row width limit.
    Returns:
        a list of (x, y) per image, or None if it needs more rows than
        row_ys has. Fewer rows than available are centred vertically
        (one row out of two sits halfway between them).
    """
    rows = wrap_rows(imgs, max_w, gap)
    if len(rows) > len(row_ys):
        return None
    pitch = row_ys[1] - row_ys[0] if len(row_ys) > 1 else 0
    top = row_ys[0] + (len(row_ys) - len(rows)) * pitch / 2
    pos = [None] * len(imgs)
    for r, row in enumerate(rows):
        row_w = sum(imgs[i].width for i in row) + gap * (len(row) - 1)
        x = (W - row_w) // 2
        for i in row:
            pos[i] = (x, round(top + r * pitch))
            x += imgs[i].width + gap
    return pos


def paginate(n: int, fits) -> list:
    """Split word numbers 0..n-1 into runs that each fit on one screen.

    Args:
        n: number of words.
        fits: function(list of word numbers) -> True if they fit together.
    Returns:
        a list of runs (lists of word numbers). A word that doesn't fit even
        on its own still gets a run of its own.
    """
    runs, cur = [], []
    for i in range(n):
        if cur and not fits(cur + [i]):
            runs.append(cur)
            cur = [i]
        else:
            cur = cur + [i]
    if cur:
        runs.append(cur)
    return runs


def schedule_screens(screens, exit_dur: float = EXIT, min_show: float = MIN_SHOW,
                     linger: float = LINGER) -> None:
    """Decide when each screen leaves (changes the screens in place).

    A screen ends when the next one starts, or `linger` seconds after its
    last word, or where an empty .lrc line ends its line. Its exit animation
    plays in the last `exit_dur` seconds, but never before the last word has
    been up for `min_show` (back-to-back screens just cut).
    """
    for i, s in enumerate(screens):
        nxt = screens[i + 1].start if i + 1 < len(screens) else math.inf
        end = min(nxt, s.last + linger)
        if s.last_of_line and s.line.end is not None and s.line.end > s.last:
            end = min(end, s.line.end)
        s.end = end
        s.exit_start = max(end - exit_dur, min(end, s.last + min_show))
        if s.end - s.exit_start < 0.06:
            s.exit_start = s.end


def soften_case(text: str) -> str:
    """Lowercase a word for the script/poem looks, keeping "I", "I'm", "I'll"...

    Script and serif-italic lyrics look best in lowercase; shouting capitals
    are hard to read in a calligraphy font.
    """
    low = text.lower()
    if low == "i" or low.startswith(("i'", "i’")):
        return "I" + low[1:]
    return low


# ---------------------------------------------------------------------------
# The Style base class
# ---------------------------------------------------------------------------

class Style:
    """What every look has in common. Subclasses draw the blue area.

    Class attributes a style sets:
        name    short id used on the command line (--style arcade)
        label   name shown on screen when you switch to it
        blurb   one-line description for --list-styles
        motifs  for styles with a choice of centrepiece ("m" key cycles them)
    """
    name = "base"
    label = "BASE"
    blurb = ""
    motifs: tuple = ()

    def __init__(self, song: Song):
        """Precompute what all styles need.

        Args:
            song: the parsed Song.
        """
        self.song = song
        self.onsets = sorted(w.t for line in song.lines for w in line.words)
        self.flashes = sorted(line.words[0].t for line in song.lines if line.flash)
        end = 0.0
        if song.lines:                            # the song ends where the last line does
            ln = song.lines[-1]
            end = ln.end if (ln.end and ln.end > ln.words[-1].t) else ln.words[-1].t + LINGER
        self.length = max(song.length or 0.0, end + 1.0)
        name = song.title or "DESK BUDDY"
        self.title_img = pf.render_text(f"{name} - {song.artist}" if song.artist else name)

    # -- timing helpers ---------------------------------------------------------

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

    def flash_on(self, t: float) -> bool:
        i = bisect.bisect_right(self.flashes, t) - 1
        return i >= 0 and t - self.flashes[i] < FLASH

    def beats(self, t: float) -> float:
        """How many beats since the song's beat0 (a float; 1.5 = halfway
        through the second beat). Without a bpm it counts 1.2 "beats" a second,
        so beat-driven backgrounds still move."""
        if self.song.bpm:
            return (t - self.song.beat0) * self.song.bpm / 60.0
        return t * 1.2

    def line_index(self, t: float) -> int:
        """Index of the last line that has started by time t (-1 before the first)."""
        starts = getattr(self, "_line_starts", None)
        if starts is None:
            starts = self._line_starts = [ln.words[0].t for ln in self.song.lines]
        return bisect.bisect_right(starts, t) - 1

    # -- paged screens (used by several styles) --------------------------------

    def build_screens(self, word_img, row_ys, gap, big_word_img=None, big_row_ys=None,
                      exit_dur: float = EXIT, max_w: int = W - 4):
        """Turn every lyric line into one or more centred screens.

        Args:
            word_img: function(word text) -> image, for normal lines.
            row_ys: tops of the text rows for normal lines, e.g. (21, 39).
            gap: pixels between words.
            big_word_img, big_row_ys: the same for emphasised lines ({slam} or
                "!"); default: same as normal.
            exit_dur: length of the style's exit animation.
            max_w: row width limit.
        Returns:
            a list of Screens, scheduled, in time order. Also sets
            self._screen_starts for screen_at().
        """
        screens = []
        for line in self.song.lines:
            big = line.mode == "slam" or line.flash
            make = big_word_img if (big and big_word_img) else word_img
            ys = big_row_ys if (big and big_row_ys) else row_ys
            imgs = [make(w.text) for w in line.words]
            runs = paginate(len(imgs), lambda idx: layout_center(
                [imgs[i] for i in idx], ys, gap, max_w) is not None)
            for k, run in enumerate(runs):
                pos = layout_center([imgs[i] for i in run], ys, gap, max_w)
                if pos is None:                       # one word too wide: centre it anyway
                    pos = [((W - imgs[run[0]].width) // 2, ys[(len(ys) - 1) // 2])]
                slots = [Slot(line.words[i], x, y, imgs[i]) for i, (x, y) in zip(run, pos)]
                screens.append(Screen(line, slots, big, slots[0].t, slots[-1].t,
                                      last_of_line=(k == len(runs) - 1)))
        schedule_screens(screens, exit_dur)
        self._screen_starts = [s.start for s in screens]
        return screens

    def screen_at(self, t: float) -> Screen | None:
        """The screen up at time t (from self.screens), or None."""
        i = bisect.bisect_right(self._screen_starts, t) - 1
        if i >= 0 and t < self.screens[i].end:
            return self.screens[i]
        return None

    # -- drawing hooks (override these) ------------------------------------------

    def stage(self, img: Image.Image, t: float) -> None:
        """Draw the blue area (rows 16-63) for song time t."""

    def ready(self, img: Image.Image, ui_t: float) -> None:
        """Draw the waiting screen (before SPACE): the style's name and a prompt."""
        w = pf.text_width(self.label, True, 2)
        pf.draw_text(img, (W - w) // 2, 26, self.label, bold=True, scale=2)
        blink_prompt(img, ui_t)

    def hud(self, img: Image.Image, t: float, ui_t: float, playing: bool, msg: str | None) -> None:
        """Draw the yellow band. The default is the kinetic style's band."""
        self.default_hud(img, t, ui_t, playing, msg)

    def default_hud(self, img: Image.Image, t: float, ui_t: float, playing: bool, msg: str | None) -> None:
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

    def msg_hud(self, img: Image.Image, msg: str, t: float, playing: bool) -> None:
        """Yellow band while a message is showing (e.g. "SYNC +0.2S"): the
        message and the progress bar. Styles with their own band call this."""
        pf.draw_text(img, 0, 1, "♪")
        pf.draw_text(img, 7, 1, msg)
        for x in range(0, W, 2):
            img.putpixel((x, 13), 1)
        if playing:
            fill = int(W * clamp(t / self.length))
            if fill:
                img.paste(1, (0, 12, fill, 14))

    # -- one whole screen ---------------------------------------------------------

    def frame(self, t: float, ui_t: float | None = None, state: str = "play",
              invert: bool = False, msg: str | None = None) -> Image.Image:
        """Draw the whole screen for song time t.

        Args:
            t: song time in seconds.
            ui_t: screen time for things that move even when paused (title
                scroll, blinking prompts). Defaults to t.
            state: "play" (normal) or "ready" (waiting for SPACE).
            invert: swap lit and dark pixels for the whole screen.
            msg: short text for the yellow band instead of the usual (or None).
        Returns:
            a 128 x 64 mode "1" PIL image.
        """
        ui_t = t if ui_t is None else ui_t
        img = Image.new("1", (W, H), 0)
        if state == "play":
            self.stage(img, t)
        else:
            self.ready(img, ui_t)
        img.paste(0, (0, 0, W, BAND_H))           # the yellow band is for the HUD only...
        band = Image.new("1", (W, BAND_H), 0)     # ...and the HUD can't spill out of it:
        self.hud(band, t, ui_t, state == "play", msg)   # it draws on a band-sized image
        img.paste(band, (0, 0))
        if invert != (state == "play" and self.flash_on(t)):
            # XOR with an all-lit image flips every pixel. (ImageChops.invert
            # treats "1" images as greyscale and would light everything.)
            img = ImageChops.logical_xor(img, ALL_ON)
        return img


def blink_prompt(img: Image.Image, ui_t: float, text: str = "PRESS SPACE", y: int = 56) -> None:
    """Draw a centred prompt that blinks once a second (for ready screens)."""
    if int(ui_t * 2) % 2 == 0:
        pf.draw_text(img, (W - pf.text_width(text)) // 2, y, text)


def draw_marquee(img: Image.Image, text_img: Image.Image, x: int, y: int, w: int, ui_t: float,
                 speed: float = 18.0) -> None:
    """Show `text_img` in a w-pixel-wide box at (x, y), scrolling if it's too long.

    Two copies 24 px apart scroll left at `speed` px/s so it loops smoothly.
    """
    area = Image.new("1", (w, text_img.height), 0)
    if text_img.width <= w:
        area.paste(text_img, (0, 0))
    else:
        loop = text_img.width + 24
        off = int(ui_t * speed) % loop
        area.paste(text_img, (-off, 0))
        area.paste(text_img, (loop - off, 0))
    img.paste(area, (x, y))


def clock_text(seconds: float, hours: bool = False) -> str:
    """Seconds -> "m:ss" (or "h:mm:ss" with hours=True), e.g. 83 -> "1:23"."""
    s = max(0, int(seconds))
    if hours:
        return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"
    return f"{s // 60}:{s % 60:02d}"


# ---------------------------------------------------------------------------
# The OLED, the keyboard, the clock, audio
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
