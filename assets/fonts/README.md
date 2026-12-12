# Fonts used by the lyrics player

| File | Used by | License |
|---|---|---|
| Anton-Regular.ttf | kinetic (big words) | SIL OFL 1.1, see OFL-Anton.txt |
| InterDisplay-Black.otf | focus (big words) | SIL OFL 1.1, see OFL-Inter.txt |
| InterDisplay-BlackItalic.otf | synthwave | SIL OFL 1.1, see OFL-Inter.txt |
| CrimsonText-BoldItalic.ttf | poem, focus (small words) | SIL OFL 1.1, see OFL-CrimsonText.txt |
| texgyrechorus-mediumitalic.otf | script | GUST Font License, see GUST-FONT-LICENSE-Chorus.txt |

The small pixel letters are drawn in code (tools/pixelfont.py), not from a font file.
If a file here is missing, the player falls back to a DejaVu font that comes with
Raspberry Pi OS, then to the pixel font.
