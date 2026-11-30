"""Find originals left behind after a converted file was moved in beside them.

Copying the output tree over the library leaves two files per movie whenever the
container changed: `Movie (2018).m4v` next to `Movie (2018).mp4`. The original is
dead weight, but deleting the wrong one is unrecoverable, so nothing here goes on
file dates. A `.mp4` earns the right to displace its original only by being
provably this tool's own output *and* passing the same checks the converter
applies before it moves a file into place.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .probe import VIDEO_SUFFIXES, find_movies, probe
from .rules import is_stamped
from .state import Entry, Library

# The converted file must cover the same running time as the original.
DURATION_TOLERANCE = 2.0


@dataclass
class Candidate:
    original: Path
    converted: Path
    why_ours: str  # "stamp" | "ledger"
    ledger: Entry | None = None
    ok: bool = False
    reason: str = ""

    @property
    def bytes_freed(self) -> int:
        return self.original.stat().st_size if self.original.exists() else 0


def find_pairs(lib: Library, entries: dict[str, Entry]) -> list[Candidate]:
    """Every original sitting beside a same-named .mp4 in the library."""
    # Keyed by folder + filename, but carrying the whole row: the recorded output
    # size is what distinguishes our file from something that merely shares a name.
    ours = {(Path(e.output).parent.name, Path(e.output).name): e
            for e in entries.values() if e.status == "done" and e.output}

    by_folder: dict[Path, list[Path]] = {}
    for p in find_movies(lib.root):
        by_folder.setdefault(p.parent, []).append(p)

    out: list[Candidate] = []
    for folder, vids in sorted(by_folder.items()):
        mp4s = [p for p in vids if p.suffix.lower() == ".mp4"]
        for original in vids:
            if original.suffix.lower() == ".mp4":
                continue
            for conv in mp4s:
                if conv.stem != original.stem:
                    continue
                row = ours.get((conv.parent.name, conv.name))
                out.append(Candidate(original, conv, "ledger" if row else "",
                                     ledger=row))
    return out


def check(c: Candidate, expected_duration: float | None) -> Candidate:
    """Decide whether this original is safe to delete. Conservative by default."""
    try:
        mf = probe(c.converted)
    except Exception as e:
        c.reason = f"cannot probe the .mp4 ({e})"
        return c

    stamped = is_stamped(mf.tags.get("comment"))
    if stamped:
        c.why_ours = "stamp"
    elif c.ledger is not None:
        # A pre-stamp conversion. Sharing a name with a ledger row is not enough —
        # anyone could drop a differently-sourced .mp4 there — so the file must
        # also be the exact size we recorded writing.
        actual = c.converted.stat().st_size
        if not c.ledger.output_size:
            c.reason = "pre-stamp conversion with no recorded size to verify against"
            return c
        if actual != c.ledger.output_size:
            c.reason = (f"the .mp4 is {actual:,} bytes but the ledger recorded writing "
                        f"{c.ledger.output_size:,} — not the file we produced")
            return c
        c.why_ours = "ledger+size"
    else:
        # Some other .mp4 that happens to share the name. Not ours to delete for.
        c.reason = "the .mp4 is not one of ours (no stamp, not in the ledger)"
        return c

    if not mf.video:
        c.reason = "the .mp4 has no video stream"
        return c
    if not mf.audio:
        c.reason = "the .mp4 has no audio stream"
        return c
    # The point of the exercise: a 2-channel track the Roku will pick.
    if mf.audio[0].channels != 2:
        c.reason = f"first audio track is {mf.audio[0].channels}ch, expected stereo"
        return c

    if expected_duration:
        if abs(mf.duration - expected_duration) > DURATION_TOLERANCE:
            c.reason = (f"the .mp4 is {expected_duration - mf.duration:+.1f}s against the "
                        f"original ({mf.duration:.1f}s vs {expected_duration:.1f}s)")
            return c
    else:
        # No cached duration to compare against, so probe the original too.
        try:
            src = probe(c.original)
        except Exception as e:
            c.reason = f"cannot probe the original to compare ({e})"
            return c
        if abs(mf.duration - src.duration) > DURATION_TOLERANCE:
            c.reason = (f"the .mp4 is {src.duration - mf.duration:+.1f}s against the "
                        f"original ({mf.duration:.1f}s vs {src.duration:.1f}s)")
            return c

    c.ok = True
    return c
