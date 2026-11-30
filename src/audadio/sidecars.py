"""Artwork / .nfo / subtitle handling for the parallel output tree.

Plex reads metadata from the sidecar files tinyMediaManager writes, so they are
copied verbatim. Subtitles are the exception: Plex only reliably picks up a
sidecar when the filename carries a language code.
"""

from __future__ import annotations

import re
from pathlib import Path

SUB_SUFFIXES = {".srt", ".ass", ".ssa", ".sub", ".vtt", ".idx"}
LANG_TAIL = re.compile(r"\.([a-z]{2,3})(\.(forced|sdh|cc))?$", re.IGNORECASE)


def plan_sidecars(video: Path, out_video: Path, sub_lang: str) -> list[dict]:
    """Every non-video sibling of `video`, mapped to its place in the output tree."""
    items = []
    for p in sorted(video.parent.iterdir()):
        if not p.is_file() or p == video:
            continue
        if p.suffix.lower() in {".mp4", ".m4v", ".mkv", ".avi", ".mov"}:
            continue  # another movie's file; it gets its own entry
        if p.name.startswith("."):
            continue

        if p.suffix.lower() in SUB_SUFFIXES:
            dst_name = subtitle_name(p, out_video, sub_lang)
            action = "rename" if dst_name != p.name else "copy"
        else:
            # Artwork/nfo follow the video's stem when they are derived from it.
            if p.stem.startswith(video.stem):
                dst_name = out_video.stem + p.name[len(video.stem):]
            else:
                dst_name = p.name  # movieset-poster.jpg and friends
            action = "copy"

        items.append({"src": str(p), "dst": str(out_video.parent / dst_name), "action": action})
    return items


def subtitle_name(sub: Path, out_video: Path, sub_lang: str) -> str:
    """Normalize to '<video stem>.<lang>[.forced].<ext>'."""
    stem = sub.stem
    m = LANG_TAIL.search(stem)
    if m:
        lang = m.group(1).lower()
        flag = (m.group(3) or "").lower()
    else:
        lang = sub_lang
        flag = "forced" if "forced" in stem.lower() else ""
    tail = f".{lang}" + (f".{flag}" if flag else "")
    return f"{out_video.stem}{tail}{sub.suffix.lower()}"
