"""pi/eink/eink_art.py: pwnagotchi's stock faces."""

from __future__ import annotations

import typing
from pathlib import Path

import eink_art as art
import pytest

W, H = 250, 122  # the panel
STATUS_X = 125  # pwnagotchi's status column, right of the face


def test_every_emotion_has_its_face():
    assert set(art.FACES) == set(typing.get_args(art.Emotion)) == set(art.EMOTIONS)
    assert len(art.EMOTIONS) == 25  # pwnagotchi's face names


def test_the_faces_are_pwnagotchis_stock_ones():
    assert art.FACES["cool"] == "(⌐■_■)"
    assert art.FACES["awake"] == "(◕‿‿◕)"
    assert art.FACES["broken"] == "(☓‿‿☓)"
    assert len(set(art.FACES.values())) == len(art.FACES)


@pytest.fixture
def face_font():
    """DejaVu Sans Mono Bold at the face size, or a skip where it isn't installed."""
    image_font = pytest.importorskip("PIL.ImageFont")
    if not Path(art.FACE_FONT).exists():
        pytest.skip("no DejaVu Sans Mono (fonts-dejavu-core)")
    return image_font.truetype(art.FACE_FONT, art.FACE_SIZE)


@pytest.mark.parametrize("emotion", art.EMOTIONS)
def test_each_face_ends_at_the_status_column(face_font, emotion):
    # pwnagotchi's own faces run a pixel or two into it at 35 px.
    assert face_font.getlength(art.FACES[emotion]) <= STATUS_X + 3


def test_a_face_is_drawn_from_its_top_left(face_font):
    image = pytest.importorskip("PIL.Image")
    draw = pytest.importorskip("PIL.ImageDraw")
    img = image.new("1", (W, H), 255)
    art.draw_face(draw.Draw(img), "cool", (0, 40), face_font)
    xs, ys = zip(*[(x, y) for x in range(W) for y in range(H) if img.getpixel((x, y)) == 0])
    assert min(xs) < 10
    assert 40 <= min(ys) and max(ys) < 108  # above pwnagotchi's line2
