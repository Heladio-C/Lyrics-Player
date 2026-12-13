# Lyrics Player

Animated, synced song lyrics on a 0.96" two-tone OLED, driven by a Raspberry Pi.
Part of the Desk Buddy project.

Pick a style and the screen becomes a little night scene (a city skyline, a
highway drive, a snowy town, mountains under the moon...) with the lyrics
appearing word by word in time with the song. The yellow strip at the top
shows the song title and artist.

To see every style side by side without the screen, render a preview video:
`python tools/oled_lyrics.py --demo --preview-all out/all_places.mp4`

---

## Contents

- [Hardware](#hardware)
- [Setup](#setup)
- [Quick start](#quick-start)
- [Styles](#styles)
- [Keys while playing](#keys-while-playing)
- [Command-line options](#command-line-options)
- [Adding your own song](#adding-your-own-song)
- [The .lrc lyrics format](#the-lrc-lyrics-format)
- [Preview videos](#preview-videos)
- [How the code is organised](#how-the-code-is-organised)
- [Adding a new style](#adding-a-new-style)
- [Troubleshooting](#troubleshooting)
- [Fonts and licenses](#fonts-and-licenses)

---

## Hardware

| Part | Notes |
|---|---|
| Raspberry Pi 5 | Any Pi with I2C should work |
| 0.96" SSD1306 OLED, 128 x 64, I2C | The yellow/blue two-tone version: rows 0-15 are yellow, rows 16-63 are blue |
| 4 jumper wires | Female-female, or male-female through a breadboard |
| Speaker (optional) | USB or Bluetooth, only if you want the Pi to play the song too |

### Wiring

| OLED pin | Pi pin |
|---|---|
| VCC | Pin 1 (3.3 V) |
| GND | Pin 6 (GND) |
| SCL | Pin 5 (GPIO 3, SCL) |
| SDA | Pin 3 (GPIO 2, SDA) |

The screen's I2C address is `0x3C`.

---

## Setup

On the Pi:

```bash
# 1. Turn on I2C
sudo raspi-config nonint do_i2c 0

# 2. Run the I2C bus at 400 kHz (faster frames): add this line under [all]
sudo nano /boot/firmware/config.txt
#    dtparam=i2c_arm_baudrate=400000
sudo reboot

# 3. Check the screen is found (you should see 3c in the grid)
sudo apt install -y i2c-tools
i2cdetect -y 1

# 4. Python environment
python3 -m venv ~/buddy-env
source ~/buddy-env/bin/activate
pip install luma.oled          # also installs Pillow

# 5. Get the code
git clone <your repo url> ~/Lyrics-Player
cd ~/Lyrics-Player
```

Optional extras:

```bash
sudo apt install -y mpv        # to play audio with --audio
sudo apt install -y ffmpeg     # to save .mp4 previews (.gif works without it)
```

On a Mac or laptop you only need `pip install pillow` (plus ffmpeg for .mp4)
to render preview videos. The OLED itself only works on the Pi.

---

## Quick start

From the repo root, with the venv active (`source ~/buddy-env/bin/activate`):

```bash
python tools/oled_lyrics.py --demo                      # demo song, city style
python tools/oled_lyrics.py --demo --style mountains    # pick a style
python tools/oled_lyrics.py --list-styles               # see all styles
```

The screen shows **PRESS SPACE**. Press space at the same moment you press play
on the music (on your phone, laptop, anything). Press `s` to flip through the
styles while it plays, and `q` to quit.

---

## Styles

| Style | What you see |
|---|---|
| `city` *(default)* | Night skyline. Windows flick on and off and light up with the music, antennas blink, a plane crosses, car lights stream along the street. Lyrics rise in on the sidewalk. |
| `highway` | Driving toward a city at night. Lane dashes rush at you on the beat, streetlights pass, taillights ahead, oncoming headlights, your car's hood at the bottom. Lyrics slide in across the sky. |
| `skyscraper` | Looking down from a rooftop. The city grid drifts below with cars, traffic lights, helipads and clouds passing under you. Lyrics on the roof floor. |
| `town` | Snowy small town. Falling snow, chimney smoke, glowing streetlamps, roof lights blinking on the beat. Lyrics drift down onto the snow. |
| `mountains` | Pointed peaks with snowy tips under a big moon, stars, shooting stars, drifting mist. Lyrics fade in slowly. |
| `beach` | A blue moon over the ocean. Shimmering reflection, drifting waves, the tide rolling in. Lyrics fade in on the sand. |
| `vhs` | Camcorder tape. PLAY and a tape counter, date stamp, tracking noise rolling through. Big chunky subtitles. |
| `synthwave` | 80s retro. A striped sun in the yellow band, a grid floor marching to the beat, neon text flickering on. |

Every style reacts to the song: things move more when words are sung, and if
the song has a tempo (`[bpm:]` in the file or `--bpm`), effects lock to the beat.

---

## Keys while playing

| Key | Action |
|---|---|
| `space` | Play / pause (and start, on the PRESS SPACE screen) |
| `s` / `S` | Next / previous style |
| `.` | Lyrics 0.1 s **earlier** (use if they lag behind the music) |
| `,` | Lyrics 0.1 s **later** (use if they run ahead) |
| `[` / `]` | Jump back / ahead 5 seconds |
| `r` | Restart from the beginning |
| `i` | Invert the screen (lit background, dark letters) |
| `h` | Print the key list |
| `q` | Quit |

When you quit after using `.` or `,`, the player prints a line like
`tip: add [offset:+300] to the .lrc header`. Paste that into the file and the
sync fix is saved.

---

## Command-line options

```
python tools/oled_lyrics.py [song.lrc] [options]
```

| Option | What it does |
|---|---|
| `song.lrc` | The lyrics file to play |
| `--demo` | Play `songs/demo.lrc` |
| `--style NAME` | Starting style (default `city`) |
| `--list-styles` | List the styles and quit |
| `--audio FILE` | Also play this audio file through the Pi (needs mpv, ffplay or cvlc). Starts right away. |
| `--start SECONDS` | Start this far into the song |
| `--loop` | Start over when the song ends |
| `--no-wait` | Start immediately instead of waiting for space |
| `--invert` | Lit background, dark letters |
| `--bpm N` | Tempo for beat effects (overrides `[bpm:]` in the file) |
| `--title TEXT` / `--artist TEXT` | Override the title / artist in the yellow band |
| `--stats` | Print draw time, send time and frames per second every 5 s |
| `--tap FILE.txt` | Make a timing file by tapping along (see below) |
| `--out FILE.lrc` | Where `--tap` saves (default: next to the .txt) |
| `--preview OUT` | Render `--style` to a video instead of using the screen |
| `--preview-all OUT` | Render every style side by side into one video |
| `--fps N` | Preview frame rate (default 30 for .mp4, 15 for .gif) |

Options combine, for example:

```bash
python tools/oled_lyrics.py songs/mysong.lrc --style highway --bpm 92 --stats
```

---

## Adding your own song

You need a `.lrc` file: the lyrics with a timestamp on each line. The easiest
way to make one is **tap mode**.

1. Write the lyrics into a text file, one line per row:

   ```bash
   nano songs/mysong.txt
   ```

2. Start tap mode:

   ```bash
   python tools/oled_lyrics.py --tap songs/mysong.txt --out songs/mysong.lrc \
       --title "Song Title" --artist "Artist" --bpm 90
   ```

3. Press **space** the moment you start the music, then press **space** at the
   start of every line as it's sung. The OLED shows the next line coming up.

   | Key | In tap mode |
   |---|---|
   | `space` | Start the clock / time the next line / end the last line |
   | `e` | Mark an instrumental break here (the screen clears) |
   | `b` | Undo the last tap |
   | `q` | Save and quit |

4. Play it:

   ```bash
   python tools/oled_lyrics.py songs/mysong.lrc
   ```

5. Fix the timing: use `.` and `,` while it plays for the whole song, or open
   `songs/mysong.lrc` and nudge a single line's `[mm:ss.xx]` timestamp.

> **Note on copyright:** lyrics of commercial songs are copyrighted. Keep your
> own `.lrc` and `.txt` files out of a public repo, for example by adding
> `songs/*.lrc` and `songs/*.txt` (with `!songs/demo.lrc`) to `.gitignore`.
> The demo song's lyrics were written for this project.

---

## The .lrc lyrics format

This is the standard synced-lyrics format, plus a couple of small extras.

```
# Lines starting with # are comments
[ti:Late Night Build]          <- title
[ar:Desk Buddy]                <- artist
[bpm:100]                      <- tempo, for beat effects (optional)
[beat:00:00.80]                <- the time of one beat, to line effects up (optional)
[offset:+250]                  <- shift all lyrics earlier by 250 ms (optional)

[00:00.80] the lamp is low                  <- this line starts at 0 min 0.8 s
[00:03.20] the screen is warm
[00:19.00] {slam!} <00:19.00>SHIP <00:19.60>IT
[00:26.50]                                  <- empty line = the previous line ends here
```

- **Line times** `[mm:ss.xx]`: when the line starts. A line can have several
  (`[00:10.00][00:40.00] chorus`) to repeat it.
- **Word times** `<mm:ss.xx>` before a word: exactly when that word is sung.
  Without them, words are spread over the line by syllable count.
- **`!` after a tag** (`{slam!}`) flashes the screen on that line, in every style.
- **`{slam}`** marks an emphasised line; `vhs` and `synthwave` draw it big.
- Older files with `{stack}`, `{left}`, `{right}`, `{slide}` or `{type}` still load.

---

## Preview videos

Render exactly what the OLED will show, no screen needed (works on a laptop too):

```bash
python tools/oled_lyrics.py songs/mysong.lrc --style town --preview out/town.mp4
python tools/oled_lyrics.py songs/mysong.lrc --preview-all out/all.mp4   # every style at once
python tools/oled_lyrics.py songs/mysong.lrc --style city --preview out/city.gif   # no ffmpeg
```

The colours mimic the real panel (yellow band, blue below). The previews are
pixel-for-pixel what the player sends to the screen, because every frame is a
function of the song time only.

---

## How the code is organised

```
Lyrics-Player/
├── tools/
│   ├── oled_lyrics.py    the program you run: command line, keys, player loop, previews, tap mode
│   ├── lyric_styles.py   the looks: one class per style (city, highway, ...)
│   ├── lyrics_core.py    shared parts: .lrc reading, fonts, effects, the Style base class,
│   │                     the OLED connection, keyboard, clock, audio
│   └── pixelfont.py      a hand-drawn 5 x 7 pixel font (crisp on a 1-bit screen)
├── songs/
│   └── demo.lrc          demo song (original lyrics)
├── assets/fonts/         the one bundled font (synthwave) and its license
└── out/                  preview videos you render (not needed on the Pi)
```

**The key idea:** what's on screen depends only on the song time `t`.
`style.frame(t)` builds the whole 128 x 64 picture for that moment. Pausing,
seeking, the sync keys, switching styles and the preview videos all just ask
for a different `t`.

**One frame, step by step** (`Style.frame` in `lyrics_core.py`):

1. `stage(img, t)` draws the blue area (rows 16-63): the scene and the lyrics.
2. Rows 0-15 are cleared, so nothing from the scene ends up in the yellow band.
3. `hud(...)` draws the yellow band on its own 16-row image (title, artist,
   progress line), so it can't spill into the blue area.
4. A flash (`!` lines) or `--invert` flips the pixels.
5. `to_ssd1306()` packs the picture into the screen's 1024-byte layout, and
   `send()` writes it over I2C. That takes about 23 ms, so ~30 frames per second.

---

## Adding a new style

A place is a subclass of `SceneStyle` in `lyric_styles.py`. The base class
already handles the lyrics (paging, fade/rise/fall/slide entrances, the black
border that keeps the scene off the letters) and the title/artist band. You
only draw the scene:

```python
class Campfire(SceneStyle):
    name = "campfire"                 # used with --style campfire
    label = "CAMPFIRE"                # shown when you switch to it
    blurb = "a fire crackling in the woods under the stars"
    TEXT_ROWS = (56,)                 # where the lyric row goes (top of the letters)
    ENTRY = "rise"                    # "fade", "rise", "fall" or "slide"

    def __init__(self, song):
        super().__init__(song)
        self.stars = make_stars(seed=61, n=20, y0=17, y1=34)

    def scene(self, img, t, energy):
        """Draw the place at song time t. energy is 0 when quiet, up to 1.5
        when words are being sung or on a beat."""
        draw_stars(img, self.stars, t, energy)
        # ... trees, the fire (flicker it with hash01(int(t * 12), ...)), sparks ...
```

Then add it to the list at the bottom of the file:

```python
STYLES = {cls.name: cls for cls in (City, Highway, ..., Campfire)}
```

Useful helpers in `lyric_styles.py`: `make_stars` / `draw_stars`, `draw_moon`,
`draw_sparkle`, `dot` (a pixel that's safe off-screen), `wrap`. And in
`lyrics_core.py`: `hash01` (repeatable randomness), `fade` / `paste_faded`
(dithered half-brightness), `self.beats(t)` (beats since the start),
`self.energy(t)`.

Tips:
- Use `hash01(...)` with the time rounded (like `int(t * 10)`) instead of
  `random`, so the scene looks the same every time and in previews.
- Keep frames fast. Use `--stats` on the Pi: draw time should stay under ~8 ms.
- Check it with `--preview` before trying it on the screen.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `I2C device not found: /dev/i2c-1` | I2C is off. Run `sudo raspi-config nonint do_i2c 0` and reboot. |
| `i2cdetect` doesn't show `3c` | Check the four wires (SDA to pin 3, SCL to pin 5), and that VCC is on 3.3 V. |
| `error: unrecognized arguments: --style` | You're running an old `oled_lyrics.py`. Make sure the new files are in `tools/`, not in a subfolder. |
| `No module named lyrics_core` (or `pixelfont`) | All four files must sit together in `tools/`. |
| `No module named luma` | Activate the venv: `source ~/buddy-env/bin/activate`. |
| Lyrics drift from the music | Use `.` / `,` while playing, then add the printed `[offset:]` line to the .lrc. |
| Lyrics lag behind every time with `--audio` | The audio player takes a moment to start: press `.` a couple of times and save the offset. |
| Choppy animation | Run with `--stats`. Send time should be ~23 ms; if it's ~90 ms, the 400 kHz I2C line is missing from `config.txt`. |
| `ffmpeg not found` when previewing | Install it (`sudo apt install ffmpeg` / `brew install ffmpeg`) or use a `.gif` file name. |

---

## Fonts and licenses

The scenes, vhs and the yellow band use the pixel font drawn in code
(`tools/pixelfont.py`). The only font file is:

| File | Used by | License |
|---|---|---|
| `assets/fonts/InterDisplay-BlackItalic.otf` | synthwave | SIL Open Font License 1.1, see `assets/fonts/OFL-Inter.txt` |

If it's missing, synthwave falls back to DejaVu Sans Bold Oblique, which comes
with Raspberry Pi OS.
