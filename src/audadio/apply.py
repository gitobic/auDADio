"""Execute a plan: encode to a temp file, verify it, then move it into place."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from .probe import probe
from .progress import Tick, parse_progress_block

DURATION_TOLERANCE = 2.0  # seconds


class VerifyError(RuntimeError):
    pass


def run_item(
    item: dict,
    *,
    dry_run: bool = False,
    overwrite: bool = False,
    on_progress: Callable[[Tick], None] | None = None,
) -> dict:
    src = Path(item["source"])
    dst = Path(item["output"])
    result = {"source": str(src), "output": str(dst), "status": "ok", "seconds": 0.0}

    if dst.exists() and not overwrite:
        result["status"] = "skipped"
        result["detail"] = "output exists (use --overwrite to redo)"
        return result

    if dry_run:
        result["status"] = "dry-run"
        return result

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part.mp4")
    args = [a if a != str(dst) else str(tmp) for a in item["ffmpeg_args"]]

    start = time.time()
    try:
        returncode, stderr = _run_ffmpeg(args, on_progress)
    except BaseException:
        # Ctrl-C included: leave nothing half-written for the next run to trip on.
        tmp.unlink(missing_ok=True)
        raise
    result["seconds"] = round(time.time() - start, 1)

    if returncode != 0:
        tmp.unlink(missing_ok=True)
        result["status"] = "failed"
        result["detail"] = stderr.strip()[-800:] or f"ffmpeg exited {returncode}"
        return result

    try:
        verify(tmp, item)
    except VerifyError as e:
        tmp.unlink(missing_ok=True)
        result["status"] = "failed"
        result["detail"] = f"verification failed: {e}"
        return result

    tmp.replace(dst)
    result["output_size"] = dst.stat().st_size
    result["source_size"] = item.get("source_size", 0)
    return result


def _run_ffmpeg(args: list[str], on_progress: Callable[[Tick], None] | None) -> tuple[int, str]:
    """Run ffmpeg, reporting progress as it goes.

    `-progress pipe:1` is added here rather than baked into the plan, so the
    command a plan shows you stays the one you would type by hand. stderr goes
    to a temp file so we can read the tail on failure without a reader thread
    fighting the progress stream for attention.
    """
    args = [args[0], "-progress", "pipe:1", "-nostats", *args[1:]]
    with tempfile.TemporaryFile("w+") as err:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=err, text=True)
        try:
            block: list[str] = []
            for line in proc.stdout:  # type: ignore[union-attr]
                line = line.strip()
                if not line:
                    continue
                block.append(line)
                if line.startswith("progress="):
                    if on_progress and (tick := parse_progress_block(block)):
                        on_progress(tick)
                    block = []
            proc.wait()
        except BaseException:
            # Ctrl-C reaches ffmpeg too via the process group, but don't rely on
            # it: ask it to stop, then insist, so we never orphan an encode.
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            raise
        err.seek(0)
        return proc.returncode, err.read()


def verify(path: Path, item: dict) -> None:
    mf = probe(path)
    expected = item.get("expected_duration", 0.0)
    if expected and abs(mf.duration - expected) > DURATION_TOLERANCE:
        raise VerifyError(f"duration {mf.duration:.1f}s vs source {expected:.1f}s")
    if not mf.audio:
        raise VerifyError("no audio stream in output")
    if item["video"]["action"] != "none" and not mf.video:
        raise VerifyError("no video stream in output")

    action = item["audio"]["action"]
    if action == "add_stereo":
        if mf.audio[0].channels != 2:
            raise VerifyError(f"first audio track has {mf.audio[0].channels} channels, expected 2")
        if item["audio"].get("keep_multichannel") and len(mf.audio) < 2:
            raise VerifyError("multichannel track missing from output")


def copy_sidecars(item: dict, *, dry_run: bool = False, overwrite: bool = False) -> list[str]:
    copied = []
    for s in item.get("sidecars", []):
        src, dst = Path(s["src"]), Path(s["dst"])
        if dst.exists() and not overwrite:
            continue
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        copied.append(dst.name)
    return copied
