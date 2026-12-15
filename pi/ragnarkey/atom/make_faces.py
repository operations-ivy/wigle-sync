"""Render Ragnar's e-paper frames as 128x128 RGB565 screens, one per state.

    python3 make_faces.py <Ragnar>/resources/images/status faces

writes faces/<name>.raw for atom/main.py, and preview.png (upright) beside
the source frames.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import NamedTuple

from PIL import Image
from PIL import ImageDraw

SCREEN = 128  # the AtomS3R's panel, square
FIT = 124  # Ragnar's size on it
FRAME_BOX = (0, 0, 78, 77)  # the 78x78 frame without its bottom border row
KEY = (255, 0, 255)  # marks the background while knocking it out


class Face(NamedTuple):
    frame: str  # path under the status images
    bg: tuple[int, int, int]
    name: str  # faces/<name>.raw


FACES = {
    "G": Face("NetworkScanner/NetworkScanner1.bmp", (0, 190, 60), "G"),
    "Y": Face("IDLE/IDLE1.bmp", (255, 196, 0), "Y"),
    "R": Face("IDLE/IDLE2.bmp", (215, 30, 30), "R"),
    "E": Face("IDLE/IDLE8.bmp", (215, 30, 30), "E"),
    "-": Face("IDLE/IDLE8.bmp", (95, 95, 95), "N"),
    "W": Face("IDLE/IDLE3.bmp", (255, 196, 0), "W"),
}


def knock_out_background(im: Image.Image) -> Image.Image:
    """A mask of Ragnar: the white around him, flooded from every edge, is out."""
    w, h = im.size
    edge = [(x, y) for x in range(w) for y in (0, h - 1)]
    edge += [(x, y) for y in range(h) for x in (0, w - 1)]
    for seed in edge:
        pixel = im.getpixel(seed)
        if pixel != KEY and min(pixel) > 200:
            ImageDraw.floodfill(im, seed, KEY, thresh=70)
    mask = Image.new("L", im.size)
    mask.putdata([0 if p == KEY else 255 for p in im.getdata()])
    return mask


def to_rgb565(canvas: Image.Image) -> bytes:
    return b"".join(
        (((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)).to_bytes(2, "big")
        for r, g, b in canvas.getdata()
    )


def render(src: Path, state: str, face: Face) -> Image.Image:
    im = Image.open(src / face.frame).convert("RGB").crop(FRAME_BOX)
    mask = knock_out_background(im)
    box = mask.getbbox()
    im, mask = im.crop(box), mask.crop(box)
    scale = min(FIT / im.width, FIT / im.height)
    size = (round(im.width * scale), round(im.height * scale))
    im, mask = im.resize(size, Image.NEAREST), mask.resize(size, Image.NEAREST)
    if state == "-":
        im = im.convert("L").convert("RGB")
    canvas = Image.new("RGB", (SCREEN, SCREEN), face.bg)
    canvas.paste(im, ((SCREEN - size[0]) // 2, SCREEN - size[1] - 2), mask)
    return canvas


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("src", type=Path, help="Ragnar's resources/images/status")
    parser.add_argument("out", type=Path, help="where the .raw files go")
    args = parser.parse_args()

    previews = []
    for state, face in FACES.items():
        canvas = render(args.src, state, face)
        previews.append(canvas)
        # The Atom sits upside down in bigragnar's case (USB up), so the screen
        # data is turned 180 degrees; the preview stays upright.
        (args.out / f"{face.name}.raw").write_bytes(to_rgb565(canvas.rotate(180)))

    sheet = Image.new("RGB", (len(previews) * (SCREEN + 8), SCREEN + 8), "white")
    for i, canvas in enumerate(previews):
        sheet.paste(canvas, (i * (SCREEN + 8), 4))
    sheet.resize((sheet.width * 2, sheet.height * 2), Image.NEAREST).save(args.src / "preview.png")


if __name__ == "__main__":
    main()
