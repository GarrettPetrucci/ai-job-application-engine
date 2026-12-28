"""Draws the Home page's airport background from plain shapes. No outside artwork, fonts or images.

    pip install pillow
    python make_terminal_art.py      rewrites src/ai_job_engine/dashboard_static/terminal.png

Coordinates are the 2172x724 space that terminal.js places staff, travelers and the aircraft in.
"""
from pathlib import Path

from PIL import Image, ImageDraw

W, H, S = 2172, 724, 2          # drawn at twice the size, then reduced to smooth the edges
INK = '#1d2740'
image = Image.new('RGB', (W * S, H * S), '#5aa832')
pen = ImageDraw.Draw(image)


def box(x0, y0, x1, y1, fill=None, radius=0, outline=None, width=0):
    pen.rounded_rectangle([x0 * S, y0 * S, x1 * S, y1 * S], radius * S, fill=fill, outline=outline, width=width * S)


def line(points, fill, width):
    pen.line([(x * S, y * S) for x, y in points], fill=fill, width=width * S, joint='curve')


def shape(points, fill):
    pen.polygon([(x * S, y * S) for x, y in points], fill=fill)


def disc(x, y, r, fill, outline=None, width=0):
    pen.ellipse([(x - r) * S, (y - r) * S, (x + r) * S, (y + r) * S], fill=fill, outline=outline, width=width * S)


def lamp(x, y):
    box(x - 8, y, x + 8, y + 16, INK, 3)
    disc(x, y - 4, 10, '#ffc93c', INK, 3)


# Road, apron and lamps
box(0, 58, W, 186, '#4a505c')
for x in range(10, W, 70):
    box(x, 102, x + 38, 111, '#ffd234')
box(0, 52, W, 60, '#c9ced6')
box(0, 184, W, 192, '#c9ced6')
box(1575, 228, W, H, '#b7bcc4')
for y in range(268, H, 56):
    line([(1575, y), (W, y)], '#a7adb7', 2)
for x in range(1630, W, 80):
    line([(x, 228), (x, H)], '#a7adb7', 2)
box(1896, 186, 2012, 230, '#4a505c')
for x in range(150, W, 285):
    lamp(x, 30)
for x in (1690, 1874, 2032, 2142):
    lamp(x, 212)

# Aircraft stand: outline, taxi line and stop bars
line([(1830, 263), (2060, 263), (2095, 315), (2095, 610), (2060, 640), (1830, 640), (1795, 610), (1795, 315),
      (1830, 263)], '#d84a4a', 9)
line([(1890, 108), (1930, 116), (1950, 140), (1958, 180), (1960, 600)], '#ffd234', 9)
for y in (384, 432, 476, 520, 562):
    box(1936, y - 4, 1986, y + 4, '#ffd234')
box(1924, 596, 1998, 614, '#ffd234')

# Terminal building, floor tiles and windows
box(28, 193, 1578, 712, '#39435c', 8, INK, 5)
box(74, 240, 1530, 684, '#efe4da')
for x in range(74, 1530, 44):
    line([(x, 240), (x, 684)], '#e2d5c9', 2)
for y in range(284, 684, 44):
    line([(74, y), (1530, y)], '#e2d5c9', 2)
box(74, 204, 1530, 242, '#7fd0f2', 0, INK, 3)
line([(78, 214), (1526, 214)], '#d8f4ff', 5)
for x in range(150, 1500, 254):
    box(x, 196, x + 24, 248, '#39435c', 4, INK, 3)
for x in range(120, 1500, 325):
    box(x, 693, x + 38, 705, '#ffe3a3', 4)

# Doors: the moving leaves are drawn by the page
for x0, x1 in ((28, 80), (1528, 1578)):
    box(x0, 468, x1, 552, '#e7b53c', 4, INK, 3)
    box(x0 + 5, 476, x1 - 5, 545, '#232b40')

# Desks: counter inside x-79..x+79, y304..380 and monitor inside x-23..x+23, y286..306
for x in (380, 760, 1140):
    box(x - 75, 307, x + 75, 377, '#2c3a5c', 8, INK, 4)
    box(x - 75, 307, x + 75, 336, '#c3cbdc', 8, INK, 4)
    box(x + 30, 314, x + 58, 330, '#8fd0f0', 3, INK, 2)
    box(x - 6, 300, x + 6, 322, INK)
    box(x - 21, 287, x + 21, 305, '#2b2f3a', 3, INK, 3)

# Walking lane
for x in range(92, 1520, 24):
    disc(x, 517, 4, '#f6b51e')
for x in (150, 450, 750, 1050, 1350):
    shape([(x - 12, 502), (x + 16, 517), (x - 12, 532)], '#f6b51e')

# Departures sign, benches, planters, bins, information post and trolleys
box(90, 250, 140, 298, '#22304f', 6, INK, 3)
shape([(100, 281), (128, 262), (132, 270), (112, 285)], '#ffffff')
line([(100, 290), (130, 290)], '#ffffff', 3)
for x0 in (205, 670, 1153):
    for n in range(5):
        box(x0 + 6 + n * 46, 594, x0 + 48 + n * 46, 636, '#2458b8', 7, INK, 3)
    box(x0, 632, x0 + 240, 650, '#3b74d6', 5, INK, 3)
    for leg in (x0 + 4, x0 + 224):
        box(leg, 612, leg + 12, 664, '#c3cbdc', 3, INK, 2)
for x in (135, 978):
    for dx, dy, r in ((-18, 0, 17), (0, -16, 21), (19, 1, 16), (0, 4, 18)):
        disc(x + dx, 604 + dy, r, '#3f9b45', INK, 2)
    box(x - 24, 616, x + 24, 662, '#c9bfb2', 6, INK, 3)
for x0, fill in ((488, '#3f8f4e'), (524, '#6b7488')):
    box(x0, 598, x0 + 34, 660, fill, 5, INK, 3)
    box(x0 + 7, 606, x0 + 27, 613, INK)
box(1060, 566, 1104, 662, '#22304f', 6, INK, 3)
shape([(1070, 612), (1088, 612), (1088, 603), (1100, 620), (1088, 637), (1088, 628), (1070, 628)], '#ffffff')
for n in range(3):
    x = 1440 + n * 22
    line([(x, 652), (x + 18, 592), (x + 34, 592)], '#4d5a78', 6)
    line([(x, 652), (x + 34, 652)], '#8f9ab0', 8)
    disc(x + 6, 660, 6, INK)
    disc(x + 30, 660, 6, INK)

# Jet bridge
box(1578, 446, 1812, 532, '#9aa6bd', 6, INK, 4)
for x in range(1588, 1780, 40):
    box(x, 488, x + 32, 522, '#7fd0f2', 3, INK, 2)
box(1684, 532, 1700, 560, '#6b7488')
box(1668, 556, 1716, 574, '#6b7488', 5, INK, 3)
box(1800, 422, 1874, 530, '#8a94aa', 30, INK, 4)
disc(1837, 452, 30, '#aeb8cc', INK, 3)

target = Path(__file__).parent / 'src' / 'ai_job_engine' / 'dashboard_static' / 'terminal.png'
image.resize((W, H), Image.LANCZOS).save(target, optimize=True)
print('wrote', target.name)
