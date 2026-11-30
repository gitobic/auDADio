"""ffprobe wrappers and the small view of a media file the rules care about."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

VIDEO_SUFFIXES = {".mp4", ".m4v", ".mkv", ".avi", ".mov", ".ts", ".wmv"}


class ToolMissing(RuntimeError):
    pass


def require_tools(*names: str) -> None:
    missing = [n for n in names if shutil.which(n) is None]
    if missing:
        raise ToolMissing(
            f"missing required tool(s): {', '.join(missing)}. Install with: brew install ffmpeg"
        )


@dataclass
class Stream:
    index: int
    kind: str  # codec_type
    codec: str
    channels: int | None = None
    channel_layout: str | None = None
    language: str | None = None
    title: str | None = None
    bit_rate: int | None = None
    width: int | None = None
    height: int | None = None
    profile: str | None = None
    pix_fmt: str | None = None
    raw: dict = field(default_factory=dict, repr=False)

    @classmethod
    def from_json(cls, d: dict) -> "Stream":
        tags = d.get("tags") or {}
        br = d.get("bit_rate") or tags.get("BPS") or tags.get("BPS-eng")
        return cls(
            index=int(d["index"]),
            kind=d.get("codec_type", "?"),
            codec=d.get("codec_name", "?"),
            channels=d.get("channels"),
            channel_layout=d.get("channel_layout"),
            language=tags.get("language"),
            title=tags.get("title"),
            bit_rate=int(br) if br and str(br).isdigit() else None,
            width=d.get("width"),
            height=d.get("height"),
            profile=d.get("profile"),
            pix_fmt=d.get("pix_fmt"),
            raw=d,
        )


@dataclass
class MediaFile:
    path: Path
    duration: float
    size: int
    format_name: str
    overall_bit_rate: int | None
    streams: list[Stream]
    tags: dict[str, str]

    @property
    def video(self) -> Stream | None:
        return next((s for s in self.streams if s.kind == "video" and not _is_cover_art(s)), None)

    @property
    def audio(self) -> list[Stream]:
        return [s for s in self.streams if s.kind == "audio"]

    @property
    def subtitles(self) -> list[Stream]:
        return [s for s in self.streams if s.kind == "subtitle"]

    @property
    def video_bit_rate(self) -> int | None:
        """Video bitrate, preferring a figure that can actually be true.

        MKV files carry the per-stream rate in a `BPS` tag, and those tags are
        routinely stale — a remuxed file often keeps the *original* disc's rate,
        claiming 40 Mbps inside a 1.4 Mbps file. Trusting that would re-encode a
        well-compressed movie as an "outlier". A stream cannot outrun the file
        that contains it, so a tag that does is discarded.
        """
        v = self.video
        computed = None
        if self.overall_bit_rate:
            # Skip audio figures that are themselves impossible, for the same reason.
            audio = sum(s.bit_rate or 0 for s in self.audio
                        if (s.bit_rate or 0) < self.overall_bit_rate)
            computed = max(self.overall_bit_rate - audio, 0) or None
        if v and v.bit_rate:
            if self.overall_bit_rate and v.bit_rate > self.overall_bit_rate:
                return computed
            return v.bit_rate
        return computed


def _is_cover_art(s: Stream) -> bool:
    return s.raw.get("disposition", {}).get("attached_pic") == 1


def probe(path: Path) -> MediaFile:
    out = subprocess.run(
        [
            "ffprobe", "-v", "error", "-print_format", "json",
            "-show_format", "-show_streams", str(path),
        ],
        capture_output=True, text=True, check=True,
    ).stdout
    d = json.loads(out)
    fmt = d.get("format", {})
    return MediaFile(
        path=path,
        duration=float(fmt.get("duration", 0.0)),
        size=int(fmt.get("size", 0)),
        format_name=fmt.get("format_name", "?"),
        overall_bit_rate=int(fmt["bit_rate"]) if fmt.get("bit_rate", "").isdigit() else None,
        streams=[Stream.from_json(s) for s in d.get("streams", [])],
        tags=fmt.get("tags") or {},
    )


def find_movies(root: Path) -> list[Path]:
    """Every video file under root, skipping extras/sample junk and hidden dirs."""
    out = []
    for p in sorted(root.rglob("*")):
        if p.suffix.lower() not in VIDEO_SUFFIXES or not p.is_file():
            continue
        if any(part.startswith(".") or part.startswith("@") for part in p.parts):
            continue
        if p.stem.lower().endswith("-trailer") or "sample" in p.stem.lower():
            continue
        out.append(p)
    return out
