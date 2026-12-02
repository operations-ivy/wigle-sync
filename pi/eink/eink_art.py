"""The e-ink screen's mascot: pwnagotchi's stock text face for each of its 25
emotions, at pwnagotchi's size and font for the 2.13" panels (the user,
2026-12-01: the whole screen is pwnagotchi's now). Pure drawing on a PIL
ImageDraw, so it's tested without a panel."""

from __future__ import annotations

import functools
from typing import get_args
from typing import Literal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL.ImageDraw import ImageDraw
    from PIL.ImageFont import FreeTypeFont

FONT_DIR = "/usr/share/fonts/truetype/dejavu"
FACE_FONT = f"{FONT_DIR}/DejaVuSansMono-Bold.ttf"  # pwnagotchi's "Huge"
FACE_SIZE = 35  # px: pwnagotchi's for the black 2.13" panels (waveshare2.py)

Emotion = Literal[
    "look_r", "look_l", "look_r_happy", "look_l_happy", "sleep", "sleep2", "awake", "bored",
    "intense", "cool", "happy", "excited", "grateful", "motivated", "demotivated", "smart",
    "lonely", "sad", "angry", "friend", "broken", "debug", "upload", "upload1", "upload2",
]  # fmt: skip
EMOTIONS: tuple[Emotion, ...] = get_args(Emotion)

# pwnagotchi's stock faces (pwnagotchi/ui/faces.py), one per emotion.
FACES: dict[Emotion, str] = {
    "look_r": "( ⚆_⚆)",
    "look_l": "(☉_☉ )",
    "look_r_happy": "( ◕‿◕)",
    "look_l_happy": "(◕‿◕ )",
    "sleep": "(⇀‿‿↼)",
    "sleep2": "(≖‿‿≖)",
    "awake": "(◕‿‿◕)",
    "bored": "(-__-)",
    "intense": "(°▃▃°)",
    "cool": "(⌐■_■)",
    "happy": "(•‿‿•)",
    "excited": "(ᵔ◡◡ᵔ)",
    "grateful": "(^‿‿^)",
    "motivated": "(☼‿‿☼)",
    "demotivated": "(≖__≖)",
    "smart": "(✜‿‿✜)",
    "lonely": "(ب__ب)",
    "sad": "(╥☁╥ )",
    "angry": "(-_-')",
    "friend": "(♥‿‿♥)",
    "broken": "(☓‿‿☓)",
    "debug": "(#__#)",
    "upload": "(1__0)",
    "upload1": "(1__1)",
    "upload2": "(0__1)",
}


@functools.cache
def face_font() -> FreeTypeFont:
    """The face's font, loaded once."""
    from PIL import ImageFont

    return ImageFont.truetype(FACE_FONT, FACE_SIZE)


def draw_face(pen: ImageDraw, emotion: Emotion, xy: tuple[int, int], font: FreeTypeFont | None = None) -> None:
    """The face for an emotion, its top left at xy, as pwnagotchi draws it."""
    pen.text(xy, FACES[emotion], font=font or face_font(), fill=0)
