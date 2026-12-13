"""
lyric_styles.py -- the looks of the Desk Buddy lyrics player.

Most styles are night-time places. An animated scene fills the blue area
(rows 16-63), the lyrics sit small where the scene leaves room, and the
yellow band (rows 0-15) shows the song title and the artist:

    city        night skyline: windows flicking on and off with the music, a plane, traffic
    highway     driving toward a city at night: lane lines rushing at you, streetlights passing
    skyscraper  looking down from a rooftop: streets with moving cars, clouds drifting below you
    town        snowy small town: falling snow, chimney smoke, streetlamps, blinking roof lights
    mountains   mountain ridges under a big moon: stars, shooting stars, drifting mist
    beach       a blue moon over the ocean: shimmering reflection, waves, the tide rolling in

And two text styles:

    vhs         camcorder tape: PLAY + tape counter, date stamp, tracking noise
    synthwave   80s: striped sun in the yellow band, grid floor marching to the beat

Each style is a class with a stage() method that draws the blue area for one
moment t of the song. Scene styles get stage() from SceneStyle and only draw
their place in scene(). The Style base class in lyrics_core.py builds the
full frame around them.

To add a place: subclass SceneStyle, set name / label / blurb (and where the
lyrics go with TEXT_ROWS), draw it in scene(img, t, energy), and add the class
to STYLES at the bottom of this file.
"""

from __future__ import annotations

import bisect
import datetime
import math
import random

from PIL import Image, ImageDraw

import pixelfont as pf
from lyrics_core import (BAND_H, FPS, H, STAGE_TOP, W, Slot, Style, blink_prompt, clamp,
                         clock_text, draw_marquee, ease_out, fade, hash01, paste_faded,
                         paste_knockout, render_ttf, trim)

# ===========================================================================
# Small helpers
# ===========================================================================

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


def dot(img: Image.Image, x: float, y: float, value: int = 1) -> None:
    """Set one pixel, quietly skipping it if it's off the screen."""
    x, y = int(round(x)), int(round(y))
    if 0 <= x < W and 0 <= y < H:
        img.putpixel((x, y), value)


def wrap(x: float) -> int:
    """x folded into 0..W-1, so things leaving one side come back on the other."""
    return int(x) % W


# ===========================================================================
# SceneStyle -- what all the night places share
# ===========================================================================

class SceneStyle(Style):
    """Base class for the places: an animated scene with small lyrics on top.

    Settings a scene can change (class attributes):
        TEXT_ROWS  tops of the lyric rows, e.g. (56,) for one row at the bottom
        KNOCKOUT   black border (px) around the letters so the scene never
                   touches them (0 = none)
        ENTRY      how a word arrives: "fade", "rise" (fades in while moving
                   up), "fall" (drifts down) or "slide" (comes in from the right)
        FADE_IN    seconds a word takes to arrive
        EXIT_DUR   seconds the lyrics take to fade away at the end of a screen
    """
    TEXT_ROWS = (56,)
    KNOCKOUT = 1
    ENTRY = "fade"
    FADE_IN = 0.25
    EXIT_DUR = 0.5

    def __init__(self, song):
        super().__init__(song)
        self.screens = self.build_screens(self.word_img, self.TEXT_ROWS, 4, self.word_img,
                                          self.TEXT_ROWS, exit_dur=self.EXIT_DUR)
        self.title_only = pf.render_text(song.title or "DESK BUDDY")
        self.artist_only = pf.render_text(song.artist) if song.artist else None

    @staticmethod
    def word_img(text: str) -> Image.Image:
        """A lyric word in the small pixel font (regular; ~20 letters fit a row)."""
        return pf.render_text(text, False, 1)

    def scene(self, img: Image.Image, t: float, energy: float) -> None:
        """Draw the place at time t. `energy` (0 when quiet, up to 1.5) rises
        when words are sung and on beats; use it to make the scene react."""

    def lyrics_layer(self, t: float):
        """The words on screen at time t, on their own full-screen image (or None)."""
        s = self.screen_at(t)
        if s is None:
            return None
        bright = 1.0
        if t >= s.exit_start and s.end > s.exit_start:
            bright = 1 - (t - s.exit_start) / (s.end - s.exit_start)
        layer = Image.new("1", (W, H), 0)
        for slot in s.slots:
            age = t - slot.t
            if age < 0:
                break
            p = clamp(age / self.FADE_IN)
            x, y = slot.x, slot.y
            if self.ENTRY == "rise":
                y += round(3 * (1 - ease_out(p)))
            elif self.ENTRY == "fall":
                y -= round(3 * (1 - ease_out(p)))
            elif self.ENTRY == "slide":
                x += round(8 * (1 - ease_out(p)))
            paste_faded(layer, x, y, slot.img, bright * p)
        return layer

    def stage(self, img, t):
        self.scene(img, t, self.energy(t))
        layer = self.lyrics_layer(t)
        if layer is not None:
            if self.KNOCKOUT:
                paste_knockout(img, layer, self.KNOCKOUT)
            else:
                img.paste(1, (0, 0), layer)

    def hud(self, img, t, ui_t, playing, msg):
        """Yellow band: title on top, artist underneath (both scroll if long), progress line."""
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
        self.scene(img, ui_t, 0.0)
        layer = Image.new("1", (W, H), 0)
        blink_prompt(layer, ui_t, y=self.TEXT_ROWS[-1])
        if self.KNOCKOUT:
            paste_knockout(img, layer, self.KNOCKOUT)
        else:
            img.paste(1, (0, 0), layer)


def draw_stars(img: Image.Image, stars, t: float, energy: float = 0.0) -> None:
    """Twinkling stars. `stars` is a list of (x, y, phase); brighter ones get a
    little cross. More energy = more of them sparkle."""
    for x, y, ph in stars:
        v = math.sin(t * 1.3 + ph * 6.28)
        if v > 0.8 - 0.3 * min(1.0, energy):
            draw_sparkle(img, x, y, 1)
        elif v > -0.4:
            dot(img, x, y)


def make_stars(seed: int, n: int, y0: int, y1: int):
    """n random star positions between rows y0 and y1 (same every time for a seed)."""
    rng = random.Random(seed)
    return [(rng.randrange(W), rng.randrange(y0, y1), rng.random()) for _ in range(n)]


def draw_moon(img: Image.Image, cx: int, cy: int, r: int, crescent: int = 0) -> None:
    """A full moon with a few craters, or a crescent if `crescent` > 0 (how far
    the shadow disc is shifted right)."""
    d = ImageDraw.Draw(img)
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=1)
    if crescent:
        d.ellipse((cx - r + crescent, cy - r - 1, cx + r + crescent, cy + r - 1), fill=0)
    else:
        for dx, dy in ((-r // 2, -r // 3), (r // 3, r // 5), (-r // 6, r // 2)):
            dot(img, cx + dx, cy + dy, 0)


# ===========================================================================
# CITY -- skyline at night
# ===========================================================================

class City(SceneStyle):
    """A skyline of dark buildings with lit windows. Each window turns on and
    off on its own slow timer, and extra windows light up with the music.
    Antennas blink, a crescent moon and stars hang over it, a plane crosses
    the sky every so often, and car lights stream along the street. The
    lyrics sit on the sidewalk and rise in word by word."""
    name = "city"
    label = "CITY NIGHTS"
    blurb = "night skyline: windows flicking on and off with the music, a plane, traffic below"
    GROUND = 51                    # street level
    TEXT_ROWS = (56,)
    ENTRY = "rise"

    def __init__(self, song):
        super().__init__(song)
        rng = random.Random(21)
        self.back = []                                  # a row of taller far buildings for depth
        x = -4
        while x < W:
            w = rng.randint(10, 20)
            self.back.append((x, x + w, rng.randint(22, 32)))
            x += w + rng.randint(2, 8)
        self.front = []                                 # (x0, x1, top, has_antenna)
        x = 0
        while x < W:
            w = rng.randint(9, 17)
            self.front.append((x, min(W, x + w), rng.randint(28, 44), rng.random() < 0.35))
            x += w + rng.choice((0, 1, 2))
        self.windows = []                               # (x, y, period, phase, chance)
        for x0, x1, top, _ in self.front:
            for wy in range(top + 3, self.GROUND - 2, 3):
                for wx in range(x0 + 2, x1 - 2, 3):
                    self.windows.append((wx, wy, rng.uniform(3, 14), rng.random(), rng.random()))
        self.stars = make_stars(22, 18, 17, 27)
        self.cars = [(rng.uniform(0, W), rng.choice((-1, 1)) * rng.uniform(14, 32)) for _ in range(6)]

    def scene(self, img, t, energy):
        d = ImageDraw.Draw(img)
        draw_stars(img, self.stars, t, energy)
        draw_moon(img, 16, 23, 5, crescent=3)
        px = -12 + (t % 26) / 26 * (W + 24)             # a plane every 26 s
        d.line((round(px) - 3, 20, round(px), 20), fill=1)
        if (t * 1.5) % 1 < 0.25:
            dot(img, round(px) + 2, 20)          # its blinking light
        for x0, x1, top in self.back:                   # far buildings: dotted roof lines only
            for xx in range(max(0, x0), min(W, x1), 2):
                dot(img, xx, top)
        for x0, x1, top, antenna in self.front:         # near buildings: dark with an outline
            d.rectangle((x0, top, x1 - 1, self.GROUND), fill=0, outline=1)
            if antenna:
                ax = (x0 + x1) // 2
                d.line((ax, top - 5, ax, top), fill=1)
                if (t + x0 * 0.13) % 1.4 < 0.3:
                    d.rectangle((ax - 1, top - 6, ax + 1, top - 5), fill=1)
        boost = 0.18 * min(1.0, energy)                 # the music lights extra windows
        for i, (wx, wy, period, phase, chance) in enumerate(self.windows):
            if hash01(i, int(t / period + phase)) < 0.45 + boost * chance:
                d.line((wx, wy, wx + 1, wy), fill=1)
        d.line((0, self.GROUND, W - 1, self.GROUND), fill=1)    # the street
        for x0, v in self.cars:                         # car lights streaming by
            x = wrap(x0 + v * t)
            y = self.GROUND + (2 if v > 0 else 3)
            d.line((x, y, min(W - 1, x + 3), y), fill=1)


# ===========================================================================
# HIGHWAY -- driving toward the city at night
# ===========================================================================

class Highway(SceneStyle):
    """You're in a car driving toward a city on the horizon. The lane dashes
    rush at you (one per beat if the song has a bpm), streetlights on both
    sides grow and slide past, a car's taillights hold steady ahead, oncoming
    headlights flash by now and then, and your car's hood is at the bottom.
    The lyrics float in the sky above the city, sliding in from the right."""
    name = "highway"
    label = "NIGHT DRIVE"
    blurb = "driving toward a city at night: lane lines rushing at you, streetlights passing"
    HZ = 36                        # horizon row (the vanishing point is at x = 64)
    TEXT_ROWS = (18,)
    ENTRY = "slide"

    def __init__(self, song):
        super().__init__(song)
        rng = random.Random(31)
        self.skyline = []                               # little buildings on the horizon
        x = 36
        while x < 92:
            w = rng.randint(3, 7)
            self.skyline.append((x, x + w, self.HZ - rng.randint(4, 10)))
            x += w + rng.randint(0, 2)
        self.lights = [(rng.randrange(x0 + 1, max(x0 + 2, x1 - 1)), rng.randrange(top + 1, self.HZ - 1))
                       for x0, x1, top in self.skyline for _ in range(2)]
        self.stars = make_stars(32, 14, 26, 33)

    def edge(self, y: float, side: int) -> float:
        """x of the road's edge at row y (side -1 = left, +1 = right)."""
        k = (y - self.HZ) / (H - 1 - self.HZ)
        return 64 + side * (2 + k * 56)

    def depth_y(self, depth: float) -> float:
        """Screen row of a point on the road `depth` units away (1 = the bottom of the screen)."""
        return self.HZ + (H - 1 - self.HZ) / depth

    def scene(self, img, t, energy):
        d = ImageDraw.Draw(img)
        draw_stars(img, self.stars, t, energy)
        for x0, x1, top in self.skyline:               # the city ahead
            d.rectangle((x0, top, x1 - 1, self.HZ), fill=0, outline=1)
        for i, (lx, ly) in enumerate(self.lights):
            if hash01(i, int(t / 4)) < 0.7:
                dot(img, lx, ly)
        d.line((0, self.HZ, W - 1, self.HZ), fill=1)
        d.line((self.edge(self.HZ, -1), self.HZ, self.edge(H - 1, -1), H - 1), fill=1)
        d.line((self.edge(self.HZ, 1), self.HZ, self.edge(H - 1, 1), H - 1), fill=1)
        travel = self.beats(t)                          # how far we've driven (1 dash per beat)
        frac = travel % 1.0
        for j in range(1, 9):                           # centre dashes coming toward us
            near, far = j - frac, j - frac + 0.45
            if near > 0.6:
                d.line((64, round(self.depth_y(far)), 64, round(self.depth_y(near))), fill=1)
        pfrac = (travel / 2) % 1.0                      # streetlights, one pair every 2 beats
        for j in range(1, 6):
            depth = (j - pfrac) * 1.6
            if depth < 0.7:
                continue
            y = self.depth_y(depth)
            if y > H + 10:
                continue
            tall = 22 / depth
            for side in (-1, 1):
                x = self.edge(y, side) + side * 3 / depth
                d.line((round(x), round(y), round(x), round(y - tall)), fill=1)
                arm = round(x - side * 4 / depth)
                d.line((round(x), round(y - tall), arm, round(y - tall)), fill=1)
                dot(img, arm, round(y - tall) + 1)
        ahead = 3.2 + 0.6 * math.sin(t * 0.35)          # a car ahead in our lane
        y = round(self.depth_y(ahead))
        cx = (64 + self.edge(y, 1)) / 2
        gap = max(1, round(5 / ahead))
        for x in (round(cx - gap), round(cx + gap)):
            dot(img, x, y)
        k = (t % 7.0) / 1.6                             # oncoming headlights every 7 s
        if k < 1:
            depth = 9 - 8.3 * k
            y = round(self.depth_y(depth))
            cx = (64 + self.edge(y, -1)) / 2
            gap = max(1, round(5 / depth))
            for x in (round(cx - gap), round(cx + gap)):
                d.rectangle((x - (depth < 2), y - (depth < 2), x, y), fill=1)
        d.chord((14, 56, 114, 76), 180, 360, fill=0, outline=1)   # our car's hood


# ===========================================================================
# SKYSCRAPER -- looking down from the roof
# ===========================================================================

class Skyscraper(SceneStyle):
    """Standing on a rooftop, looking down. The city below is a grid of
    streets and rooftops that slowly slides past, with car lights crawling
    along the streets, traffic lights blinking at the corners, a helipad here
    and there, and thin clouds drifting between you and the street. Your
    roof's railing is in front; the lyrics are on the roof floor."""
    name = "skyscraper"
    label = "SKYSCRAPER VIEW"
    blurb = "looking down from a rooftop: streets with moving cars, clouds drifting below you"
    BX, BY, SW = 34, 22, 5         # block pitch across, block pitch down, street width
    LEDGE = 50                     # top of the railing
    TEXT_ROWS = (56,)
    PAN = (3.0, 1.2)               # how fast the city drifts (px per second, x and y)

    def __init__(self, song):
        super().__init__(song)
        self.clouds = [(0.0, 26, 34, 7, 7.0), (70.0, 38, 28, 6, 9.5)]   # (x, y, w, h, speed)

    def block(self, img, d, sx, sy, i, j, t):
        """Rooftops inside one city block whose top-left is at screen (sx, sy)."""
        w, h = self.BX - self.SW, self.BY - self.SW
        n = 1 + int(hash01(i, j, 1) * 2)
        if n == 1:
            rects = [(sx + 1, sy + 1, sx + w - 2, sy + h - 2)]
        else:
            cut = sx + 4 + int(hash01(i, j, 2) * (w - 8))
            rects = [(sx + 1, sy + 1, cut - 1, sy + h - 2), (cut + 1, sy + 1, sx + w - 2, sy + h - 2)]
        for k, (x0, y0, x1, y1) in enumerate(rects):
            d.rectangle((x0, y0, x1, y1), outline=1)
            if hash01(i, j, k, 3) < 0.15 and x1 - x0 > 9:          # a helipad
                cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
                d.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), outline=1)
                d.line((cx - 1, cy - 1, cx - 1, cy + 1), fill=1)      # a tiny "H"
                d.line((cx + 1, cy - 1, cx + 1, cy + 1), fill=1)
                dot(img, cx, cy)
            else:                                                  # rooftop units
                for m in range(2):
                    ux = x0 + 2 + int(hash01(i, j, k, m) * max(1, x1 - x0 - 4))
                    uy = y0 + 2 + int(hash01(i, j, k, m, 7) * max(1, y1 - y0 - 4))
                    dot(img, ux, uy)
            if hash01(i, j, k, 9) < 0.3 and (t + k) % 1.2 < 0.2:   # a blinking warning light
                dot(img, x1, y0)

    def scene(self, img, t, energy):
        d = ImageDraw.Draw(img)
        top, bottom = STAGE_TOP, self.LEDGE - 1
        ox, oy = t * self.PAN[0], t * self.PAN[1]       # how far the city has drifted
        i0, j0 = int(ox // self.BX), int(oy // self.BY)
        for i in range(i0 - 1, i0 + W // self.BX + 2):  # blocks, streets and cars
            sx = round(i * self.BX - ox)
            for j in range(j0 - 1, j0 + (bottom - top) // self.BY + 2):
                sy = round(j * self.BY - oy) + top
                self.block(img, d, sx, sy, i, j, t)
                cx, cy = sx + self.BX - self.SW // 2 - 1, sy + self.BY - self.SW // 2 - 1
                if (t + hash01(i, j) * 3) % 3 < 1.5:     # traffic light at the corner
                    dot(img, cx, cy)
            vx = sx + self.BX - self.SW                 # cars on this street (down and up)
            for k, (lane, v) in enumerate(((1, 9.0), (3, -7.0))):
                for c in range(3):
                    pos = (hash01(i, k, c) * 120 + v * t) % 120
                    y = round(pos + top - (oy % 120))
                    y = (y - top) % 120 + top
                    if top <= y <= bottom:
                        d.line((vx + lane, y, vx + lane, min(bottom, y + 1)), fill=1)
        for j in range(j0 - 1, j0 + (bottom - top) // self.BY + 2):
            hy = round(j * self.BY - oy) + top + self.BY - self.SW
            for k, (lane, v) in enumerate(((1, 11.0), (3, -8.0))):
                for c in range(4):
                    pos = (hash01(j, k, c, 5) * 160 + v * t) % 160
                    x = round(pos - (ox % 160))
                    x = x % 160
                    if 0 <= x < W and top <= hy + lane <= bottom:
                        d.line((x, hy + lane, min(W - 1, x + 1), hy + lane), fill=1)
        for x0, y, w, h, speed in self.clouds:          # thin clouds drifting below you
            cloud = Image.new("1", (W, H), 0)
            cxp = (x0 + speed * t) % (W + w) - w
            ImageDraw.Draw(cloud).ellipse((cxp, y, cxp + w, y + h), fill=1)
            ImageDraw.Draw(cloud).ellipse((cxp + w * 0.3, y - 3, cxp + w * 0.8, y + h - 2), fill=1)
            img.paste(0, (0, 0), fade(cloud, 0.55))
            img.paste(1, (0, 0), fade(cloud, 0.22))
        img.paste(0, (0, self.LEDGE, W, H))             # our roof
        d.line((0, self.LEDGE, W - 1, self.LEDGE), fill=1)          # railing
        for x in range(2, W, 9):
            d.line((x, self.LEDGE, x, self.LEDGE + 3), fill=1)
        d.line((0, self.LEDGE + 3, W - 1, self.LEDGE + 3), fill=1)  # edge of the roof


# ===========================================================================
# TOWN -- snowy small town
# ===========================================================================

class Town(SceneStyle):
    """A little street on a snowy night: houses with warm lit windows, smoke
    curling from the chimneys, streetlamps throwing soft light on the snow,
    a string of roof lights blinking with the beat, snow falling over
    everything. The lyrics drift down onto the snow like flakes."""
    name = "town"
    label = "SNOWY TOWN"
    blurb = "snowy small town: falling snow, chimney smoke, streetlamps, blinking roof lights"
    GROUND = 50
    TEXT_ROWS = (56,)
    ENTRY = "fall"

    def __init__(self, song):
        super().__init__(song)
        rng = random.Random(41)
        self.houses = []                                # (x0, x1, wall_top, roof_peak, chimney_x)
        x = 3
        while x < W - 14:
            w = rng.randint(14, 20)
            wall = self.GROUND - rng.randint(8, 11)
            self.houses.append((x, x + w, wall, wall - rng.randint(6, 8), x + rng.randint(3, w - 5)))
            x += w + rng.randint(7, 12)
        self.lamps = [(h[1] + (self.houses[k + 1][0] - h[1]) // 2 if k + 1 < len(self.houses) else W - 3)
                      for k, h in enumerate(self.houses)]
        self.flakes = [(rng.uniform(0, W), rng.uniform(0, 48), rng.uniform(5, 10), rng.random())
                       for _ in range(34)]
        self.stars = make_stars(42, 12, 17, 30)
        self.lit_house = rng.randrange(len(self.houses))

    def scene(self, img, t, energy):
        d = ImageDraw.Draw(img)
        draw_stars(img, self.stars, t, energy)
        draw_moon(img, 112, 22, 5, crescent=3)
        for k, (x0, x1, wall, peak, chx) in enumerate(self.houses):
            mid = (x0 + x1) // 2
            d.rectangle((chx, peak + 1, chx + 2, wall - 2), fill=0, outline=1)    # chimney
            d.polygon(((x0 - 2, wall), (mid, peak), (x1 + 1, wall)), fill=0, outline=1)  # roof
            d.rectangle((x0, wall, x1 - 1, self.GROUND), fill=0, outline=1)      # walls
            d.rectangle((mid - 1, self.GROUND - 5, mid + 1, self.GROUND), outline=1)    # door
            for wx in (x0 + 3, x1 - 7):                                          # windows
                if hash01(k, wx, int(t / 9)) < 0.85:
                    d.rectangle((wx, wall + 2, wx + 3, wall + 5), fill=1)
                    dot(img, wx + 1, wall + 3, 0)
                    dot(img, wx + 2, wall + 4, 0)
            if k == self.lit_house:                     # roof lights blinking on the beat
                on = int(self.beats(t)) % 2
                for i, x in enumerate(range(x0 - 1, x1 + 1, 2)):
                    if i % 2 == on:
                        dot(img, x, wall + 1)
            for p in range(6):                          # chimney smoke rising and drifting
                a = (t * 0.45 + p / 6 + k * 0.17) % 1.0
                sx = round(chx + 1 + a * 6 + math.sin(a * 7 + k) * 1.5)
                sy = round(peak - a * 16)
                if sy > STAGE_TOP and hash01(k, p, int(t * 3)) > a * 0.6:
                    dot(img, sx, sy)
                    if a < 0.3:
                        dot(img, sx + 1, sy)
        for lx in self.lamps:                           # streetlamps and their glow
            top = self.GROUND - 15
            d.line((lx, top, lx, self.GROUND), fill=1)
            d.rectangle((lx - 1, top - 1, lx + 1, top), fill=1)
            cone = Image.new("1", (W, H), 0)
            ImageDraw.Draw(cone).polygon(((lx - 1, top + 1), (lx + 1, top + 1),
                                          (lx + 7, self.GROUND), (lx - 7, self.GROUND)), fill=1)
            img.paste(1, (0, 0), fade(cone, 0.2 + 0.05 * math.sin(t * 9 + lx)))
        prev = None                                     # the snowy ground
        for x in range(0, W, 3):
            pt = (x, self.GROUND + round(math.sin(x / 11.0) * 0.8))
            if prev:
                d.line((prev, pt), fill=1)
            prev = pt
        for x0, y0, speed, ph in self.flakes:           # snow falling, swaying a little
            y = STAGE_TOP + (y0 + speed * t) % (H - STAGE_TOP)
            x = wrap(x0 + 1.5 * math.sin(t * 0.9 + ph * 6.28) + 2 * t)
            dot(img, x, int(y))


# ===========================================================================
# MOUNTAINS -- ridges under a big moon
# ===========================================================================

class Mountains(SceneStyle):
    """Two ridges of pointed peaks under a big moon and a sky full of stars.
    The view drifts slowly, so the near ridge passes faster than the far one
    (and the moon slips behind the far peaks); the peaks have snowy tips and
    hatched shadow sides; mist drifts between the ridges; a shooting star
    crosses every few seconds. The lyrics fade in slowly at the bottom."""
    name = "mountains"
    label = "MOUNTAIN MOON"
    blurb = "mountain ridges under a big moon: stars, shooting stars, drifting mist"
    TEXT_ROWS = (56,)
    FADE_IN = 0.4
    LOOP = 256                     # the ridges repeat every LOOP pixels as the view drifts

    def __init__(self, song):
        super().__init__(song)
        self.stars = make_stars(51, 34, 17, 40)
        rng = random.Random(53)
        # Each ridge is a list of peaks: (centre x, height, half-width).
        self.far = self.make_peaks(rng, gap=(26, 40), height=(9, 19), half=(14, 22))
        self.near = self.make_peaks(rng, gap=(38, 56), height=(6, 12), half=(16, 26))
        mist = Image.new("1", (W * 2, 6), 0)            # a long blobby strip of mist
        md = ImageDraw.Draw(mist)
        for _ in range(7):
            x = rng.randrange(0, W * 2)
            md.ellipse((x, rng.randrange(0, 2), x + rng.randint(18, 36), rng.randrange(4, 6)), fill=1)
        self.mist = mist

    def make_peaks(self, rng, gap, height, half):
        """Random peaks spaced `gap` apart around the LOOP."""
        peaks, x = [], 0
        while x < self.LOOP:
            peaks.append((x, rng.randint(*height), rng.randint(*half)))
            x += rng.randint(*gap)
        return peaks

    def ridge_rows(self, peaks, base: int, shift: float):
        """For every screen column: (row of the ridge line, which side of its
        peak it's on: +1 = right/shadow side, -1 = left), with the view
        shifted `shift` px."""
        out = []
        for x in range(W):
            wx = (x + shift) % self.LOOP
            best, side = 0.0, -1
            for c, h, hw in peaks:
                dx = (wx - c + self.LOOP / 2) % self.LOOP - self.LOOP / 2   # distance, wrapping around
                v = h * (1 - abs(dx) / hw)
                if v > best:
                    best, side = v, (1 if dx > 0 else -1)
            out.append((round(base - best), side, best))
        return out

    def draw_ridge(self, img, d, rows, snow_from: float) -> None:
        """Dark below the outline, a snowy tip on high points, hatching on shadow sides."""
        for x, (y, side, height) in enumerate(rows):
            d.line((x, y, x, H - 1), fill=0)
            dot(img, x, y)
            if height >= snow_from:                     # snow: 2 px under the line near the top
                d.line((x, y, x, y + 2), fill=1)
            elif side > 0:                              # shadow side: diagonal hatching
                for k in range(2, 9):
                    if (x + k) % 3 == 0:
                        dot(img, x, y + k)

    def scene(self, img, t, energy):
        d = ImageDraw.Draw(img)
        draw_stars(img, self.stars, t, energy)
        k = (t % 6.5) / 0.7                             # a shooting star every 6.5 s
        if k < 1:
            sx, sy = 20 + int(hash01(int(t / 6.5)) * 60) + k * 30, 18 + k * 9
            d.line((round(sx - 6), round(sy - 2), round(sx), round(sy)), fill=1)
        draw_moon(img, 94, 26, 8)
        self.draw_ridge(img, d, self.ridge_rows(self.far, 44, t * 1.5), 13)
        off = int(t * 6) % W                            # mist drifting between the ridges
        mist = Image.new("1", (W, H), 0)
        mist.paste(self.mist.crop((off, 0, off + W, 6)), (0, 43))
        img.paste(1, (0, 0), fade(mist, 0.18))
        self.draw_ridge(img, d, self.ridge_rows(self.near, 53, t * 4.0), 10)


# ===========================================================================
# BEACH -- a moonlit ocean
# ===========================================================================

class Beach(SceneStyle):
    """Night at the beach. A full blue moon hangs over the ocean with stars
    twinkling around it; its reflection shimmers on the water (brighter on
    the beat); waves drift across; the tide line rolls in and out. The lyrics
    sit on the sand at the bottom and fade in word by word, then fade away
    like they're washed off."""
    name = "beach"
    label = "MOONLIT BEACH"
    blurb = "a blue moon over the ocean at night; lyrics fade in on the sand at the bottom"
    MOON = (100, 25, 7)            # centre x, centre y, radius
    HORIZON = 34                   # where the sky meets the sea
    WAVE_ROWS = ((37, 3), (40, 5), (44, 8))   # (row, speed px/s): closer rows move faster
    SHORE = 49                     # average tide line
    TEXT_ROWS = (55,)              # top of the lyric row on the sand
    KNOCKOUT = 0
    FADE_IN, EXIT_DUR = 0.25, 0.5
    STARS = ((8, 19), (22, 27), (37, 18), (51, 24), (66, 20), (79, 29), (116, 18), (123, 30), (30, 31))

    def __init__(self, song):
        super().__init__(song)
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

    @staticmethod
    def word_img(text: str) -> Image.Image:
        """Beach words are bold (regular if a word is too wide)."""
        return fit_word(text, (lambda x: pf.render_text(x, True, 1),
                               lambda x: pf.render_text(x, False, 1)))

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

    def scene(self, img, t, energy):
        self.draw_sky(img, t)
        self.draw_sea(img, t, energy)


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
# The list of styles
# ===========================================================================

STYLES = {cls.name: cls for cls in (City, Highway, Skyscraper, Town, Mountains, Beach, VHS, Synthwave)}


def make_style(name: str, song) -> Style:
    """Create the style called `name` (a key of STYLES) for `song`.

    Returns:
        the Style object, ready for frame(t).
    """
    return STYLES[name](song)
