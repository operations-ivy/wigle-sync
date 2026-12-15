"""Render Ragnar's e-paper frames as 128x128 RGB565 screens, one per state."""
import sys
from PIL import Image, ImageDraw

src, out = sys.argv[1], sys.argv[2]
BG = {"G": (0, 190, 60), "Y": (255, 196, 0), "R": (215, 30, 30), "E": (215, 30, 30),
      "-": (95, 95, 95), "W": (255, 196, 0)}
FRAME = {"G": "NetworkScanner/NetworkScanner1.bmp", "Y": "IDLE/IDLE1.bmp",
         "R": "IDLE/IDLE2.bmp", "E": "IDLE/IDLE8.bmp", "-": "IDLE/IDLE8.bmp",
         "W": "IDLE/IDLE3.bmp"}
previews = []
for state, f in FRAME.items():
    im = Image.open(f"{src}/{f}").convert("RGB").crop((0, 0, 78, 77))  # drop the panel border row
    # the white around him becomes the status color: flood from the corners
    key = (255, 0, 255)
    w, h = im.size
    edge = [(x, 0) for x in range(w)] + [(x, h - 1) for x in range(w)]
    edge += [(0, y) for y in range(h)] + [(w - 1, y) for y in range(h)]
    for seed in edge:
        if im.getpixel(seed) != key and min(im.getpixel(seed)) > 200:
            ImageDraw.floodfill(im, seed, key, thresh=70)
    px = im.load()
    mask = Image.new("L", im.size, 0)
    for y in range(im.height):
        for x in range(im.width):
            if px[x, y] != key:
                mask.putpixel((x, y), 255)
    im = im.crop(mask.getbbox()); mask = mask.crop(mask.getbbox())
    scale = min(124 / im.width, 124 / im.height)
    size = (round(im.width * scale), round(im.height * scale))
    im, mask = im.resize(size, Image.NEAREST), mask.resize(size, Image.NEAREST)
    if state == "-":
        im = im.convert("L").convert("RGB")
    canvas = Image.new("RGB", (128, 128), BG[state])
    canvas.paste(im, ((128 - size[0]) // 2, 128 - size[1] - 2), mask)
    previews.append(canvas)
    # The Atom sits upside down in bigragnar's case (USB up), so the screen
    # data is turned 180 degrees; the preview stays upright.
    canvas = canvas.rotate(180)
    raw = bytearray()
    for r, g, b in canvas.getdata():
        c = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        raw += bytes((c >> 8, c & 0xFF))
    name = {"-": "N"}.get(state, state)
    open(f"{out}/{name}.raw", "wb").write(raw)
sheet = Image.new("RGB", (len(previews) * 136, 136), "white")
for i, p in enumerate(previews):
    sheet.paste(p.resize((128, 128)), (i * 136, 4))
sheet.resize((sheet.width * 2, sheet.height * 2), Image.NEAREST).save(f"{src}/preview.png")
