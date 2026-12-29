"""Charts as SVG, drawn on the server: one series each, with a value on every mark."""

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from itertools import pairwise

from markupsafe import Markup

WIDTH, HEIGHT = 560, 180
LEFT, RIGHT, TOP, BOTTOM = 62, 12, 14, 24
BASE = HEIGHT - BOTTOM
MAX_BAR = 24
DOT_DISTANCE = 20

_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")


def size_text(size: int | float | None) -> str:
    """Write a number of bytes for people."""
    if size is None:
        return "–"
    unit = _unit(size)
    return f"{size / 1024**unit:,.{1 if unit else 0}f} {_UNITS[unit]}"


def number_text(value: int | float | None) -> str:
    return "–" if value is None else f"{value:,.0f}"


def _unit(size: float) -> int:
    unit = 0
    while size >= 1024 and unit < len(_UNITS) - 1:
        size /= 1024
        unit += 1
    return unit


@dataclass(frozen=True)
class Slot:
    """A period on the time axis and its value; None means that nothing is known."""

    start: datetime
    label: str
    value: int | None


def slots(
    values: Iterable[tuple[datetime, int | None]], days: int, now: datetime, *, add: bool
) -> list[Slot]:
    """Put values into hours (up to 7 days) or days: their sum, or the last one."""
    zone = now.tzinfo
    known: dict[object, int] = {}
    by_hour = days <= 7

    def key(when: datetime) -> object:
        return int(when.timestamp()) // 3600 if by_hour else when.astimezone(zone).date()

    for when, value in values:
        if value is not None:
            known[key(when)] = value + (known.get(key(when), 0) if add else 0)
    if by_hour:
        last = int(now.timestamp()) // 3600
        starts = [
            datetime.fromtimestamp(hour * 3600, zone)
            for hour in range(last - days * 24 + 1, last + 1)
        ]
        return [Slot(s, f"{s:%Y-%m-%d %H}:00", known.get(key(s))) for s in starts]
    dates = [now.date() - timedelta(days=n) for n in reversed(range(days))]
    return [Slot(_midnight(day, zone), f"{day}", known.get(day)) for day in dates]


def _midnight(day: date, zone: tzinfo | None) -> datetime:
    return datetime.combine(day, time(), zone)


def bar_chart(title: str, data: Sequence[Slot]) -> Markup:
    """Draw amounts per period."""
    top, ticks = _scale([slot.value for slot in data], in_bytes=False)
    step = (WIDTH - LEFT - RIGHT) / len(data)
    width = min(MAX_BAR, max(1.0, step - 2 if step > 5 else step * 0.7))
    marks = []
    for n, slot in enumerate(data):
        if not slot.value:
            continue
        x = LEFT + step * n + (step - width) / 2
        height = max(1.5, (BASE - TOP) * slot.value / top)
        radius = min(4.0, width / 2, height)
        marks.append(
            f'<path class="bar" d="M{x:.1f} {BASE}V{BASE - height + radius:.1f}'
            f"q0 {-radius:.1f} {radius:.1f} {-radius:.1f}h{width - 2 * radius:.1f}"
            f'q{radius:.1f} 0 {radius:.1f} {radius:.1f}V{BASE}z"/>'
        )
    labels = [None if slot.value is None else number_text(slot.value) for slot in data]
    return _figure(title, data, "".join(marks), ticks, top, number_text, labels)


def level_chart(
    title: str,
    values: Sequence[tuple[datetime, int | None]],
    days: int,
    now: datetime,
    *,
    in_bytes: bool = False,
) -> Markup:
    """Draw a state over time as steps: the last known value stays until there is a new one.

    Values from before the period only say where the line begins.
    """
    text = size_text if in_bytes else number_text
    data = slots(values, days, now, add=False)
    earlier = [v for when, v in values if v is not None and when < data[0].start]
    before = earlier[-1] if earlier else None
    known = [n for n, slot in enumerate(data) if slot.value is not None]
    if not known:
        if before is None:
            return Markup('<p class="empty">No data in this period.</p>')
        return Markup(
            f'<p class="empty">No new data in this period. Last known value: {text(before)}.</p>'
        )
    top, ticks = _scale([before, *(slot.value for slot in data)], in_bytes=in_bytes)
    step = (WIDTH - LEFT - RIGHT) / len(data)

    def height(value: int | None) -> float:
        return BASE - (BASE - TOP) * (value or 0) / top

    path = "" if before is None else f"M{LEFT:.1f} {height(before):.1f}"
    dots = ""
    for n, place in enumerate(known):
        x, y = LEFT + step * (place + 0.5), height(data[place].value)
        path += f"H{x:.1f}V{y:.1f}" if path else f"M{x:.1f} {y:.1f}"
        # A dot shows where a value was measured, next to a time without values.
        around = [b - a for a, b in pairwise(known[max(0, n - 1) : n + 2])]
        if place == known[-1] or max(around) * step >= DOT_DISTANCE:
            dots += f'<circle class="dot" cx="{x:.1f}" cy="{y:.1f}" r="4"/>'
    labels = []
    last = before
    for slot in data:
        if slot.value is not None:
            last = slot.value
            labels.append(text(last))
        else:
            labels.append(f"no new value, last known {text(last)}" if last is not None else None)
    marks = f'<path class="line" d="{path}"/>{dots}'
    chart = _figure(title, data, marks, ticks, top, text, labels)
    if before is None and known[0] > 0:
        chart += Markup(f'<p class="muted">No data before {data[known[0]].label}.</p>')
    return chart


def _figure(
    title: str,
    data: Sequence[Slot],
    marks: str,
    ticks: Sequence[float],
    top: float,
    text: Callable[[int | float | None], str],
    labels: Sequence[str | None],
) -> Markup:
    known = [slot for slot in data if slot.value is not None]
    if not known:
        return Markup('<p class="empty">No data in this period.</p>')
    grid = ""
    for tick in ticks:
        y = BASE - (BASE - TOP) * tick / top
        grid += (
            f'<path class="{"grid" if tick else "axis"}" d="M{LEFT} {y:.1f}H{WIDTH - RIGHT}"/>'
            f'<text x="{LEFT - 6}" y="{y + 4:.1f}" text-anchor="end">{text(tick)}</text>'
        )
    step = (WIDTH - LEFT - RIGHT) / len(data)
    for n, anchor in ((0, "start"), (len(data) // 2, "middle"), (len(data) - 1, "end")):
        x = {"start": LEFT, "end": WIDTH - RIGHT}.get(anchor, LEFT + step * (n + 0.5))
        grid += (
            f'<text x="{x:.1f}" y="{HEIGHT - 6}" text-anchor="{anchor}">'
            f"{data[n].start:%Y-%m-%d}</text>"
        )
    # Areas over the full height, so that small and thin marks are easy to point at.
    areas = "".join(
        f'<rect class="area" x="{LEFT + step * n:.1f}" y="{TOP}" width="{step:.1f}"'
        f' height="{BASE - TOP}"><title>{slot.label}: {label}</title></rect>'
        for n, (slot, label) in enumerate(zip(data, labels, strict=True))
        if label is not None
    )
    summary = Markup.escape(f"{title}. Latest value: {text(known[-1].value)}")
    return Markup(
        f'<svg viewBox="0 0 {WIDTH} {HEIGHT}" role="img" aria-label="{summary}">'
        f"{grid}{marks}{areas}</svg>"
    )


def _scale(values: Iterable[int | None], *, in_bytes: bool) -> tuple[float, list[float]]:
    """Return the top of the axis and clean numbers for its lines."""
    highest = max((value for value in values if value is not None), default=0) or 1
    unit = 1024 ** _unit(highest) if in_bytes else 1
    rough = highest / unit / 4
    power = 10.0 ** math.floor(math.log10(rough))
    step = next(power * factor for factor in (1, 2, 5, 10) if power * factor >= rough * 0.999)
    if unit == 1:
        step = max(1.0, step)
    count = math.ceil(highest / unit / step - 1e-9)
    return step * count * unit, [step * n * unit for n in range(count + 1)]
