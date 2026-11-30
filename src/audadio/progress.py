"""Live progress for a running ffmpeg, and the console rendering of it.

ffmpeg tells you where it is if you ask: `-progress pipe:1` writes plain
key=value lines a few times a second. We know each movie's duration from the
scan, so that becomes a real percentage and ETA rather than a spinner.
"""

from __future__ import annotations

from dataclasses import dataclass

from rich.console import Console
from rich.markup import escape
from rich.progress import (
    BarColumn,
    Progress,
    TaskProgressColumn,
    TextColumn,
    TimeRemainingColumn,
)


@dataclass
class Tick:
    """One progress report from ffmpeg."""

    seconds: float  # position in the output timeline
    speed: float  # encode speed, x realtime
    fps: float = 0.0


def parse_progress_block(lines: list[str]) -> Tick | None:
    d = {}
    for line in lines:
        k, _, v = line.partition("=")
        d[k.strip()] = v.strip()
    if "out_time_us" not in d and "out_time_ms" not in d:
        return None
    raw = d.get("out_time_us") or d.get("out_time_ms") or "0"
    try:
        # out_time_ms is misnamed upstream: it is microseconds, like out_time_us.
        seconds = max(int(raw), 0) / 1_000_000
    except ValueError:
        return None
    speed = d.get("speed", "0").rstrip("x").strip()
    try:
        speed = float(speed)
    except ValueError:
        speed = 0.0
    try:
        fps = float(d.get("fps") or 0)
    except ValueError:
        fps = 0.0
    return Tick(seconds=seconds, speed=speed, fps=fps)


def hms(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class RunProgress:
    """Two bars: the queue overall, and the movie currently encoding."""

    def __init__(self, console: Console, total_items: int):
        self.console = console
        self.progress = Progress(
            TextColumn("[bold blue]{task.fields[label]}", justify="left"),
            BarColumn(bar_width=30),
            TaskProgressColumn(),
            TextColumn("{task.fields[detail]}"),
            TimeRemainingColumn(compact=True),
            console=console,
            transient=False,
        )
        self.overall = self.progress.add_task(
            "overall", total=total_items, label="queue", detail=f"0/{total_items}"
        )
        self.current: int | None = None
        self._total_items = total_items
        self._done = 0

    def __enter__(self) -> "RunProgress":
        self.progress.start()
        return self

    def __exit__(self, *exc) -> None:
        self.progress.stop()

    def start_item(self, label: str, duration: float) -> None:
        self.current = self.progress.add_task(
            "item", total=max(duration, 0.001), label=_trim(label), detail=""
        )

    def tick(self, t: Tick, duration: float) -> None:
        if self.current is None:
            return
        detail = f"{t.speed:.2f}x  {hms(t.seconds)}/{hms(duration)}" if t.speed else hms(t.seconds)
        self.progress.update(self.current, completed=min(t.seconds, duration), detail=detail)

    def finish_item(self, note: str) -> None:
        if self.current is not None:
            self.progress.remove_task(self.current)
            self.current = None
        self._done += 1
        self.progress.update(self.overall, completed=self._done,
                             detail=f"{self._done}/{self._total_items}")
        if note:
            self.console.print(note)


def _trim(s: str, width: int = 38) -> str:
    """Shorten to fit the bar, then escape — a release name can contain markup."""
    return escape(s if len(s) <= width else s[: width - 1] + "…")
