"""
pixelfont.py -- a tiny 5 x 7 pixel font for 1-bit screens like the SSD1306.

Why not a normal TrueType font? At 7 pixels tall, TrueType letters get
"rounded" onto the pixel grid and turn into mush on a 1-bit screen (there's
no grey to smooth the edges). A pixel font is drawn on the grid to begin
with, so every letter is crisp. It's also plain data, so the same table can
be copied into the ESP32 firmware later.

The font is capitals only: lowercase letters are drawn as capitals, which is
also the look of the lyric video we're copying. It's proportional: each
glyph is as wide as its rows below (an "I" is 3 px wide, an "M" is 5 px),
with 1 px of space between letters.

Main functions:
    text_width(text, bold=False, scale=1) -> width in pixels
    render_text(text, bold=False, scale=1) -> a mode "1" PIL image of the text
    draw_text(image, x, y, text, bold=False, scale=1, fill=1) -> x after the text
    render_mono(text, bold=False, cell=6) -> same, but every letter in a fixed-width slot
"""

from __future__ import annotations

from functools import lru_cache

from PIL import Image, ImageChops

HEIGHT = 7        # every glyph is 7 rows tall
SPACING = 1       # empty columns between two letters
SPACE_WIDTH = 3   # width of " "

# Each glyph is 7 strings (top row first). "#" = lit pixel, "." = dark.
# All rows of one glyph have the same length; that length is the glyph width.
GLYPHS: dict[str, tuple[str, ...]] = {
    "A": (".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "B": ("####.", "#...#", "#...#", "####.", "#...#", "#...#", "####."),
    "C": (".###.", "#...#", "#....", "#....", "#....", "#...#", ".###."),
    "D": ("####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."),
    "E": ("#####", "#....", "#....", "####.", "#....", "#....", "#####"),
    "F": ("#####", "#....", "#....", "####.", "#....", "#....", "#...."),
    "G": (".###.", "#...#", "#....", "#.###", "#...#", "#...#", ".####"),
    "H": ("#...#", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "I": ("###", ".#.", ".#.", ".#.", ".#.", ".#.", "###"),
    "J": ("..###", "...#.", "...#.", "...#.", "...#.", "#..#.", ".##.."),
    "K": ("#...#", "#..#.", "#.#..", "##...", "#.#..", "#..#.", "#...#"),
    "L": ("#....", "#....", "#....", "#....", "#....", "#....", "#####"),
    "M": ("#...#", "##.##", "#.#.#", "#.#.#", "#...#", "#...#", "#...#"),
    "N": ("#...#", "#...#", "##..#", "#.#.#", "#..##", "#...#", "#...#"),
    "O": (".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "P": ("####.", "#...#", "#...#", "####.", "#....", "#....", "#...."),
    "Q": (".###.", "#...#", "#...#", "#...#", "#.#.#", "#..#.", ".##.#"),
    "R": ("####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"),
    "S": (".####", "#....", "#....", ".###.", "....#", "....#", "####."),
    "T": ("#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."),
    "U": ("#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "V": ("#...#", "#...#", "#...#", "#...#", "#...#", ".#.#.", "..#.."),
    "W": ("#...#", "#...#", "#...#", "#.#.#", "#.#.#", "#.#.#", ".#.#."),
    "X": ("#...#", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "#...#"),
    "Y": ("#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."),
    "Z": ("#####", "....#", "...#.", "..#..", ".#...", "#....", "#####"),
    "0": (".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."),
    "1": (".#.", "##.", ".#.", ".#.", ".#.", ".#.", "###"),
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
    "3": ("#####", "...#.", "..#..", "...#.", "....#", "#...#", ".###."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": ("..##.", ".#...", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "...#.", ".##.."),
    ".": (".", ".", ".", ".", ".", ".", "#"),
    ",": ("..", "..", "..", "..", "..", ".#", "#."),
    "'": ("#", "#", ".", ".", ".", ".", "."),
    '"': ("#.#", "#.#", "...", "...", "...", "...", "..."),
    "!": ("#", "#", "#", "#", "#", ".", "#"),
    "?": (".###.", "#...#", "....#", "...#.", "..#..", ".....", "..#.."),
    "-": ("...", "...", "...", "###", "...", "...", "..."),
    ":": (".", ".", "#", ".", ".", "#", "."),
    ";": ("..", "..", ".#", "..", "..", ".#", "#."),
    "(": (".#", "#.", "#.", "#.", "#.", "#.", ".#"),
    ")": ("#.", ".#", ".#", ".#", ".#", ".#", "#."),
    "/": ("....#", "...#.", "...#.", "..#..", ".#...", ".#...", "#...."),
    "+": (".....", "..#..", "..#..", "#####", "..#..", "..#..", "....."),
    "&": (".##..", "#..#.", "#.#..", ".#...", "#.#.#", "#..#.", ".##.#"),
    "%": ("##..#", "##..#", "...#.", "..#..", ".#...", "#..##", "#..##"),
    "#": (".#.#.", "#####", ".#.#.", ".#.#.", ".#.#.", "#####", ".#.#."),
    "*": (".....", "#.#.#", ".###.", "#####", ".###.", "#.#.#", "....."),
    "~": (".....", ".....", ".#...", "#.#.#", "...#.", ".....", "....."),
    "<": ("...#", "..#.", ".#..", "#...", ".#..", "..#.", "...#"),
    ">": ("#...", ".#..", "..#.", "...#", "..#.", ".#..", "#..."),
    "=": ("....", "....", "####", "....", "####", "....", "...."),
    "_": ("....", "....", "....", "....", "....", "....", "####"),
    "[": ("###", "#..", "#..", "#..", "#..", "#..", "###"),
    "]": ("###", "..#", "..#", "..#", "..#", "..#", "###"),
    "$": ("..#..", ".####", "#.#..", ".###.", "..#.#", "####.", "..#.."),
    "@": (".###.", "#...#", "#.###", "#.#.#", "#.###", "#....", ".###."),
    # Not ASCII, but handy on a music screen: an eighth note.
    "♪": ("..##", "..#.", "..#.", "..#.", ".##.", "###.", ".#.."),
    # Symbols used by the lyric styles (play button, hearts, blocks).
    "▶": ("#....", "##...", "###..", "####.", "###..", "##...", "#...."),
    "◀": ("....#", "...##", "..###", ".####", "..###", "...##", "....#"),
    "▼": (".....", ".....", "#####", ".###.", "..#..", ".....", "....."),
    "♥": (".....", ".#.#.", "#####", "#####", ".###.", "..#..", "....."),
    "♡": (".....", ".#.#.", "#.#.#", "#...#", ".#.#.", "..#..", "....."),
    "●": (".....", ".###.", "#####", "#####", "#####", ".###.", "....."),
    "■": (".....", "#####", "#####", "#####", "#####", "#####", "....."),
    "□": (".....", "#####", "#...#", "#...#", "#...#", "#####", "....."),
}

# Characters people type that we draw with a glyph we already have.
ALIASES = {
    "’": "'", "‘": "'", "`": "'", "´": "'",   # curly / odd apostrophes
    "“": '"', "”": '"',                            # curly double quotes
    "–": "-", "—": "-",                            # en dash, em dash
    "…": "...",                                          # ellipsis character
    "♫": "♪", "♬": "♪",                            # other note symbols
    "{": "(", "}": ")",
}


def normalize(text: str) -> str:
    """Make a string drawable: capitals, aliases swapped in, accents removed.

    Args:
        text: any string, e.g. "Don’t stop".
    Returns:
        a string where every character has a glyph (unknown ones become "?"),
        e.g. "DON'T STOP".
    """
    import unicodedata
    out = []
    for ch in text:
        ch = ALIASES.get(ch, ch)
        for c in ch:                                   # an alias can be several chars
            if c != "♪":
                c = c.upper()
            if c == " " or c in GLYPHS:
                out.append(c)
                continue
            # "É" -> "E" + accent mark; keep the plain letter if we have it.
            base = unicodedata.normalize("NFKD", c)[:1].upper()
            out.append(base if base in GLYPHS else "?")
    return "".join(out)


@lru_cache(maxsize=None)
def glyph_image(ch: str, bold: bool = False) -> Image.Image:
    """Turn one glyph's strings into a small mode "1" image (cached).

    Args:
        ch: one character that is a key of GLYPHS.
        bold: if True, the glyph is drawn twice, the second copy shifted one
            pixel right ("smeared"), which makes every stroke 2 px wide and
            the glyph 1 px wider.
    Returns:
        a PIL image, width = glyph width (+1 if bold), height = 7.
    """
    rows = GLYPHS[ch]
    w = len(rows[0])
    img = Image.new("1", (w + (1 if bold else 0), HEIGHT), 0)
    px = img.load()
    for y, row in enumerate(rows):
        for x, c in enumerate(row):
            if c == "#":
                px[x, y] = 1
    if bold:
        img = ImageChops.logical_or(img, ImageChops.offset(img, 1, 0))
    return img


def text_width(text: str, bold: bool = False, scale: int = 1) -> int:
    """How many pixels wide `text` will be when drawn.

    Args:
        text: the string (it is normalized first, so lowercase is fine).
        bold: measure the bold version.
        scale: 1 for 7 px tall letters, 2 for 14 px, and so on.
    Returns:
        the width in pixels (0 for an empty string). No spacing is added
        after the last letter.
    """
    text = normalize(text)
    if not text:
        return 0
    w = 0
    for ch in text:
        w += SPACE_WIDTH if ch == " " else glyph_image(ch, bold).width
        w += SPACING
    return (w - SPACING) * scale


def draw_text(image: Image.Image, x: int, y: int, text: str, bold: bool = False,
              scale: int = 1, fill: int = 1) -> int:
    """Draw `text` onto a mode "1" image with its top-left corner at (x, y).

    Letters that fall partly off the image are clipped, so it's fine to draw
    text that is sliding in or out.

    Args:
        image: the PIL image to draw on (mode "1").
        x, y: top-left corner of the first letter, in pixels.
        text: the string to draw.
        bold: use the 2-px-stroke version.
        scale: pixel size multiplier (2 makes each font pixel a 2x2 block).
        fill: 1 = light the pixels, 0 = turn them off (to "cut" text out).
    Returns:
        the x position just after the last letter (handy for drawing more
        text after it).
    """
    for ch in normalize(text):
        if ch == " ":
            x += (SPACE_WIDTH + SPACING) * scale
            continue
        g = glyph_image(ch, bold)
        if scale != 1:
            g = g.resize((g.width * scale, g.height * scale), Image.NEAREST)
        image.paste(fill, (x, y), g)   # paste the colour `fill` through the glyph mask
        x += g.width + SPACING * scale
    return x - SPACING * scale


@lru_cache(maxsize=512)
def render_text(text: str, bold: bool = False, scale: int = 1) -> Image.Image:
    """Draw `text` into its own image that is exactly as big as the text.

    Cached, so drawing the same word every frame costs nothing after the
    first time.

    Args:
        text, bold, scale: same as draw_text().
    Returns:
        a mode "1" image, text_width(...) x (7 * scale) pixels (at least 1 px wide).
    """
    w = max(1, text_width(text, bold, scale))
    img = Image.new("1", (w, HEIGHT * scale), 0)
    draw_text(img, 0, 0, text, bold, scale)
    return img


@lru_cache(maxsize=512)
def render_mono(text: str, bold: bool = False, cell: int = 6) -> Image.Image:
    """Draw `text` monospaced: every character gets the same `cell`-pixel slot.

    That's how terminals look (an "I" takes as much room as an "M"), and it
    lets you put character number n at x = n * cell.
    Args:
        text: the string (normalized first).
        bold: use the bold glyphs (then use cell=7 so they don't touch).
        cell: slot width in pixels, including the 1 px gap.
    Returns:
        a mode "1" image, len(text) * cell - 1 pixels wide, 7 tall.
    """
    text = normalize(text)
    img = Image.new("1", (max(1, len(text) * cell - 1), HEIGHT), 0)
    for i, ch in enumerate(text):
        if ch != " ":
            g = glyph_image(ch, bold)
            img.paste(1, (i * cell + (cell - 1 - g.width) // 2, 0), g)   # centre the glyph in its slot
    return img
