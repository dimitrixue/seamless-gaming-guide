"""Render the application compass at high resolution for Windows icon sizes."""

import math
from pathlib import Path
from PIL import Image, ImageDraw

root = Path(__file__).resolve().parents[1]
icon = Image.new("RGBA", (1024, 1024))
draw = ImageDraw.Draw(icon)
for y in range(1024):
    t = y / 1024
    draw.line((0, y, 1024, y), (int(110 + 12 * t), int(156 - 81 * t), 250))
mask = Image.new("L", icon.size)
ImageDraw.Draw(mask).rounded_rectangle((0, 0, 1023, 1023), radius=246, fill=255)
icon.putalpha(mask)
draw.ellipse((190, 190, 834, 834), outline="white", width=48)
for radius, color, offset in [(417, "#ffda63", 0), (308, "#ffad26", 1)]:
    points = []
    for i in range(8):
        a = math.pi * (i / 4 - 0.36)
        r = radius if i % 2 == 0 else 125
        points.append((512 + r * math.cos(a), 512 + r * math.sin(a)))
    if not offset:
        draw.polygon(points, fill=color)
    else:
        for i in range(0, 8, 2):
            draw.polygon([(512, 512), points[i], points[i + 1]], fill=color)
draw.ellipse((448, 448, 576, 576), fill="white")
icon.save(
    root / "assets/yinluren.ico", sizes=[(n, n) for n in (16, 24, 32, 48, 64, 128, 256)]
)
