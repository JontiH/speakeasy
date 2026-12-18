"""Draws the pen-on-paper icon the overlay shows while transcribing.

Needs Pillow (not a Speakeasy dependency; run it from any venv that has it).
Prints the Python literal to paste into overlay.py as SCROLL_ICON, and writes
a preview next to this script. The icon is a 128x128 alpha mask, deflated and
base64 encoded, so the overlay needs no image files or libraries. It is shown
at about 26 px, so it is drawn bold and simple: few strokes, no fine detail.
"""
import base64
import math
import zlib
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

SIZE, SS = 128, 4  # final size, supersampling
S = SIZE * SS


def p(x: float, y: float) -> tuple[float, float]:
    return x * SS, y * SS


def line(d, pts, width, fill=255):
    pts = [p(*q) for q in pts]
    w = width * SS
    d.line(pts, fill=fill, width=round(w), joint="curve")
    for x, y in (pts[0], pts[-1]):
        d.ellipse((x - w / 2, y - w / 2, x + w / 2, y + w / 2), fill=fill)


def arc(cx, cy, r, start, end, steps=24):
    return [(cx + r * math.cos(math.radians(a)), cy + r * math.sin(math.radians(a)))
            for a in (start + (end - start) * i / steps for i in range(steps + 1))]


def paper() -> Image.Image:
    img = Image.new("L", (S, S), 0)
    d = ImageDraw.Draw(img)
    x0, y0, x1, y1 = (18 * SS, 14 * SS, 90 * SS, 112 * SS)
    d.rounded_rectangle((x0, y0, x1, y1), radius=12 * SS, outline=255, width=10 * SS)
    for y, end in ((42, 70), (62, 70), (82, 52)):
        line(d, [(34, y), (end, y)], 9)
    return img


def pen() -> Image.Image:
    """A pen lying diagonally across the lower right of the page, tip down-left."""
    img = Image.new("L", (S, S), 0)
    d = ImageDraw.Draw(img)
    tip, end = (66, 104), (114, 40)
    length = math.hypot(end[0] - tip[0], end[1] - tip[1])
    ux, uy = (end[0] - tip[0]) / length, (end[1] - tip[1]) / length
    nx, ny = -uy, ux
    half, cone = 9, 22

    def at(along, side):
        return p(tip[0] + ux * along + nx * side, tip[1] + uy * along + ny * side)

    d.polygon([at(0, 0), at(cone, half), at(length, half), at(length, -half), at(cone, -half)], fill=255)
    # Thin cuts: the nib's collar and the cap end, so it reads as a pen.
    for along in (cone + 3, length - 12):
        d.line([at(along, -half - 1), at(along, half + 1)], fill=0, width=round(3.2 * SS))
    return img


def draw() -> Image.Image:
    sheet, writer = paper(), pen()
    # Leave a gap in the page around the pen so the two stay readable.
    halo = writer.filter(ImageFilter.MaxFilter(4 * SS * 2 + 1))
    sheet = ImageChops.subtract(sheet, halo)
    return ImageChops.lighter(sheet, writer).resize((SIZE, SIZE), Image.LANCZOS)


if __name__ == "__main__":
    icon = draw()
    here = Path(__file__).parent
    # Preview at the real sizes (24 and 30 px) and large, white on the badge colour.
    sheet = Image.new("RGB", (SIZE * 2 + 120, SIZE * 2), (240, 165, 30))
    sheet.paste((255, 255, 255), (0, 0), icon.resize((SIZE * 2, SIZE * 2), Image.LANCZOS))
    for i, n in enumerate((24, 30, 36)):
        small = icon.resize((n, n), Image.BOX)
        sheet.paste((255, 255, 255), (SIZE * 2 + 40, 20 + i * 60), small)
    sheet.save(here / "scroll_icon_preview.png")
    blob = base64.b64encode(zlib.compress(icon.tobytes(), 9)).decode()
    print('SCROLL_ICON = (\n' + "\n".join(f'    "{blob[i:i + 96]}"' for i in range(0, len(blob), 96)) + "\n)")
