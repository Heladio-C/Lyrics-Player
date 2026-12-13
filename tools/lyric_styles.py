"""
lyric_styles.py -- the looks of the Desk Buddy lyrics player.

Each style is a class with a stage() method that draws the blue area (rows
16-63) for one moment t of the song, plus, if it wants, its own hud() for
the yellow band (rows 0-15) and ready() for the waiting screen. The Style
base class in lyrics_core.py builds the full frame around them.

    kinetic    the original: stacked columns, sliding karaoke lines, slams, buddy eyes
    arcade     8-bit game: chunky words drop in over a starfield, score counter, runner
    terminal   a computer terminal: lines typed after a > prompt, scrolling up
    vhs        camcorder tape: PLAY + tape counter, date stamp, tracking noise
    synthwave  80s: striped sun in the yellow band, grid floor marching to the beat
    ledsign    dot-matrix LED sign: karaoke marquee, lit vs dim LEDs, next line below
    flap       split-flap departure board: letters flip into place
    script     calligraphy written on with a pen sparkle, flourish, twinkles
    poem       serif italics fading in, the line before drifting up and dimming
    focus      one big word at a time, mixed type, the line underneath
    beach      a blue moon over the ocean at night, lyrics on the sand

To add your own: subclass Style, set name / label / blurb, draw in stage(),
and add the class to STYLES at the bottom of this file.
"""

from __future__ import annotations

import bisect
import datetime
import math
import random
from dataclasses import dataclass, field

from PIL import Image, ImageChops, ImageDraw

import pixelfont as pf
from lyrics_core import (BAND_H, EXIT, FPS, H, LINGER, MIN_SHOW, STAGE_TOP, W, Line, Screen,
                         Slot, Song, Style, big_length, big_metrics, blink_prompt, cap_height,
                         clamp, clock_text, dissolve, dot_matrix, draw_marquee, ease_out,
                         ease_out_back, extrude, fade, hash01, interp, layout_center, paginate,
                         paste_faded, paste_knockout, render_big, render_ttf, schedule_screens,
                         smoothstep, soften_case, trim)

# ===========================================================================
# KINETIC -- the original look (moved here unchanged from oled_lyrics.py)
# ===========================================================================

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

POP = 0.14            # a stacked word drops + wipes in
SLAM_POP = 0.12       # a slam word shrinks from 1.8x to full size
SHAKE = 0.30          # screen shake after a slam word
SLIDE_LEAD = 0.35     # a sliding line starts coming in this long before its first word
WORD_FILL_MAX = 0.6   # the karaoke fill crosses one word in at most this long
MOTIF_MOVE = 0.30     # the eyes glide to a new spot in this long
HAPPY = 1.5           # happy ^ ^ eyes last this long after a "!" moment

# Blink shape from oled_test.py: (seconds into the blink, eye height factor).
BLINK = ((0.00, 1.0), (0.05, 0.5), (0.09, 0.05), (0.13, 0.5), (0.18, 1.07), (0.24, 1.0))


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


class Kinetic(Style):
    """The original style: stacked columns, sliding karaoke lines, typed lines
    and slams, with the buddy's eyes (or a clock) in the middle."""
    name = "kinetic"
    label = "KINETIC"
    blurb = "the original: stacked columns, sliding karaoke lines, slams, buddy eyes in the middle"
    motifs = ("eyes", "clock", "none")

    def __init__(self, song: Song, motif: str = "eyes", seed: int = 7):
        """Plan the song and precompute everything frame() needs.

        Args:
            song: the parsed Song.
            motif: "eyes", "clock" or "none".
            seed: random seed for blinks and glances (same seed = same show).
        """
        super().__init__(song)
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

    def idle_gaze(self, t: float) -> tuple[float, float]:
        """Eye offset when there's no word to look at: little glances around."""
        i = bisect.bisect_right(self.glance_times, t) - 1
        t1, x1, y1 = self.glances[max(0, i)]
        _, x0, y0 = self.glances[max(0, i - 1)]
        e = smoothstep((t - t1) / 0.15)
        return x0 + (x1 - x0) * e, y0 + (y1 - y0) * e

    def is_happy(self, t: float) -> bool:
        return any(a <= t < b for a, b in self.happy_windows)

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

    def stage(self, img: Image.Image, t: float) -> None:
        """Draw the lyrics page that's up at time t, its exit, and the eyes."""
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

    def ready(self, img: Image.Image, ui_t: float) -> None:
        """Waiting screen: the eyes looking around and a blinking prompt."""
        self.draw_motif(img, ui_t, None, None, playing=False)
        if int(ui_t * 2) % 2 == 0:
            label = "PRESS SPACE"
            pf.draw_text(img, (W - pf.text_width(label)) // 2, 56, label)


# ===========================================================================
# Helpers for the new styles
# ===========================================================================

def bitmap(rows) -> Image.Image:
    """Make a small mode "1" image from strings of "#" (lit) and "." (dark)."""
    img = Image.new("1", (len(rows[0]), len(rows)), 0)
    px = img.load()
    for y, row in enumerate(rows):
        for x, c in enumerate(row):
            if c == "#":
                px[x, y] = 1
    return img


def fit_word(text: str, makers, max_w: int = W - 4) -> Image.Image:
    """Draw `text` with the first maker (biggest first) whose result fits max_w.

    Args:
        text: the word.
        makers: functions text -> image, from the size you'd like down to the smallest.
        max_w: widest allowed, in pixels.
    Returns:
        the first image that fits, or the last one if none do.
    """
    img = None
    for make in makers:
        img = make(text)
        if img.width <= max_w:
            break
    return img


def pop_scaled(layer: Image.Image, slot: Slot, age: float, dur: float = 0.12, start: float = 1.6) -> None:
    """Paste a word that "lands": it starts `start` times too big and shrinks
    to its real size over `dur` seconds, around its own centre."""
    if age >= dur:
        layer.paste(1, (slot.x, slot.y), slot.img)
        return
    k = start - (start - 1) * ease_out(age / dur)
    big = slot.img.resize((max(1, round(slot.img.width * k)), max(1, round(slot.img.height * k))),
                          Image.NEAREST)
    cx, cy = slot.center
    layer.paste(1, (round(cx - big.width / 2), round(cy - big.height / 2)), big)


def shake_offset(t: float, age: float, dur: float = 0.3, amp: float = 3.0) -> tuple[int, int]:
    """Screen shake that dies down over `dur` seconds after a hit (age = time since it)."""
    if age >= dur:
        return 0, 0
    a = amp * (1 - age / dur)
    f = int(t * FPS)
    return round((hash01(f, 1) * 2 - 1) * a), round((hash01(f, 2) * 2 - 1) * a)


def shifted(layer: Image.Image, offset: tuple[int, int]) -> Image.Image:
    """`layer` moved by (dx, dy) pixels (what falls off the edge is lost)."""
    if offset == (0, 0):
        return layer
    out = Image.new("1", (W, H), 0)
    out.paste(layer, offset)
    return out


def noise_row(seed: int, quarters: int = 1) -> Image.Image:
    """One 128-pixel row of random noise with about quarters/4 of it lit."""
    rng = random.Random(seed)
    bits = rng.getrandbits(W)
    for _ in range(2 - quarters if quarters < 2 else 0):
        bits &= rng.getrandbits(W)          # AND with more random bits = sparser noise
    return Image.frombytes("1", (W, 1), bits.to_bytes(W // 8, "big"))


def time_of_day(start_minute: int, t: float) -> tuple[int, int]:
    """(hour, minute) of the wall clock t seconds after start_minute (minutes since midnight)."""
    m = (start_minute + int(t // 60)) % (24 * 60)
    return m // 60, m % 60


def draw_sparkle(img: Image.Image, x: float, y: float, size: int) -> None:
    """A little 4-point star: a plus sign with arms `size` pixels long."""
    x, y = round(x), round(y)
    d = ImageDraw.Draw(img)
    d.line((x - size, y, x + size, y), fill=1)
    d.line((x, y - size, x, y + size), fill=1)


# ===========================================================================
# ARCADE -- 8-bit game screen
# ===========================================================================

class Arcade(Style):
    """Chunky 2x pixel words drop in with a bounce over a scrolling starfield.
    Emphasised lines land as big 3D block letters with a shake. The yellow
    band is a game HUD: 1UP score (100 per word sung), the HI score (the
    whole song), and a little robot running along the bottom as the song
    progresses, hopping on every word."""
    name = "arcade"
    label = "ARCADE"
    blurb = "8-bit game: chunky words drop in over a starfield; score counter and a runner up top"
    ROWS = (21, 39)          # tops of the two 14 px text rows
    BIG_ROWS = (27,)
    EXIT_DUR = 0.30
    DROP = 0.16              # seconds for a word to fall into place
    SPRITE = (
        (".#####.", "#######", "##.#.##", "#######", ".#####.", ".#...#."),
        (".#####.", "#######", "##.#.##", "#######", ".#####.", "..#.#.."),
    )

    def __init__(self, song):
        super().__init__(song)
        self.screens = self.build_screens(self.word_img, self.ROWS, 8, self.big_img,
                                          self.BIG_ROWS, exit_dur=self.EXIT_DUR)
        rng = random.Random(11)
        self.stars = [(rng.uniform(0, W), rng.randrange(STAGE_TOP + 1, H), rng.choice((5, 10, 20)),
                       rng.random()) for _ in range(30)]
        self.sprites = [bitmap(rows) for rows in self.SPRITE]
        self.hiscore = len(self.onsets) * 100

    @staticmethod
    def word_img(text: str) -> Image.Image:
        """A word in the 2x pixel font (or 1x bold if it's too long for a row)."""
        return fit_word(text, (lambda s: pf.render_text(s, False, 2),
                               lambda s: pf.render_text(s, True, 1)))

    @staticmethod
    def big_img(text: str) -> Image.Image:
        """An emphasised word as 3D block letters: 3x, or 2x if 3x is too wide."""
        return fit_word(text, (lambda s: extrude(pf.render_text(s, False, 3), 2),
                               lambda s: extrude(pf.render_text(s, False, 2), 2),
                               lambda s: pf.render_text(s, True, 1)))

    def draw_stars(self, img: Image.Image, t: float) -> None:
        """Stars drifting left at three speeds; near ones are 2 px streaks, far ones twinkle."""
        px = img.load()
        for x0, y, speed, phase in self.stars:
            x = int(x0 - speed * t) % W
            if speed == 20:
                px[x, y] = 1
                px[(x + 1) % W, y] = 1
            elif math.sin(t * 2.5 + phase * 6.3) > -0.5:
                px[x, y] = 1

    def stage(self, img, t):
        self.draw_stars(img, t)
        s = self.screen_at(t)
        if s is None:
            return
        layer = Image.new("1", (W, H), 0)
        shake = (0, 0)
        for slot in s.slots:
            age = t - slot.t
            if age < 0:
                break
            if s.big:
                pop_scaled(layer, slot, age)
                shake = shake_offset(t, age) if age < 0.3 else shake
            else:                                    # drop 16 px into its row, bounce, settle
                y = slot.y + round(-16 * (1 - ease_out_back(clamp(age / self.DROP))))
                top = slot.y - 3                     # it comes in through a "slot" just above its
                if y >= top:                         # row, so it never crosses the row above
                    layer.paste(1, (slot.x, y), slot.img)
                elif top - y < slot.img.height:
                    layer.paste(1, (slot.x, top), slot.img.crop((0, top - y, slot.img.width, slot.img.height)))
        if t >= s.exit_start and s.end > s.exit_start:
            layer = dissolve(layer, (t - s.exit_start) / (s.end - s.exit_start))
        paste_knockout(img, shifted(layer, shake), 1)    # black edge so stars don't touch letters

    def hud(self, img, t, ui_t, playing, msg):
        if msg:
            return self.msg_hud(img, msg, t, playing)
        n = bisect.bisect_right(self.onsets, t) if playing else 0
        score = n * 100
        if n and t - self.onsets[n - 1] < 0.1:         # roll the last 100 points up quickly
            score -= 100 - int((t - self.onsets[n - 1]) / 0.1 * 100)
        if not playing or int(ui_t * 2.5) % 2 == 0:
            pf.draw_text(img, 0, 0, "1UP")
        pf.draw_text(img, 20, 0, f"{score:06d}")
        hi = f"HI {self.hiscore:06d}"
        pf.draw_text(img, W - pf.text_width(hi), 0, hi)
        for x in range(0, W, 3):                       # the ground the runner runs on
            img.putpixel((x, 15), 1)
        x = round((clamp(t / self.length) if playing else 0.0) * (W - 7))
        jump = 2 if (playing and n and t - self.onsets[n - 1] < 0.12) else 0
        sprite = self.sprites[int(ui_t * 8) % 2 if playing else 0]
        img.paste(1, (x, 9 - jump), sprite)

    def ready(self, img, ui_t):
        self.draw_stars(img, ui_t)
        if int(ui_t * 2) % 2 == 0:
            layer = Image.new("1", (W, H), 0)
            for text, y in (("PRESS", 22), ("START", 40)):
                word = pf.render_text(text, False, 2)
                layer.paste(1, ((W - word.width) // 2, y), word)
            paste_knockout(img, layer, 1)


# ===========================================================================
# TERMINAL -- a computer console
# ===========================================================================

@dataclass
class TermRow:
    """One row of the terminal."""
    t: float                                        # when the row appears
    chars: list = field(default_factory=list)       # [(character, time it's typed)]
    inv_from: float = math.inf                      # drawn as a highlighted bar from this time


class Terminal(Style):
    """Each lyric line is typed after a "> " prompt in a monospaced font, in
    time with the words; long lines wrap; the screen scrolls up a row at a
    time; a block cursor blinks while it waits. Emphasised lines get a
    highlighted bar. The yellow band shows the title and a text progress
    bar like "[======>       ]  42%"."""
    name = "terminal"
    label = "TERMINAL"
    blurb = "computer terminal: lines typed after a > prompt, scrolling up, blinking cursor"
    COLS, VISIBLE, CELL, PITCH, TOP = 21, 5, 6, 9, 18
    PER_CHAR = 0.045         # typing speed when the words leave room
    SCROLL = 0.08            # seconds a scroll takes

    def __init__(self, song):
        super().__init__(song)
        self.rows = []
        self._build()
        self.row_times = [r.t for r in self.rows]
        self.title_mono = pf.render_mono("> " + (song.title or "SONG"))

    def _add_row(self, t: float, prefix: str, inv_from: float = math.inf) -> TermRow:
        """Start a new terminal row at time t (never earlier than the row before)."""
        t = max(t, self.rows[-1].t) if self.rows else t
        row = TermRow(t, [(c, t) for c in prefix], inv_from)
        self.rows.append(row)
        return row

    def _build(self) -> None:
        """Work out every row, and when each character gets typed, ahead of time."""
        lines = self.song.lines
        first = lines[0].words[0].t if lines else 0.0
        free = 0.0
        if first >= 0.7:                                # time for a boot line before the singing
            boot = pf.normalize("$ ./PLAY " + (self.song.title or "SONG").replace(" ", "_"))[:self.COLS]
            row = self._add_row(0.0, "")
            span = min(0.6, first - 0.4)
            row.chars = [(ch, 0.05 + span * k / len(boot)) for k, ch in enumerate(boot)]
            free = 0.15 + span
        prompt_t = max(0.0, min(first - 0.25, free))
        for li, line in enumerate(lines):
            inv = line.flash or line.mode == "slam"
            row = self._add_row(prompt_t, "> ", line.words[0].t if inv else math.inf)
            col, done = 2, line.words[0].t
            for wi, w in enumerate(line.words):
                text = pf.normalize(w.text)
                nxt = line.words[wi + 1].t if wi + 1 < len(line.words) else None
                span = max(0.01, min(len(text) * self.PER_CHAR, 0.9 * (nxt - w.t) if nxt else 0.5))
                if col > 2:                             # a space before the word, or wrap
                    if col + 1 + len(text) <= self.COLS:
                        row.chars.append((" ", w.t))
                        col += 1
                    else:
                        row = self._add_row(w.t, "  ", row.inv_from)
                        col = 2
                for k, ch in enumerate(text):
                    tc = w.t + span * k / len(text)
                    if col >= self.COLS:                # a word longer than the row
                        row = self._add_row(tc, "  ", row.inv_from)
                        col = 2
                    row.chars.append((ch, tc))
                    col += 1
                done = w.t + span
            nxt_line = lines[li + 1].words[0].t if li + 1 < len(lines) else math.inf
            prompt_t = max(done, min(done + 0.2, nxt_line - 0.05))
        self._add_row(prompt_t, "> ")                   # the prompt waiting after the last line

    def stage(self, img, t):
        k = bisect.bisect_right(self.row_times, t)      # rows that exist by now
        if k == 0:
            return
        newest = self.rows[k - 1]
        off = 0
        if k > self.VISIBLE and t - newest.t < self.SCROLL:   # smooth scroll up
            off = round(self.PITCH * (1 - (t - newest.t) / self.SCROLL))
        base = max(0, k - self.VISIBLE)
        cursor = None
        for idx in range(max(0, base - (1 if off else 0)), k):
            row = self.rows[idx]
            y = self.TOP + (idx - base) * self.PITCH + off
            text = "".join(ch for ch, tc in row.chars if tc <= t)
            inv = t >= row.inv_from
            if inv:                                     # highlighted bar, letters cut out
                img.paste(1, (0, y - 1, W, y + pf.HEIGHT + 1))
            if text.strip():
                img.paste(0 if inv else 1, (1, y), pf.render_mono(text))
            if idx == k - 1:
                last_typed = max((tc for _, tc in row.chars if tc <= t), default=row.t)
                cursor = (1 + len(text) * self.CELL, y, inv, last_typed)
        if cursor:
            x, y, inv, last_typed = cursor
            if (t - last_typed < 0.35 or int(t * 2.5) % 2 == 0) and x + 5 <= W:
                img.paste(0 if inv else 1, (x, y, x + 5, y + pf.HEIGHT))

    def hud(self, img, t, ui_t, playing, msg):
        if msg:
            return self.msg_hud(img, msg, t, playing)
        draw_marquee(img, self.title_mono, 0, 0, 92, ui_t)
        clock = pf.render_mono(clock_text(t if playing else 0))
        img.paste(1, (W - clock.width, 0), clock)
        frac = clamp(t / self.length) if playing else 0.0
        n = int(frac * 14 + 1e-9)
        bar = "[" + "=" * n + (">" if n < 14 else "") + " " * max(0, 13 - n) + "]"
        img.paste(1, (0, 8), pf.render_mono(f"{bar} {int(frac * 100):3d}%"))

    def ready(self, img, ui_t):
        img.paste(1, (1, self.TOP), pf.render_mono("BUDDY-OS READY."))
        img.paste(1, (1, self.TOP + self.PITCH), pf.render_mono("> "))
        if int(ui_t * 2.5) % 2 == 0:
            img.paste(1, (1 + 2 * self.CELL, self.TOP + self.PITCH,
                          6 + 2 * self.CELL, self.TOP + self.PITCH + pf.HEIGHT))
        blink_prompt(img, ui_t)


# ===========================================================================
# VHS -- camcorder tape
# ===========================================================================

def tape_glitch(layer: Image.Image, p: float, f: int) -> Image.Image:
    """VHS exit: slices of the picture jump sideways and drop out as p goes 0 -> 1."""
    out = Image.new("1", (W, H), 0)
    rng = random.Random(f * 7 + 1)
    y = 0
    while y < H:
        band = rng.randint(1, 3)
        if rng.random() >= p * 0.6:
            dx = int((rng.random() * 2 - 1) * 24 * p)
            out.paste(layer.crop((0, y, W, min(H, y + band))), (dx, y))
        y += band
    return out


class VHS(Style):
    """On-screen-display text like an old camcorder: chunky 2x subtitles that
    jitter as they appear, a date stamp, and tape noise: flickering
    "head switching" noise along the bottom, a tracking band rolling down
    every few seconds (the yellow band shows TRACKING while it does) and
    bright dropout streaks. Sections leave with a tape glitch."""
    name = "vhs"
    label = "VHS"
    blurb = "camcorder tape: PLAY and a tape counter, date stamp, tracking noise rolling by"
    ROWS = (19, 36)
    BIG_ROWS = (25,)
    EXIT_DUR = 0.25

    def __init__(self, song):
        super().__init__(song)
        normal = (lambda s: pf.render_text(s, False, 2), lambda s: pf.render_text(s, True, 1))
        big = (lambda s: pf.render_text(s, True, 3), lambda s: pf.render_text(s, False, 3),
               lambda s: pf.render_text(s, True, 2)) + normal
        self.screens = self.build_screens(lambda s: fit_word(s, normal), self.ROWS, 8,
                                          lambda s: fit_word(s, big), self.BIG_ROWS,
                                          exit_dur=self.EXIT_DUR)
        rng = random.Random(3)
        self.tracking, t = [], rng.uniform(2.5, 5.0)
        while t < self.length + 120:
            self.tracking.append((t, rng.uniform(0.9, 1.4)))
            t += rng.uniform(5.0, 9.0)
        self.track_starts = [a for a, _ in self.tracking]
        now = datetime.datetime.now()
        self.date = now.strftime("%b %d %Y").upper()
        self.minute0 = now.hour * 60 + now.minute

    def tracking_at(self, t: float):
        """Progress 0..1 through the tracking band rolling by at time t, or None."""
        i = bisect.bisect_right(self.track_starts, t) - 1
        if i >= 0:
            a, d = self.tracking[i]
            if t < a + d:
                return (t - a) / d
        return None

    def stamp(self, t: float) -> str:
        """Camcorder date stamp, e.g. "DEC 12 2026  PM 3:04"."""
        h, m = time_of_day(self.minute0, t)
        return f"{self.date}  {'AM' if h < 12 else 'PM'} {(h % 12) or 12}:{m:02d}"

    def noise(self, img: Image.Image, t: float) -> None:
        """Tape noise over the blue area (drawn after the text)."""
        f = int(t * FPS)
        # Head switching: the bottom 4 rows skew sideways, the last 2 rows are static.
        bottom = img.crop((0, H - 4, W, H))
        img.paste(0, (0, H - 4, W, H))
        img.paste(bottom, (2 + int(hash01(f, 7) * 3), H - 4))
        img.paste(1, (0, H - 2), noise_row(f * 3 + 1, 1))
        img.paste(1, (0, H - 1), noise_row(f * 3 + 2, 2))
        # Tracking band: a few rows shift sideways and fill with static as it rolls down.
        p = self.tracking_at(t)
        if p is not None:
            yc = STAGE_TOP + int(p * (H - STAGE_TOP + 8)) - 4
            for y in range(max(STAGE_TOP, yc - 3), min(H, yc + 4)):
                row = img.crop((0, y, W, y + 1))
                img.paste(0, (0, y, W, y + 1))
                img.paste(row, (int((hash01(f, y, 5) * 2 - 1) * 8), y))
                img.paste(1, (0, y), noise_row(f * 97 + y, 1))
        # Dropouts: a short bright streak now and then.
        if hash01(f, 9) < 0.18:
            y = STAGE_TOP + int(hash01(f, 10) * (H - STAGE_TOP - 8))
            x = int(hash01(f, 11) * W)
            ImageDraw.Draw(img).line((x, y, min(W - 1, x + 6 + int(hash01(f, 12) * 18)), y), fill=1)

    def stage(self, img, t):
        f = int(t * FPS)
        layer = Image.new("1", (W, H), 0)
        s = self.screen_at(t)
        shake = (0, 0)
        if s is not None:
            for slot in s.slots:
                age = t - slot.t
                if age < 0:
                    break
                if s.big:
                    pop_scaled(layer, slot, age)
                    shake = shake_offset(t, age) if age < 0.3 else shake
                else:                                    # jitter sideways for 3 frames as it appears
                    dx = round((hash01(f, slot.x, slot.y) * 2 - 1) * 3) if age < 0.1 else 0
                    layer.paste(1, (slot.x + dx, slot.y), slot.img)
            if t >= s.exit_start and s.end > s.exit_start:
                layer = tape_glitch(layer, (t - s.exit_start) / (s.end - s.exit_start), f)
        layer = shifted(layer, shake)
        pf.draw_text(layer, 2, 52, self.stamp(t))
        paste_knockout(img, layer, 1)
        self.noise(img, t)

    def hud(self, img, t, ui_t, playing, msg):
        if msg:
            return self.msg_hud(img, msg, t, playing)
        pf.draw_text(img, 0, 0, "PLAY ▶" if playing else "STOP ■")
        pf.draw_text(img, 46, 0, "SP")
        counter = clock_text(t if playing else 0, hours=True)
        pf.draw_text(img, W - pf.text_width(counter), 0, counter)
        p = self.tracking_at(t) if playing else None
        if p is not None:                               # someone's fiddling with the tracking knob
            pf.draw_text(img, 0, 8, "TRACKING")
            level = int(clamp(0.5 + 0.45 * math.sin(p * math.pi * 3)) * 8)
            for i in range(8):
                x = 52 + i * 6
                if i < level:
                    img.paste(1, (x, 9, x + 4, 15))
                else:
                    ImageDraw.Draw(img).rectangle((x, 9, x + 3, 14), outline=1)

    def ready(self, img, ui_t):
        layer = Image.new("1", (W, H), 0)
        if int(ui_t * 2) % 2 == 0:
            word = pf.render_text("PLAY ▶", False, 2)
            layer.paste(1, ((W - word.width) // 2, 22), word)
        pf.draw_text(layer, (W - pf.text_width("PRESS SPACE")) // 2, 40, "PRESS SPACE")
        pf.draw_text(layer, 2, 52, self.stamp(0))
        paste_knockout(img, layer, 1)
        self.noise(img, ui_t)


# ===========================================================================
# SYNTHWAVE -- 80s sun and grid
# ===========================================================================

class Synthwave(Style):
    """The yellow band becomes the sky: a striped retro sun sitting on the
    colour seam. Below it a perspective grid floor rushes toward you, one
    line per beat. Words are heavy italic capitals that flicker on like neon
    tubes, cut out of the grid with a black outline so they stay readable."""
    name = "synthwave"
    label = "SYNTHWAVE"
    blurb = "80s retro: striped sun in the yellow band, grid floor marching to the beat, neon text"
    FONT, SIZE, BIG_SIZE = "inter-black-italic", 15, 22
    ROWS = (23, 41)
    BIG_ROWS = (30,)
    EXIT_DUR = 0.30
    FLICKER = 0.18           # seconds a word flickers before it stays on

    def __init__(self, song):
        super().__init__(song)
        self.screens = self.build_screens(lambda s: self.word(s, self.SIZE), self.ROWS, 6,
                                          lambda s: self.word(s, self.BIG_SIZE), self.BIG_ROWS,
                                          exit_dur=self.EXIT_DUR)

    def word(self, text: str, size: int) -> Image.Image:
        """A word in heavy italic capitals, trimmed to its ink."""
        return trim(render_ttf(text.upper(), self.FONT, size)[0])

    def draw_grid(self, img: Image.Image, t: float) -> None:
        """The floor: lines fanning out from the middle of the horizon, and
        cross lines that come toward you (closer = further apart)."""
        d = ImageDraw.Draw(img)
        hy = BAND_H                                     # horizon on row 16, right under the sun
        d.line((0, hy, W - 1, hy), fill=1)
        for k in range(-9, 10):
            d.line((64 + k * 4, hy, 64 + k * 26, H - 1), fill=1)
        frac = self.beats(t) % 1.0
        for j in range(1, 7):
            depth = j - frac                            # shrinks as time goes on -> lines approach
            if 0.5 < depth <= 5.0:                      # far ones would bunch up near the horizon
                y = hy + round(47 / depth)
                if hy < y < H:
                    d.line((0, y, W - 1, y), fill=1)

    def draw_sun(self, img: Image.Image, t: float, playing: bool) -> None:
        """Half a sun rising from the seam, with dark stripes sliding down its lower half."""
        cx, cy = 64, BAND_H
        r = 15 + (1 if playing and self.squash(t) > 0.5 else 0)    # a little pulse on the beat
        d = ImageDraw.Draw(img)
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=1)
        slide = (t * 4) % 3
        for k in range(4):
            y = int(5 + 3 * k + slide)
            if y < BAND_H:
                d.rectangle((cx - r - 1, y, cx + r + 1, min(BAND_H - 1, y + k // 2)), fill=0)

    def stage(self, img, t):
        self.draw_grid(img, t)
        s = self.screen_at(t)
        if s is None:
            return
        layer = Image.new("1", (W, H), 0)
        f = int(t * FPS)
        exiting = t >= s.exit_start and s.end > s.exit_start
        p_exit = (t - s.exit_start) / (s.end - s.exit_start) if exiting else 0.0
        for i, slot in enumerate(s.slots):
            age = t - slot.t
            if age < 0:
                break
            on = age >= self.FLICKER or hash01(f, i, 17) < 0.45 + 0.55 * age / self.FLICKER
            if exiting:                                  # tubes flicker off
                on = on and hash01(f, i, 23) >= p_exit
            if on:
                layer.paste(1, (slot.x, slot.y), slot.img)
        paste_knockout(img, layer, 2)

    def hud(self, img, t, ui_t, playing, msg):
        if msg:
            return self.msg_hud(img, msg, t, playing)
        self.draw_sun(img, t if playing else ui_t, playing)
        draw_marquee(img, self.title_img, 0, 1, 46, ui_t)
        clock = clock_text(t if playing else 0)
        pf.draw_text(img, W - pf.text_width(clock), 1, clock)

    def ready(self, img, ui_t):
        self.draw_grid(img, ui_t)
        layer = Image.new("1", (W, H), 0)
        if int(ui_t * 2) % 2 == 0:
            word = self.word("PRESS SPACE", self.SIZE)
            layer.paste(1, ((W - word.width) // 2, 30), word)
        paste_knockout(img, layer, 2)


# ===========================================================================
# LED SIGN -- dot-matrix marquee
# ===========================================================================

@dataclass
class Sign:
    """One lyric line as an LED strip."""
    line: Line
    lit: Image.Image          # every LED of the text at full size (2 x 2)
    dim: Image.Image          # the same LEDs as two diagonal pixels: "not lit yet"
    keys: list                # [(time, x)]: how far the lit part reaches over time
    text: str
    start: float = 0.0
    last: float = 0.0
    lead: float = 0.0
    end: float = 0.0
    exit_start: float = 0.0

    @property
    def enter(self) -> float:
        return self.start - self.lead


class LEDSign(Style):
    """A bus-stop style dot-matrix sign. The line scrolls through in big LED
    letters, stepping a whole LED at a time like a real sign; LEDs light up
    fully as each word is sung (the rest show as small dim dots). The next
    line waits underneath. The yellow band has a route-number badge (the
    line number), the title and a clock."""
    name = "ledsign"
    label = "LED SIGN"
    blurb = "dot-matrix LED sign: the line scrolls through, LEDs light up as each word is sung"
    ROW_Y = 23               # top of the 21 px LED row
    LEAD = 0.5               # a line scrolls in this long before its first word
    CENTER = 46              # the lit edge is kept around here while scrolling
    EXIT_DUR = 0.30

    def __init__(self, song):
        super().__init__(song)
        self.signs = []
        for line in song.lines:
            texts = [pf.normalize(w.text) for w in line.words]
            small = pf.render_text(" ".join(texts))
            lit = dot_matrix(small, 3, 2)
            one = dot_matrix(small, 3, 1)                 # dim LED = two diagonal pixels
            dim = ImageChops.logical_or(one, ImageChops.offset(one, 1, 1))
            keys = []
            for k, w in enumerate(line.words):
                x0 = (pf.text_width(" ".join(texts[:k]) + " ") + 1) * 3 if k else 0
                x1 = x0 + pf.text_width(texts[k]) * 3
                nxt = line.words[k + 1].t if k + 1 < len(line.words) else w.t + 0.45
                d = max(0.05, min(0.6, nxt - w.t))
                keys += [(w.t, x0), (w.t + d, x1)]
            keys.append((keys[-1][0] + 0.01, lit.width))
            self.signs.append(Sign(line, lit, dim, keys, " ".join(texts),
                                   line.words[0].t, line.words[-1].t))
        for i, s in enumerate(self.signs):              # when each one comes and goes
            free = self.signs[i - 1].last + 0.4 if i else -1e9
            s.lead = clamp(s.start - free, 0.0, self.LEAD)
        for i, s in enumerate(self.signs):
            nxt = self.signs[i + 1].enter if i + 1 < len(self.signs) else math.inf
            s.end = min(nxt, s.last + LINGER)
            if s.line.end is not None and s.line.end > s.last:
                s.end = min(s.end, s.line.end)
            s.exit_start = max(s.end - self.EXIT_DUR, min(s.end, s.last + 0.5))
        self.enters = [s.enter for s in self.signs]
        self.minute0 = datetime.datetime.now().hour * 60 + datetime.datetime.now().minute

    def offset(self, s: Sign, t: float, fx: float) -> int:
        """Where the strip's left edge is: sliding in, then following the lit
        edge, snapped to whole LEDs (3 px) like a real sign."""
        w = s.lit.width

        def target(fill):
            return (W - w) // 2 if w <= W - 4 else clamp(self.CENTER - fill, W - 2 - w, 2)

        if t < s.start and s.lead > 0:
            p = clamp((t - s.enter) / s.lead)
            x = W + (target(interp(s.keys, s.start)) - W) * ease_out(p)
        else:
            x = target(fx)
        return 3 * round(x / 3)

    def stage(self, img, t):
        d = ImageDraw.Draw(img)
        d.rectangle((0, self.ROW_Y - 4, W - 1, self.ROW_Y + 24), outline=1)      # the sign's frame
        i = bisect.bisect_right(self.enters, t) - 1
        s = self.signs[i] if i >= 0 and t < self.signs[i].end else None
        if s is not None:
            fx = interp(s.keys, t)
            xoff = self.offset(s, t, fx)
            cut = 3 * int(fx // 3)                     # lit/dim split on an LED boundary
            visible = True
            if t >= s.exit_start and s.end > s.exit_start:   # blinks off
                visible = int((t - s.exit_start) / (s.end - s.exit_start) * 6) % 2 == 0
            if visible:
                w, h = s.lit.size
                strip = Image.new("1", (W, H), 0)
                if cut < w:
                    strip.paste(1, (xoff + cut, self.ROW_Y), s.dim.crop((cut, 0, w, h)))
                if cut > 0:
                    strip.paste(1, (xoff, self.ROW_Y), s.lit.crop((0, 0, cut, h)))
                strip.paste(0, (0, 0, 2, H))                 # keep the LEDs inside the frame
                strip.paste(0, (W - 2, 0, W, H))
                img.paste(1, (0, 0), strip)
        nxt = self.signs[i + 1] if i + 1 < len(self.signs) else None
        if nxt is not None:                             # the next line waits underneath
            label = "NEXT ▶ "
            room = W - 2 - pf.text_width(label)
            text = nxt.text
            if pf.text_width(text) > room:               # too long: cut it and add "..."
                while text and pf.text_width(text + "...") > room:
                    text = text[:-1]
                text = text.rstrip() + "..."
            pf.draw_text(img, 1, 55, label + text)

    def hud(self, img, t, ui_t, playing, msg):
        if msg:
            return self.msg_hud(img, msg, t, playing)
        n = max(0, self.line_index(t) + 1) if playing else 0
        badge = f"{n:02d}"
        bw = pf.text_width(badge) + 4
        img.paste(1, (0, 0, bw, 9))
        pf.draw_text(img, 2, 1, badge, fill=0)
        h, m = time_of_day(self.minute0, t if playing else 0)
        clock = f"{h:02d}:{m:02d}"
        draw_marquee(img, self.title_img, bw + 4, 1, W - bw - 8 - pf.text_width(clock), ui_t)
        pf.draw_text(img, W - pf.text_width(clock), 1, clock)
        for x in range(0, W, 2):
            img.putpixel((x, 13), 1)
        if playing:
            fill = int(W * clamp(t / self.length))
            if fill:
                img.paste(1, (0, 12, fill, 14))

    def ready(self, img, ui_t):
        ImageDraw.Draw(img).rectangle((0, self.ROW_Y - 4, W - 1, self.ROW_Y + 24), outline=1)
        word = dot_matrix(pf.render_text("READY"), 3, 2 if int(ui_t * 2) % 2 == 0 else 1)
        img.paste(1, ((W - word.width) // 2 // 3 * 3, self.ROW_Y), word)
        pf.draw_text(img, (W - pf.text_width("PRESS SPACE")) // 2, 55, "PRESS SPACE")


# ===========================================================================
# SPLIT-FLAP -- departure board
# ===========================================================================

class SplitFlap(Style):
    """An airport departure board: 16 x 4 tiles. When a word is sung, its
    tiles flip through a few letters (with the flap edge showing across the
    middle) and land on the right one, left to right. The next screen flips
    over the old one; at the end of a section the tiles flip back to blank."""
    name = "flap"
    label = "SPLIT-FLAP"
    blurb = "airport departure board: each letter flips through the alphabet into place"
    COLS, ROWS = 16, 4
    TW, TH, PX, PY, TOP = 7, 11, 8, 12, 17     # tile size, tile pitch, first row
    FLIP = 0.28              # seconds a tile spends flipping
    STAGGER = 0.03           # delay between neighbouring tiles of a word
    REEL = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

    def __init__(self, song):
        super().__init__(song)
        self.screens = []
        for line in song.lines:
            texts = [pf.normalize(w.text)[:self.COLS] for w in line.words]
            runs = paginate(len(texts), lambda idx: self.fit([texts[i] for i in idx]) is not None)
            for k, run in enumerate(runs):
                pos = self.fit([texts[i] for i in run]) or [(1, 0)]
                tiles = {}
                for i, (r, c) in zip(run, pos):
                    for j, ch in enumerate(texts[i]):
                        if c + j < self.COLS:
                            tiles[(r, c + j)] = (ch, line.words[i].t + j * self.STAGGER)
                times = [line.words[i].t for i in run]
                self.screens.append(Screen(line, tiles, line.flash or line.mode == "slam",
                                           times[0], times[-1], last_of_line=(k == len(runs) - 1)))
        schedule_screens(self.screens, exit_dur=0.45)
        self._screen_starts = [s.start for s in self.screens]

    def fit(self, texts):
        """Place words on the board (left-aligned rows of up to 16 letters,
        centred vertically). Returns [(row, col)] per word, or None."""
        rows, cur, used = [], [], 0
        for i, s in enumerate(texts):
            need = len(s) if not cur else used + 1 + len(s)
            if cur and need > self.COLS:
                rows.append(cur)
                cur, used = [i], len(s)
            else:
                cur.append(i)
                used = need
        rows.append(cur)
        if len(rows) > self.ROWS:
            return None
        top = (self.ROWS - len(rows)) // 2
        pos = [None] * len(texts)
        for r, row in enumerate(rows):
            c = 0
            for i in row:
                pos[i] = (top + r, c)
                c += len(texts[i]) + 1
        return pos

    def flap(self, a: str, b: str, t0: float, t: float, seed: int):
        """What a tile flipping from a to b, starting at t0, shows at time t.

        Returns (character, mid_flip): mid_flip=True draws the flap edge.
        """
        if t < t0:
            return a, False
        p = (t - t0) / self.FLIP
        if p >= 1:
            return b, False
        k = int(p * 4)
        return self.REEL[int(hash01(seed, k) * len(self.REEL))], True

    def draw_tile(self, img: Image.Image, r: int, c: int, ch: str, mid: bool) -> None:
        """A lit tile with its letter cut out; hinge notches, or the flap edge mid-flip."""
        if ch == " " and not mid:
            return
        x, y = c * self.PX, self.TOP + r * self.PY
        img.paste(1, (x, y, x + self.TW, y + self.TH))
        if ch != " ":
            g = pf.glyph_image(ch)
            img.paste(0, (x + 1 + (5 - g.width) // 2, y + 2), g)
        if mid:
            img.paste(0, (x, y + 5, x + self.TW, y + 6))
        else:
            img.putpixel((x, y + 5), 0)
            img.putpixel((x + self.TW - 1, y + 5), 0)

    def stage(self, img, t):
        i = bisect.bisect_right(self._screen_starts, t) - 1
        if i < 0:
            return
        s = self.screens[i]
        prev = self.screens[i - 1] if i > 0 and abs(self.screens[i - 1].end - s.start) < 1e-6 else None
        if t >= s.end:
            return
        exiting = t >= s.exit_start and s.end > s.exit_start
        if prev is not None:                             # the old screen flips away to blank...
            for n, pos in enumerate(sorted(prev.slots)):
                if pos in s.slots and t >= s.slots[pos][1]:
                    continue                             # ...unless a new letter already took the tile
                shown, mid = self.flap(prev.slots[pos][0], " ", s.start + n * 0.008, t,
                                       pos[0] * 31 + pos[1] + 3)
                self.draw_tile(img, pos[0], pos[1], shown, mid)
        for n, pos in enumerate(sorted(s.slots)):        # (row, col) in reading order
            ch, tf = s.slots[pos]
            if t < tf:
                continue                                 # not sung yet: still blank
            shown, mid = self.flap(" ", ch, tf, t, pos[0] * 31 + pos[1])
            if exiting:                                  # end of a section: flip back to blank
                t_out = s.exit_start + n * 0.012
                if t >= t_out:
                    shown, mid = self.flap(ch, " ", t_out, t, pos[0] * 31 + pos[1] + 7)
            self.draw_tile(img, pos[0], pos[1], shown, mid)

    def hud(self, img, t, ui_t, playing, msg):
        if msg:
            return self.msg_hud(img, msg, t, playing)
        pf.draw_text(img, 0, 1, "▶")
        draw_marquee(img, self.title_img, 7, 1, 84, ui_t)
        clock = clock_text(t if playing else 0)
        pf.draw_text(img, W - pf.text_width(clock), 1, clock)
        filled = int((clamp(t / self.length) if playing else 0.0) * 16)
        for c in range(16):                              # 16 mini tiles fill up with the song
            x = c * 8
            if c < filled:
                img.paste(1, (x, 10, x + 6, 15))
            else:
                ImageDraw.Draw(img).rectangle((x, 10, x + 5, 14), outline=1)

    def ready(self, img, ui_t):
        for c, ch in enumerate("PRESS"):
            self.draw_tile(img, 1, 5 + c, ch, False)
        for c, ch in enumerate("SPACE"):
            self.draw_tile(img, 2, 5 + c, ch if int(ui_t * 2) % 2 == 0 else " ", False)


# ===========================================================================
# SCRIPT -- calligraphy
# ===========================================================================

class Script(Style):
    """Lyrics in a calligraphy font, lowercase, written on left to right as
    they're sung with a sparkle at the pen tip. A one-row line gets a wavy
    flourish drawn under it once it's finished. Little stars twinkle at the
    edges; each section fades out like ink. The yellow band has a heart, the
    title, and ten hearts that fill up as the song plays."""
    name = "script"
    label = "SCRIPT"
    blurb = "calligraphy: each word written on with a pen sparkle, a flourish under the line"
    FONT, SIZE, BIG_SIZE = "chorus", 24, 32
    ROWS = (17, 39)
    BIG_ROWS = (25,)
    EXIT_DUR = 0.45
    TWINKLES = ((3, 21, 0.0), (124, 19, 1.7), (2, 60, 3.1), (125, 61, 4.4), (64, 62, 2.2))

    def __init__(self, song):
        super().__init__(song)
        self.screens = self.build_screens(lambda s: self.word(s, self.SIZE), self.ROWS, 5,
                                          lambda s: self.word(s, self.BIG_SIZE), self.BIG_ROWS,
                                          exit_dur=self.EXIT_DUR)
        self.durs = {}                                   # how long writing each word takes
        for s in self.screens:
            for a, b in zip(s.slots, s.slots[1:] + [None]):
                gap = (b.t - a.t) if b is not None else 0.5
                self.durs[id(a)] = clamp(gap, 0.15, 0.6)
        title = soften_case(self.song.title or "desk buddy")
        self.title_script = self.word(title, 22)
        if self.title_script.width > W - 4:
            self.title_script = self.word(soften_case("desk buddy"), 22)

    def word(self, text: str, size: int) -> Image.Image:
        """A word in the calligraphy font, lowercased, trimmed to its ink."""
        return trim(render_ttf(soften_case(text), self.FONT, size)[0])

    def draw_twinkles(self, img: Image.Image, t: float) -> None:
        """Small stars at the edges that grow, shrink and blink."""
        for x, y, phase in self.TWINKLES:
            v = math.sin(t * 1.8 + phase)
            if v > 0.6:
                draw_sparkle(img, x, y, 2)
            elif v > 0.0:
                draw_sparkle(img, x, y, 1)

    def flourish(self, layer: Image.Image, s: Screen, p: float) -> None:
        """A wavy line under a one-row screen, drawn left to right as p goes 0 -> 1."""
        x0 = min(sl.x for sl in s.slots)
        x1 = max(sl.x + sl.img.width for sl in s.slots)
        y = max(sl.y + sl.img.height for sl in s.slots) + 1
        if y > H - 3:
            return
        d = ImageDraw.Draw(layer)
        end = x0 + (x1 - x0) * p
        prev = None
        x = x0
        while x <= end:
            pt = (x, y + round(1.5 * math.sin((x - x0) / 5.0)))
            if prev:
                d.line((prev, pt), fill=1)
            prev, x = pt, x + 1
        if p >= 1 and s.big:                             # a heart at the end of an emphasised line
            pf.draw_text(layer, int(end) + 3, y - 4, "♥")

    def stage(self, img, t):
        self.draw_twinkles(img, t)
        s = self.screen_at(t)
        if s is None:
            return
        layer = Image.new("1", (W, H), 0)
        pen = None
        for slot in s.slots:
            age = t - slot.t
            if age < 0:
                break
            p = clamp(age / self.durs[id(slot)])
            w = slot.img.width if p >= 1 else max(1, round(slot.img.width * p))
            layer.paste(1, (slot.x, slot.y), slot.img.crop((0, 0, w, slot.img.height)))
            if p < 1:
                pen = (slot.x + w, slot.y + slot.img.height * 0.55)
        last = s.slots[-1]
        done = last.t + self.durs[id(last)]
        if t >= done and len({sl.y for sl in s.slots}) == 1:
            self.flourish(layer, s, clamp((t - done) / 0.5))
        if t >= s.exit_start and s.end > s.exit_start:   # fades out like drying ink
            layer = fade(layer, 1 - (t - s.exit_start) / (s.end - s.exit_start))
        img.paste(1, (0, 0), layer)
        if pen is not None:
            draw_sparkle(img, pen[0] + 1, pen[1], 2 if int(t * 12) % 2 else 1)

    def hud(self, img, t, ui_t, playing, msg):
        if msg:
            return self.msg_hud(img, msg, t, playing)
        pf.draw_text(img, 0, 1, "♥")
        draw_marquee(img, self.title_img, 7, 1, 58, ui_t)
        filled = int((clamp(t / self.length) if playing else 0.0) * 10)
        for i in range(10):
            pf.draw_text(img, 68 + i * 6, 1, "♥" if i < filled else "♡")

    def ready(self, img, ui_t):
        self.draw_twinkles(img, ui_t)
        img.paste(1, ((W - self.title_script.width) // 2, 24), self.title_script)
        blink_prompt(img, ui_t)


# ===========================================================================
# POEM -- serif italics, fading
# ===========================================================================

@dataclass
class Verse:
    """One row of the poem: a line (or part of a long line) at one size."""
    line: Line
    slots: list                   # Slots with y = 0; the row's y changes as it moves up
    big: bool
    start: float
    last: float
    up: float = math.inf          # moves up to the "previous" spot at this time
    fade_start: float = math.inf  # starts fading out
    fade_end: float = math.inf    # gone


class Poem(Style):
    """Bold serif italics, lowercase, centred. Each word fades in (dithered)
    while rising 3 px. When the next line starts, the current one drifts up
    and dims to half brightness; the one before that fades away. Long lines
    are split into rows that fit. Minimal yellow band: the title and a thin
    progress line."""
    name = "poem"
    label = "POEM"
    blurb = "serif italics: words fade in, the line before drifts up and dims, like reading a poem"
    FONT = "crimson"
    SIZES = (20, 18, 16)
    BIG_SIZE = 26
    PREV_Y, CUR_Y, BIG_Y = 20, 40, 28
    FADE_IN, MOVE, DIM = 0.30, 0.35, 0.55

    def __init__(self, song):
        super().__init__(song)
        self.verses = []
        for line in song.lines:
            big = line.mode == "slam" or line.flash
            sizes = (self.BIG_SIZE,) if big else self.SIZES
            for size in sizes:                       # biggest size that fits on one row
                imgs = [self.word(w.text, size) for w in line.words]
                if layout_center(imgs, (0,), 5) is not None:
                    runs = [list(range(len(imgs)))]
                    break
            else:                                    # too long: split into rows at the last size
                runs = paginate(len(imgs), lambda idx: layout_center(
                    [imgs[i] for i in idx], (0,), 5) is not None)
            for run in runs:
                pos = layout_center([imgs[i] for i in run], (0,), 5) or [((W - imgs[run[0]].width) // 2, 0)]
                slots = [Slot(line.words[i], x, 0, imgs[i]) for i, (x, _) in zip(run, pos)]
                self.verses.append(Verse(line, slots, big, slots[0].t, slots[-1].t))
        self._schedule()
        self.starts = [v.start for v in self.verses]

    def word(self, text: str, size: int) -> Image.Image:
        return trim(render_ttf(soften_case(text), self.FONT, size)[0])

    def _schedule(self) -> None:
        """Decide when each verse moves up and when it fades away."""
        vs = self.verses
        for k, v in enumerate(vs):
            natural = v.last + LINGER
            if v.line.end is not None and v.line.end > v.last and (k + 1 == len(vs) or vs[k + 1].line is not v.line):
                natural = min(natural, v.line.end)
            nxt = vs[k + 1] if k + 1 < len(vs) else None
            if nxt is not None and nxt.start < natural and not v.big and not nxt.big:
                v.up = nxt.start                         # chained: it becomes the previous line
            elif nxt is not None:
                natural = min(natural, nxt.start)
            if v.up == math.inf:
                v.fade_start, v.fade_end = max(v.last + MIN_SHOW, natural - 0.5), natural
        for k, v in enumerate(vs):                       # chained ones fade when pushed out or when
            if v.up < math.inf:                          # the line after them fades
                nxt = vs[k + 1]
                if nxt.up < math.inf:
                    v.fade_start = vs[k + 2].start
                    v.fade_end = v.fade_start + 0.25
                else:
                    v.fade_start, v.fade_end = nxt.fade_start, nxt.fade_end

    def stage(self, img, t):
        k = bisect.bisect_right(self.starts, t) - 1
        for v in self.verses[max(0, k - 2):k + 1]:
            if t >= v.fade_end:
                continue
            y = self.BIG_Y if v.big else self.CUR_Y
            bright = 1.0
            if t >= v.up:                                # drifting up and dimming
                e = smoothstep((t - v.up) / self.MOVE)
                y = round(y + (self.PREV_Y - y) * e)
                bright = 1 - (1 - self.DIM) * e
            if t >= v.fade_start:
                p = clamp((t - v.fade_start) / max(0.01, v.fade_end - v.fade_start))
                bright *= 1 - p
                y -= round(6 * p)
            for slot in v.slots:
                age = t - slot.t
                if age < 0:
                    break
                p_in = clamp(age / self.FADE_IN)
                paste_faded(img, slot.x, y + round(3 * (1 - ease_out(p_in))), slot.img, bright * p_in)

    def hud(self, img, t, ui_t, playing, msg):
        if msg:
            return self.msg_hud(img, msg, t, playing)
        w = min(self.title_img.width, W - 8)
        draw_marquee(img, self.title_img, (W - w) // 2, 2, w, ui_t)
        for x in range(0, W, 4):
            img.putpixel((x, 13), 1)
        if playing:
            fill = int(W * clamp(t / self.length))
            if fill:
                img.paste(1, (0, 13, fill, 14))

    def ready(self, img, ui_t):
        word = self.word(self.song.title or "desk buddy", 18)
        if word.width > W - 4:
            word = self.word("desk buddy", 18)
        img.paste(1, ((W - word.width) // 2, 26), word)
        blink_prompt(img, ui_t)


# ===========================================================================
# FOCUS -- one word at a time
# ===========================================================================

@dataclass
class FocusLine:
    """Precomputed pieces for one lyric line in the focus style."""
    line: Line
    imgs: list                # the big image of each word
    strip: Image.Image        # the whole line in the small pixel font
    spans: list               # (x0, x1) of each word inside strip
    times: list
    end: float = 0.0
    exit_start: float = 0.0


class Focus(Style):
    """One word at a time, as big as fits, snapping in on the beat of the
    singing. Small words (the, a, you, me...) are set in serif italics,
    everything else in heavy capitals: the mixed-type look of lyric edits.
    Underneath, the whole line in small letters with the current word
    highlighted. Emphasised lines get the word in a lit box."""
    name = "focus"
    label = "FOCUS"
    blurb = "one big word at a time in mixed type, the whole line underneath with the word lit"
    SMALL_WORDS = {"a", "an", "the", "and", "or", "but", "of", "to", "in", "on", "at", "for",
                   "is", "it", "its", "i", "im", "me", "my", "you", "your", "we", "our", "so",
                   "as", "be", "by", "with", "from", "up", "oh", "no", "if", "all", "this"}
    BIG_FONT, SERIF = "inter-black", "crimson"
    BIG_SIZES = (34, 30, 26, 22, 18, 14)
    SERIF_SIZES = (30, 26, 22, 18)
    BOX = (17, 53)           # rows the big word is centred between
    CONTEXT_Y = 56
    SNAP = 0.07

    def __init__(self, song):
        super().__init__(song)
        self.flines = []
        for line in song.lines:
            imgs = [self.big_word(w.text) for w in line.words]
            texts = [pf.normalize(w.text) for w in line.words]
            strip = pf.render_text(" ".join(texts))
            spans = []
            for k, s in enumerate(texts):
                x0 = pf.text_width(" ".join(texts[:k]) + " ") + 1 if k else 0
                spans.append((x0, x0 + pf.text_width(s)))
            self.flines.append(FocusLine(line, imgs, strip, spans, [w.t for w in line.words]))
        for i, fl in enumerate(self.flines):
            nxt = self.flines[i + 1].times[0] if i + 1 < len(self.flines) else math.inf
            fl.end = min(nxt, fl.times[-1] + LINGER)
            if fl.line.end is not None and fl.line.end > fl.times[-1]:
                fl.end = min(fl.end, fl.line.end)
            fl.exit_start = fl.end if fl.end - fl.times[-1] < 0.6 else fl.end - 0.3

    def big_word(self, text: str) -> Image.Image:
        """The word as big as it fits: serif italic lowercase for small words,
        heavy capitals for the rest."""
        key = "".join(c for c in text.lower() if c.isalpha())
        if key in self.SMALL_WORDS:
            for size in self.SERIF_SIZES:
                img = trim(render_ttf(soften_case(text), self.SERIF, size)[0])
                if img.width <= W - 6:
                    return img
            return img
        box_h = self.BOX[1] - self.BOX[0]
        for size in self.BIG_SIZES:
            img = trim(render_ttf(text.upper(), self.BIG_FONT, size)[0])
            if img.width <= W - 6 and img.height <= box_h:
                return img
        return img

    def stage(self, img, t):
        i = self.line_index(t)
        if i < 0:
            return
        fl = self.flines[i]
        if t >= fl.end:
            return
        k = max(0, bisect.bisect_right(fl.times, t) - 1)
        age = t - fl.times[k]
        bright = 1.0
        if t >= fl.exit_start and fl.end > fl.exit_start:
            bright = 1 - (t - fl.exit_start) / (fl.end - fl.exit_start)
        word = fl.imgs[k]
        if age < self.SNAP:                              # snaps in from 1.3x
            s = 1.3 - 0.3 * ease_out(age / self.SNAP)
            word = word.resize((round(word.width * s), round(word.height * s)), Image.NEAREST)
        x = (W - word.width) // 2
        y = (self.BOX[0] + self.BOX[1] - word.height) // 2
        layer = Image.new("1", (W, H), 0)
        if fl.line.flash or fl.line.mode == "slam":      # emphasised: word cut out of a lit box
            layer.paste(1, (x - 4, y - 2, x + word.width + 4, y + word.height + 2))
            layer.paste(0, (x, y), word)
        else:
            layer.paste(1, (x, y), word)
        # The whole line underneath, scrolled so the current word is near the middle.
        sw = fl.strip.width
        x0, x1 = fl.spans[k]
        if sw <= W - 4:
            off = (W - sw) // 2
        else:
            px0, px1 = fl.spans[k - 1] if k else fl.spans[k]
            e = smoothstep(age / 0.15)
            centre = (px0 + px1) / 2 + ((x0 + x1) / 2 - (px0 + px1) / 2) * e
            off = round(clamp(64 - centre, W - 2 - sw, 2))
        cy = self.CONTEXT_Y
        layer.paste(1, (off, cy), fl.strip)
        layer.paste(1, (off + x0 - 2, cy - 1, off + x1 + 2, cy + pf.HEIGHT + 1))   # highlight box
        layer.paste(0, (off + x0, cy), fl.strip.crop((x0, 0, x1, pf.HEIGHT)))
        img.paste(1, (0, 0), fade(layer, bright))

    def hud(self, img, t, ui_t, playing, msg):
        if msg:
            return self.msg_hud(img, msg, t, playing)
        n = max(0, self.line_index(t) + 1) if playing else 0
        pf.draw_text(img, 0, 1, f"LINE {n:02d}/{len(self.flines):02d}")
        clock = clock_text(t if playing else 0)
        pf.draw_text(img, W - pf.text_width(clock), 1, clock)
        if playing:
            fill = int(W * clamp(t / self.length))
            if fill:
                img.paste(1, (0, 13, fill, 14))

    def ready(self, img, ui_t):
        word = self.big_word("ready")
        img.paste(1, ((W - word.width) // 2, 22), word)
        blink_prompt(img, ui_t)


# ===========================================================================
# BEACH -- a moonlit ocean
# ===========================================================================

class Beach(Style):
    """Night at the beach. A full blue moon hangs over the ocean with stars
    twinkling around it; its reflection shimmers on the water (brighter on
    the beat); waves drift across; the tide line rolls in and out. The lyrics
    sit on the sand at the bottom and fade in word by word, then fade away
    like they're washed off. The yellow band shows the song title on top and
    the artist underneath, with a thin progress line."""
    name = "beach"
    label = "MOONLIT BEACH"
    blurb = "a blue moon over the ocean at night; lyrics fade in on the sand at the bottom"
    MOON = (100, 25, 7)            # centre x, centre y, radius
    HORIZON = 34                   # where the sky meets the sea
    WAVE_ROWS = ((37, 3), (40, 5), (44, 8))   # (row, speed px/s): closer rows move faster
    SHORE = 49                     # average tide line
    TEXT_Y = 55                    # top of the lyric row on the sand
    FADE_IN, EXIT_DUR = 0.25, 0.5
    STARS = ((8, 19), (22, 27), (37, 18), (51, 24), (66, 20), (79, 29), (116, 18), (123, 30), (30, 31))

    def __init__(self, song):
        super().__init__(song)
        bold = lambda s: fit_word(s, (lambda x: pf.render_text(x, True, 1),
                                      lambda x: pf.render_text(x, False, 1)))
        self.screens = self.build_screens(bold, (self.TEXT_Y,), 4, bold, (self.TEXT_Y,),
                                          exit_dur=self.EXIT_DUR)
        self.title_only = pf.render_text(song.title or "DESK BUDDY")
        self.artist_only = pf.render_text(song.artist) if song.artist else None
        # Each wave row gets a fixed random dash pattern that scrolls sideways.
        self.wave_patterns = []
        for k, (y, _) in enumerate(self.WAVE_ROWS):
            rng = random.Random(40 + k)
            row = Image.new("1", (W, 1), 0)
            x = rng.randint(0, 6)
            while x < W:
                n = rng.randint(2, 5 + 2 * k)
                row.paste(1, (x, 0, min(W, x + n), 1))
                x += n + rng.randint(6, 16)
            self.wave_patterns.append(row)

    def draw_sky(self, img: Image.Image, t: float) -> None:
        """The moon (a full disc with a few dark craters) and twinkling stars."""
        d = ImageDraw.Draw(img)
        cx, cy, r = self.MOON
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=1)
        for dx, dy in ((-3, -2), (2, 1), (-1, 3), (3, -3)):     # craters
            img.putpixel((cx + dx, cy + dy), 0)
        img.putpixel((cx + 2, cy + 2), 0)
        for i, (x, y) in enumerate(self.STARS):
            v = math.sin(t * 1.3 + i * 2.1)
            if v > 0.75:
                draw_sparkle(img, x, y, 1)
            elif v > -0.4:
                img.putpixel((x, y), 1)

    def draw_sea(self, img: Image.Image, t: float, energy: float) -> None:
        """Horizon, drifting waves, the moon's shimmering reflection, the tide line."""
        d = ImageDraw.Draw(img)
        d.line((0, self.HORIZON, W - 1, self.HORIZON), fill=1)
        for (y, speed), row in zip(self.WAVE_ROWS, self.wave_patterns):
            off = int(t * speed) % W
            img.paste(1, (-off, y), row)
            img.paste(1, (W - off, y), row)
        # Reflection: short dashes under the moon, wider toward you, flickering.
        f = int(t * 10)
        cx = self.MOON[0]
        for y in range(self.HORIZON + 2, self.SHORE - 2, 2):
            spread = 2 + (y - self.HORIZON) // 2
            for k in range(3):
                if hash01(f, y, k) < 0.55 + 0.4 * min(1.0, energy):
                    x = cx + int((hash01(f, y, k, 9) * 2 - 1) * spread)
                    n = 1 + int(hash01(f, y, k, 5) * 3)
                    d.line((x - n, y, x + n, y), fill=1)
        # Tide line: a wavy foam edge that slowly comes in and goes out.
        base = self.SHORE + 1.5 * math.sin(t * 0.7)
        prev = None
        for x in range(0, W, 2):
            pt = (x, round(base + math.sin(x / 9.0 + t * 1.6)))
            if prev:
                d.line((prev, pt), fill=1)
            prev = pt
        for i in range(4):                                  # bubbles in the foam
            if hash01(int(t * 4), i) < 0.5:
                x = int(hash01(int(t * 4), i, 3) * W)
                img.putpixel((x, round(base) - 2), 1)

    def stage(self, img, t):
        self.draw_sky(img, t)
        self.draw_sea(img, t, self.energy(t))
        s = self.screen_at(t)
        if s is None:
            return
        bright = 1.0
        if t >= s.exit_start and s.end > s.exit_start:          # washed away by the tide
            bright = 1 - (t - s.exit_start) / (s.end - s.exit_start)
        for slot in s.slots:
            age = t - slot.t
            if age < 0:
                break
            paste_faded(img, slot.x, slot.y, slot.img, bright * clamp(age / self.FADE_IN))

    def hud(self, img, t, ui_t, playing, msg):
        if msg:
            return self.msg_hud(img, msg, t, playing)
        for text_img, y in ((self.title_only, 0), (self.artist_only, 8)):
            if text_img is None:
                continue
            w = min(text_img.width, W)
            draw_marquee(img, text_img, (W - w) // 2, y, w, ui_t)
        if playing:
            fill = int(W * clamp(t / self.length))
            if fill:
                img.paste(1, (0, 15, fill, 16))

    def ready(self, img, ui_t):
        self.draw_sky(img, ui_t)
        self.draw_sea(img, ui_t, 0.0)
        blink_prompt(img, ui_t, y=self.TEXT_Y)


# ===========================================================================
# The list of styles
# ===========================================================================

STYLES = {cls.name: cls for cls in (Kinetic, Arcade, Terminal, VHS, Synthwave, LEDSign,
                                     SplitFlap, Script, Poem, Focus, Beach)}


def make_style(name: str, song, motif: str = "eyes") -> Style:
    """Create the style called `name` for `song`.

    Args:
        name: a key of STYLES, e.g. "vhs".
        song: the parsed Song.
        motif: centrepiece for styles that have one (kinetic: eyes/clock/none).
    Returns:
        the Style object, ready for frame(t).
    """
    cls = STYLES[name]
    return cls(song, motif=motif) if cls.motifs else cls(song)