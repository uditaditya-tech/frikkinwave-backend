"""Simple pictures in the look of a gig poster. Drawn, so they show nobody real."""

import io
import math
import random
from collections.abc import Callable

from PIL import Image, ImageDraw

PAPER, INK = "#F4EDE0", "#1B1714"
RED = "#C7321B"
COLOURS = [RED, "#E9B949", "#2F6F73", "#D9826B", "#5B6E3A", "#3E4E86"]
SIDE = 2000  # drawn twice as large, then made smaller, so that edges are smooth
type Pen = ImageDraw.ImageDraw


def _rays(pen: Pen, chance: random.Random, one: str, two: str) -> None:
    if one == RED:  # red rays look like Japan's war flag
        one, two = two, one
    x, y = SIDE / 2, SIDE * chance.choice([0.5, 0.7, 1.0])
    count = chance.choice([18, 24, 30])
    for number in range(0, count, 2):
        pen.pieslice(
            (x - 2 * SIDE, y - 2 * SIDE, x + 2 * SIDE, y + 2 * SIDE),
            number * 360 / count,
            (number + 1) * 360 / count,
            fill=one,
        )
    pen.circle((x, y), SIDE * 0.24, fill=INK)
    pen.circle((x, y), SIDE * 0.12, fill=two)


def _record(pen: Pen, chance: random.Random, one: str, two: str) -> None:
    middle = (SIDE * chance.choice([0.35, 0.5, 0.65]), SIDE / 2)
    pen.rectangle((0, SIDE * 0.62, SIDE, SIDE), fill=one)
    pen.circle(middle, SIDE * 0.42, fill=INK)
    for ring in (0.37, 0.32, 0.27, 0.22):
        pen.circle(middle, SIDE * ring, outline="#5C5249", width=8)
    pen.circle(middle, SIDE * 0.14, fill=two)
    pen.circle(middle, SIDE * 0.02, fill=PAPER)


def _strings(pen: Pen, chance: random.Random, one: str, two: str) -> None:
    pen.rectangle((0, SIDE * 0.25, SIDE, SIDE * 0.75), fill=one)
    for number in range(6):
        y = SIDE * (0.3 + number * 0.08)
        pen.line((0, y, SIDE, y), fill=INK, width=10 + number * 6)
    for x in chance.sample([0.15, 0.32, 0.5, 0.67, 0.84], 3):
        pen.circle((SIDE * x, SIDE * (0.34 + chance.randrange(5) * 0.08)), SIDE * 0.06, fill=two)


def _keys(pen: Pen, chance: random.Random, one: str, two: str) -> None:
    pen.rectangle((0, 0, SIDE, SIDE * 0.35), fill=one)
    width = SIDE / 7
    pressed = chance.randrange(7)
    for number in range(7):
        box = (number * width, SIDE * 0.35, (number + 1) * width, SIDE)
        pen.rectangle(box, fill=two if number == pressed else PAPER, outline=INK, width=12)
    for number in (1, 2, 4, 5, 6):
        x = number * width
        pen.rectangle((x - width * 0.3, SIDE * 0.35, x + width * 0.3, SIDE * 0.72), fill=INK)


def _waves(pen: Pen, chance: random.Random, one: str, two: str) -> None:
    bends = chance.choice([2, 3, 4])
    for number in range(7):
        top = SIDE * (0.12 + number * 0.13)
        edge = [
            (x, top + math.sin(x / SIDE * bends * math.tau + number) * SIDE * 0.05)
            for x in range(0, SIDE + 1, 20)
        ]
        colour = (one, INK, two)[number % 3]
        pen.polygon([*edge, (SIDE, top + SIDE * 0.09), (0, top + SIDE * 0.09)], fill=colour)


def _speakers(pen: Pen, chance: random.Random, one: str, two: str) -> None:
    half = SIDE / 2
    for row in range(2):
        for column in range(2):
            x, y = column * half, row * half
            dark = (row + column) % 2 == 0
            pen.rectangle((x, y, x + half, y + half), fill=INK if dark else one)
            middle = (x + half / 2, y + half / 2)
            pen.circle(middle, half * 0.4, fill=PAPER if dark else INK)
            pen.circle(middle, half * chance.choice([0.12, 0.2, 0.28]), fill=two)


def _night(pen: Pen, chance: random.Random, one: str, two: str) -> None:
    pen.rectangle((0, 0, SIDE, SIDE), fill=INK)
    pen.circle((SIDE * chance.choice([0.3, 0.5, 0.7]), SIDE * 0.38), SIDE * 0.24, fill=two)
    x = 0.0
    while x < SIDE:
        width = SIDE * chance.uniform(0.09, 0.18)
        pen.rectangle((x, SIDE * chance.uniform(0.55, 0.8), x + width, SIDE), fill=one)
        x += width + SIDE * 0.015


def _stage(pen: Pen, chance: random.Random, one: str, two: str) -> None:
    for x in (0.2, 0.5, 0.8):
        lean = chance.uniform(-0.2, 0.2)
        beam = [(x, 0), (x + lean - 0.16, 0.8), (x + lean + 0.16, 0.8)]
        pen.polygon([(SIDE * a, SIDE * b) for a, b in beam], fill=two)
    pen.rectangle((0, SIDE * 0.8, SIDE, SIDE), fill=INK)
    for number in range(9):
        x = SIDE * (0.06 + number * 0.11)
        pen.circle((x, SIDE * chance.uniform(0.83, 0.9)), SIDE * 0.055, fill=one)


Drawing = Callable[[Pen, random.Random, str, str], None]
DRAWINGS: list[Drawing] = [_rays, _record, _strings, _keys, _waves, _speakers, _night, _stage]


def draw(name: str) -> bytes:
    """The same name always gives the same picture."""
    chance = random.Random(name)  # noqa: S311 - a drawing, not a secret
    picture = Image.new("RGB", (SIDE, SIDE), PAPER)
    one, two = chance.sample(COLOURS, 2)
    chance.choice(DRAWINGS)(ImageDraw.Draw(picture), chance, one, two)
    file = io.BytesIO()
    picture.resize((SIDE // 2, SIDE // 2), Image.Resampling.LANCZOS).save(file, "PNG")
    return file.getvalue()
