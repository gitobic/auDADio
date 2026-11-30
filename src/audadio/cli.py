"""audadio — index a library once, then queue and convert a few at a time.

    audadio scan                      index the library (incremental)
    audadio pick                      browse and queue, interactively
    audadio queue "Some Movie"        queue by name
    audadio run                       work the queue, with progress
    audadio status                    what's done, queued, failed

State lives beside the library, so several machines can share one queue.
`plan` / `apply` remain for hand-edited plan files.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import fields
from pathlib import Path

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import apply as apply_mod
from . import prune as prune_mod
from . import state as state_mod
from .probe import ToolMissing, find_movies, probe, require_tools
from .progress import RunProgress, hms
from .rules import Settings, decide, is_stamped
from .sidecars import plan_sidecars
from .state import Entry, Library

console = Console()

STATUS_STYLE = {
    "new": "dim", "queued": "yellow", "done": "green",
    "failed": "bold red", "skipped": "dim cyan", "running": "cyan",
}


def raw(text: str, indent: str = "") -> None:
    """Print ffmpeg output verbatim.

    ffmpeg commands and error messages contain `[stream]` labels and `:a:`
    specifiers, which rich would otherwise read as markup and as an emoji name.
    """
    console.print(f"{indent}{text}", markup=False, emoji=False, highlight=False)


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n:.0f}B"
        n /= 1024
    return f"{n:.1f}TB"


# --------------------------------------------------------------------------- #
# settings plumbing
#
# Defaults come from the library's config.json when it has them, so a tuning
# pass you liked sticks. argparse defaults are None to tell "not passed" from
# "passed the same as the default".


def add_settings_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("audio")
    g.add_argument("--stereo-bitrate")
    g.add_argument("--center", type=float, help="center/dialogue gain in the downmix")
    g.add_argument("--front", type=float)
    g.add_argument("--surround", type=float)
    g.add_argument("--loudnorm", help="loudnorm filter options, or 'off' to skip")
    g.add_argument("--drop-multichannel", action="store_true", default=None,
                   help="do not keep the original 5.1 track alongside the stereo one")
    g.add_argument("--normalize-stereo", action="store_true", default=None,
                   help="also loudness-normalize files that are already stereo")

    g = p.add_argument_group("video")
    g.add_argument("--video-policy", choices=["copy", "auto", "force"],
                   help="auto re-encodes only outliers (default)")
    g.add_argument("--video-threshold-mbps", type=float,
                   help="auto re-encodes above this bitrate")
    g.add_argument("--video-codec")
    g.add_argument("--crf", type=int)
    g.add_argument("--preset")
    g.add_argument("--no-hevc", action="store_true", default=None,
                   help="treat HEVC as NOT direct-playable (older Roku); "
                        "pair with --video-codec libx264")

    g = p.add_argument_group("other")
    g.add_argument("--keep-metadata", action="store_true", default=None,
                   help="do not strip container tags")
    g.add_argument("--sub-lang", help="language code applied to subtitles that lack one")


SETTINGS_ARGS = {
    "stereo_bitrate": "stereo_bitrate", "center": "center", "front": "front",
    "surround": "surround", "loudnorm": "loudnorm", "sub_lang": "sub_lang",
    "video_policy": "video_policy", "video_codec": "video_codec",
    "video_crf": "crf", "video_preset": "preset",
}


def settings_from(a: argparse.Namespace, saved: dict | None = None) -> Settings:
    known = {f.name for f in fields(Settings)}
    st = Settings(**{k: v for k, v in (saved or {}).items() if k in known})
    for attr, argname in SETTINGS_ARGS.items():
        if (v := getattr(a, argname, None)) is not None:
            setattr(st, attr, v)
    if getattr(a, "video_threshold_mbps", None) is not None:
        st.video_bitrate_threshold = int(a.video_threshold_mbps * 1e6)
    if getattr(a, "drop_multichannel", None):
        st.keep_multichannel = False
    if getattr(a, "normalize_stereo", None):
        st.normalize_stereo = True
    if getattr(a, "keep_metadata", None):
        st.strip_metadata = False
    if getattr(a, "no_hevc", None):
        st.hevc_ok = False
    if st.loudnorm.lower() == "off":
        st.loudnorm = ""
    return st


def settings_dict(st: Settings) -> dict:
    return {f.name: getattr(st, f.name) for f in fields(st)}


# --------------------------------------------------------------------------- #
# library resolution / selection


def resolve_library(a: argparse.Namespace, *, needs_index: bool = True) -> Library | None:
    root = getattr(a, "library", None) or getattr(a, "input", None) or state_mod.last_library()
    if root is None:
        console.print("[red]no library known.[/] Start with: "
                      "audadio scan --input /path/to/Movies")
        return None
    lib = Library(Path(root))
    if not lib.root.is_dir():
        console.print(f"[red]not a directory:[/] {lib.root}")
        return None
    if needs_index and not lib.exists:
        console.print(f"[red]{lib.root} has not been scanned yet.[/] Run: audadio scan")
        return None
    return lib


def match(entries: dict[str, Entry], patterns: list[str]) -> list[Entry]:
    """Case-insensitive substring match on title or path; or an exact item id."""
    if not patterns:
        return []
    hits: dict[str, Entry] = {}
    for pat in patterns:
        low = pat.lower()
        for e in entries.values():
            if low in e.rel.lower() or low in e.title.lower() or pat == e.id:
                hits[e.rel] = e
    return sorted(hits.values(), key=lambda e: e.rel)


def entry_table(entries: list[Entry], lib: Library, *, title: str = "") -> Table:
    t = Table(title=title or None, box=None, pad_edge=False, header_style="bold")
    t.add_column("status", width=8)
    t.add_column("movie", overflow="fold")
    t.add_column("size", justify="right", width=8)
    t.add_column("time", justify="right", width=6)
    t.add_column("note", overflow="fold", style="dim")
    for e in entries:
        note = ""
        if e.status == "done" and e.adopted:
            note = "already converted, in place"
        elif e.status == "done":
            delta = e.output_size - e.size
            note = f"{human_size(e.output_size)} ({'+' if delta >= 0 else '-'}" \
                   f"{human_size(abs(delta))}) in {hms(e.seconds)}"
        elif e.status == "failed":
            note = (e.error or "").splitlines()[-1][:60] if e.error else "failed"
            note += f"  (attempt {e.attempts})"
        elif e.status == "queued":
            held = lib.claim_holder(e)
            note = f"running on {held['host']}" if held else "waiting"
        t.add_row(
            f"[{STATUS_STYLE.get(e.status, '')}]{e.status}[/]",
            escape(e.title), human_size(e.size), hms(e.duration), escape(note),
        )
    return t


# --------------------------------------------------------------------------- #
# commands


def cmd_scan(a: argparse.Namespace) -> int:
    lib = resolve_library(a, needs_index=False)
    if lib is None:
        return 2
    lib.ensure()
    state_mod.remember_library(lib.root)

    known = lib.load()
    console.print(f"scanning [bold]{lib.root}[/] …")
    found = find_movies(lib.root)
    entries: dict[str, Entry] = {}
    adopted: list[Entry] = []
    fresh = reused = 0
    # Where each finished movie was written. A file that turns up in the library
    # under one of those names is that output moved back over its original —
    # true of everything converted before outputs carried a stamp.
    by_output = {(Path(e.output).parent.name, Path(e.output).name): e
                 for e in known.values() if e.status == "done" and e.output}

    with console.status("probing") as status:
        for p in found:
            rel = str(p.relative_to(lib.root))
            stat = p.stat()
            prev = known.get(rel)
            # Cached unless the file itself changed — this is what makes a rescan
            # over SMB cheap, since ffprobe is the slow part.
            if (prev and not a.refresh and prev.size == stat.st_size
                    and abs(prev.mtime - stat.st_mtime) < 1 and prev.probe_raw):
                entries[rel] = prev
                reused += 1
                continue
            status.update(f"probing [dim]{escape(rel)}[/]")
            try:
                mf = probe(p)
            except Exception as e:  # a single unreadable file shouldn't kill a scan
                console.print(f"  [yellow]skipped[/] {escape(rel)}: {escape(str(e))}")
                continue
            entries[rel] = Entry(
                rel=rel, size=stat.st_size, mtime=stat.st_mtime,
                duration=mf.duration,
                probe_raw={"format": {"duration": str(mf.duration), "size": str(mf.size),
                                      "format_name": mf.format_name,
                                      "bit_rate": str(mf.overall_bit_rate or ""),
                                      "tags": mf.tags},
                           "streams": [s.raw for s in mf.streams]},
            )
            # Carry state forward for a movie we already worked on.
            if prev:
                for f in ("status", "output", "queued_at", "finished_at", "seconds",
                          "output_size", "attempts", "error", "host", "adopted"):
                    setattr(entries[rel], f, getattr(prev, f))
            elif (is_stamped(mf.tags.get("comment"))
                  or (p.parent.name, p.name) in by_output):
                # No history under this path, but this is one of our outputs
                # moved back over its original, whose extension changed on the
                # way. Don't convert it a second time.
                e = entries[rel]
                e.status, e.adopted = "done", True
                e.output, e.output_size = str(p), stat.st_size
                e.finished_at = stat.st_mtime
                adopted.append(e)
            fresh += 1

    for e in adopted:
        lib.save_state(e)
    lib.save_index(entries)
    gone = set(known) - set(entries)
    line = f"[bold]{len(entries)}[/] movie(s): {fresh} probed, {reused} from cache"
    if gone:
        line += f", {len(gone)} no longer present"
    console.print(line)
    if adopted:
        console.print(f"[green]{len(adopted)}[/] recognised as already converted "
                      f"(moved back over the original) — recorded as done, not queued again")
    lib.save_config(output_root=str(a.output.resolve()) if a.output else None)
    console.print(f"output tree: [bold]{lib.default_output()}[/]")
    print_summary(lib, entries)
    return 0


def print_summary(lib: Library, entries: dict[str, Entry]) -> None:
    counts: dict[str, int] = {}
    for e in entries.values():
        counts[e.status] = counts.get(e.status, 0) + 1
    parts = [f"[{STATUS_STYLE.get(s, '')}]{counts[s]} {s}[/]"
             for s in state_mod.STATUSES if counts.get(s)]
    console.print("  ".join(parts) or "nothing indexed")


def cmd_status(a: argparse.Namespace) -> int:
    lib = resolve_library(a)
    if lib is None:
        return 2
    entries = lib.load()
    console.print(f"[bold]{lib.root}[/]  ->  {lib.default_output()}")
    print_summary(lib, entries)
    active = [e for e in entries.values() if e.status == "queued" and lib.claim_holder(e)]
    for e in active:
        held = lib.claim_holder(e) or {}
        console.print(f"  [cyan]running[/] {escape(e.title)} — {held.get('host')} "
                      f"(started {hms(time.time() - held.get('started', time.time()))} ago)")
    failed = [e for e in entries.values() if e.status == "failed"]
    if failed:
        console.print(f"\n[red]{len(failed)} failed[/] — audadio list --status failed")
    return 0


def cmd_list(a: argparse.Namespace) -> int:
    lib = resolve_library(a)
    if lib is None:
        return 2
    entries = lib.load()
    sel = list(entries.values())
    if a.pattern:
        sel = match(entries, a.pattern)
    if a.status:
        sel = [e for e in sel if e.status == a.status]
    sel.sort(key=lambda e: e.rel)
    if a.limit:
        sel = sel[: a.limit]
    if not sel:
        console.print("[dim]nothing matches[/]")
        return 0
    console.print(entry_table(sel, lib))
    console.print(f"\n{len(sel)} of {len(entries)} movie(s)")
    if a.errors:
        for e in (x for x in sel if x.status == "failed"):
            console.print(f"\n[bold red]{escape(e.title)}[/]")
            raw(e.error or "")
    return 0


def cmd_queue(a: argparse.Namespace) -> int:
    lib = resolve_library(a)
    if lib is None:
        return 2
    entries = lib.load()
    sel = list(entries.values()) if a.all else match(entries, a.pattern)
    if not sel:
        console.print("[yellow]nothing matched[/] — try: audadio list")
        return 1
    if not a.redo:
        sel = [e for e in sel if e.status in ("new", "failed")]
    if a.limit:
        sel = sel[: a.limit]
    if not sel:
        console.print("[dim]already done — pass --redo to queue them again[/]")
        return 0
    if len(sel) > 1 and not (a.all or a.yes):
        console.print(entry_table(sel, lib))
        if input(f"queue these {len(sel)}? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1
    for e in sel:
        e.status = "queued"
        e.queued_at = time.time()
        e.error = None
        lib.save_state(e)
    console.print(f"[yellow]queued {len(sel)}[/] — audadio run")
    return 0


def cmd_unqueue(a: argparse.Namespace) -> int:
    lib = resolve_library(a)
    if lib is None:
        return 2
    entries = lib.load()
    sel = [e for e in (entries.values() if a.all else match(entries, a.pattern))
           if e.status == "queued"]
    for e in sel:
        if lib.claim_holder(e):
            console.print(f"[dim]skipping {escape(e.title)} — running elsewhere[/]")
            continue
        e.status = "new"
        e.queued_at = None
        lib.save_state(e)
    console.print(f"unqueued {len(sel)}")
    return 0


def cmd_retry(a: argparse.Namespace) -> int:
    lib = resolve_library(a)
    if lib is None:
        return 2
    entries = lib.load()
    pool = entries.values() if a.all else match(entries, a.pattern)
    sel = [e for e in pool if e.status == "failed"]
    for e in sel:
        e.status = "queued"
        e.queued_at = time.time()
        e.error = None
        lib.save_state(e)
    console.print(f"[yellow]re-queued {len(sel)} failed movie(s)[/]")
    return 0


def decision_for(lib: Library, e: Entry, out_root: Path, st: Settings) -> dict:
    mf = e.media_file(lib.root)
    out_path = lib.output_for(e, out_root)
    dec = decide(mf, out_path, st)
    dec.sidecars = plan_sidecars(mf.path, out_path, st.sub_lang)
    return dec.to_json()


def cmd_show(a: argparse.Namespace) -> int:
    lib = resolve_library(a)
    if lib is None:
        return 2
    entries = lib.load()
    sel = match(entries, a.pattern)
    if not sel:
        console.print("[yellow]nothing matched[/]")
        return 1
    st = settings_from(a, lib.config().get("settings"))
    out_root = Path(a.output).resolve() if a.output else lib.default_output()
    for e in sel[: a.limit or len(sel)]:
        it = decision_for(lib, e, out_root, st)
        console.print(f"\n[bold]{escape(e.title)}[/]  "
                      f"[{STATUS_STYLE.get(e.status, '')}]{e.status}[/]")
        console.print(f"  source : [dim]{escape(it['source'])}[/]")
        console.print(f"  output : [dim]{escape(it['output'])}[/]")
        console.print(f"  video  : {it['video']['action']:<12} [dim]{it['video']['reason']}[/]")
        console.print(f"  audio  : {it['audio']['action']:<12} [dim]{it['audio']['reason']}[/]")
        renames = [s for s in it["sidecars"] if s["action"] == "rename"]
        console.print(f"  files  : {len(it['sidecars']) - len(renames)} copied, "
                      f"{len(renames)} subtitle(s) renamed")
        for r in renames:
            console.print("           [dim]"
                          f"{escape(Path(r['src']).name)} -> {escape(Path(r['dst']).name)}[/]")
        for n in it["notes"]:
            console.print(f"  note   : [yellow]{n}[/]")
        if e.status == "failed" and e.error:
            console.print("  error  :", style="red")
            raw(e.error, "           ")
        if a.cmd:
            console.print("  cmd    :")
            raw(" ".join(it["ffmpeg_args"]), "           ")
    return 0


def cmd_run(a: argparse.Namespace) -> int:
    lib = resolve_library(a)
    if lib is None:
        return 2
    entries = lib.load()
    st = settings_from(a, lib.config().get("settings"))
    out_root = Path(a.output).resolve() if a.output else lib.default_output()
    if out_root == lib.root or out_root.is_relative_to(lib.root):
        console.print("[red]the output tree must sit outside the library[/]")
        return 2

    queue = sorted((e for e in entries.values() if e.status == "queued"),
                   key=lambda e: e.queued_at or 0)
    if a.limit:
        queue = queue[: a.limit]
    if not queue:
        console.print("[dim]queue is empty[/] — audadio pick, or queue <name>")
        return 0

    console.print(f"[bold]{len(queue)}[/] queued  ->  {out_root}"
                  + ("  [yellow](dry run)[/]" if a.dry_run else ""))
    done = failed = skipped = 0
    failures: list[tuple[Entry, str]] = []

    with RunProgress(console, len(queue)) as bars:
        for e in queue:
            claim = lib.claim(e)
            if claim is None:
                held = lib.claim_holder(e) or {}
                who = f"{held.get('host', '?')} (pid {held.get('pid', '?')})"
                console.print(f"[dim]skip[/] {escape(e.title)} — another runner has it: {who}")
                skipped += 1
                bars.finish_item("")
                continue
            try:
                it = decision_for(lib, e, out_root, st)
                length = e.duration or it["expected_duration"]
                bars.start_item(e.title, length)
                res = apply_mod.run_item(
                    it, dry_run=a.dry_run, overwrite=a.overwrite,
                    on_progress=lambda t, d=length: (bars.tick(t, d), claim.beat()),
                )
                copied = apply_mod.copy_sidecars(it, dry_run=a.dry_run, overwrite=a.overwrite)

                e.attempts += 1
                e.output = it["output"]
                e.seconds = res["seconds"]
                e.finished_at = time.time()
                if res["status"] == "ok":
                    e.status, e.error = "done", None
                    e.output_size = res.get("output_size", 0)
                    delta = e.output_size - e.size
                    note = (f"[green]✓[/] {escape(e.title)} — {hms(res['seconds'])}, "
                            f"{human_size(e.output_size)} "
                            f"({'+' if delta >= 0 else '-'}{human_size(abs(delta))})"
                            f", {len(copied)} sidecar(s)")
                    done += 1
                elif res["status"] == "failed":
                    e.status, e.error = "failed", res.get("detail", "")
                    note = f"[red]✗[/] {escape(e.title)} — see: audadio list --status failed -e"
                    failures.append((e, e.error or ""))
                    failed += 1
                else:
                    e.status = "skipped" if res["status"] == "skipped" else e.status
                    note = f"[dim]-[/] {escape(e.title)} — {res['status']}: {escape(res.get('detail', ''))}"
                    skipped += 1
                if not a.dry_run:
                    lib.save_state(e)
                bars.finish_item(note)
            except KeyboardInterrupt:
                bars.finish_item(f"[yellow]interrupted[/] {escape(e.title)} — still queued")
                claim.release()
                console.print("\n[yellow]stopped.[/] Nothing half-written; run again to resume.")
                return 130
            finally:
                claim.release()

    console.print(f"\n[bold]{done} done[/], {failed} failed, {skipped} skipped")
    for e, err in failures:
        console.print(f"\n[bold red]{escape(e.title)}[/]")
        raw(err)
    if failures:
        console.print(f"\nretry them with: [bold]audadio retry --all[/]")
    return 1 if failed else 0


def cmd_pick(a: argparse.Namespace) -> int:
    lib = resolve_library(a)
    if lib is None:
        return 2
    from .tui import pick

    entries = lib.load()
    chosen = pick(lib, entries)
    if not chosen:
        console.print("[dim]nothing queued[/]")
        return 0
    for e in chosen:
        e.status = "queued"
        e.queued_at = time.time()
        e.error = None
        lib.save_state(e)
    console.print(f"[yellow]queued {len(chosen)}[/] — audadio run")
    return 0


def cmd_prune(a: argparse.Namespace) -> int:
    """Remove originals left beside a converted file. Reports only, unless --delete."""
    lib = resolve_library(a)
    if lib is None:
        return 2
    entries = lib.load()
    by_rel = {e.rel: e for e in entries.values()}

    cands = prune_mod.find_pairs(lib, entries)
    if a.pattern:
        want = {e.rel for e in match(entries, a.pattern)}
        keys = {Path(r).parent.name for r in want}
        cands = [c for c in cands if c.original.parent.name in keys]
    if not cands:
        console.print("[dim]no leftover originals found[/]")
        return 0

    console.print(f"checking {len(cands)} original(s) sitting beside a converted .mp4 …")
    checked = []
    with console.status("probing") as status:
        for c in cands:
            status.update(f"probing [dim]{escape(c.converted.name)}[/]")
            rel = str(c.original.relative_to(lib.root))
            known = by_rel.get(rel)
            checked.append(prune_mod.check(c, known.duration if known else None))

    safe = [c for c in checked if c.ok]
    held = [c for c in checked if not c.ok]
    freed = sum(c.bytes_freed for c in safe)

    if safe:
        t = Table(box=None, pad_edge=False, header_style="bold")
        t.add_column("frees", justify="right", width=9)
        t.add_column("original to remove", overflow="fold")
        t.add_column("verified by", width=11, style="dim")
        for c in sorted(safe, key=lambda c: -c.bytes_freed):
            t.add_row(human_size(c.bytes_freed), escape(c.original.name), c.why_ours)
        console.print(t)
    if held:
        console.print(f"\n[yellow]keeping {len(held)}[/] — not provably safe:")
        for c in held:
            console.print(f"  {escape(c.original.parent.name)}")
            console.print(f"    [dim]{escape(c.reason)}[/]")

    console.print(f"\n[bold]{len(safe)}[/] original(s) safe to remove, "
                  f"freeing [bold]{human_size(freed)}[/]")
    if not safe:
        return 0
    if not a.delete:
        console.print("\nthis was a report only — add [bold]--delete[/] to remove them")
        return 0

    # Deleting a source file cannot be undone, so say exactly what is going and ask.
    if not a.yes:
        console.print(f"\n[bold red]About to permanently delete {len(safe)} original "
                      f"movie file(s), freeing {human_size(freed)}.[/]")
        console.print("[dim]The converted .mp4 beside each one has been verified: "
                      "it is this tool's own output, has a stereo track, and matches "
                      "the original's running time.[/]")
        if input("type 'delete' to proceed: ").strip().lower() != "delete":
            console.print("[dim]nothing deleted[/]")
            return 1

    removed = errors = 0
    for c in safe:
        try:
            c.original.unlink()
            removed += 1
        except OSError as e:
            errors += 1
            console.print(f"[red]could not delete[/] {escape(c.original.name)}: {escape(str(e))}")
    console.print(f"\n[green]removed {removed}[/] original(s)"
                  + (f", {errors} could not be deleted" if errors else ""))
    console.print("run [bold]audadio scan[/] to bring the index back in line")
    return 1 if errors else 0


def cmd_config(a: argparse.Namespace) -> int:
    lib = resolve_library(a, needs_index=False)
    if lib is None:
        return 2
    lib.ensure()
    cfg = lib.config()
    if a.output:
        cfg = lib.save_config(output_root=str(Path(a.output).resolve()))
    st = settings_from(a, cfg.get("settings"))
    if a.save:
        cfg = lib.save_config(settings=settings_dict(st))
        console.print("[green]saved[/] as this library's defaults")
    console.print(f"library     : [bold]{lib.root}[/]")
    console.print(f"output tree : [bold]{lib.default_output()}[/]")
    console.print(f"state       : [dim]{lib.dir}[/]")
    console.print_json(json.dumps(settings_dict(st)))
    return 0


# --------------------------------------------------------------------------- #
# legacy plan / apply, for hand-edited plan files


def cmd_plan(a: argparse.Namespace) -> int:
    src_root = a.input.resolve()
    out_root = (a.output or Path(str(src_root) + "-clean")).resolve()
    if out_root == src_root or out_root.is_relative_to(src_root):
        console.print("[red]--output must be outside --input[/]")
        return 2
    st = settings_from(a)
    movies = find_movies(src_root)
    if a.limit:
        movies = movies[: a.limit]
    items = []
    for p in movies:
        out_path = (out_root / p.relative_to(src_root)).with_suffix(".mp4")
        mf = probe(p)
        dec = decide(mf, out_path, st)
        dec.sidecars = plan_sidecars(p, out_path, st.sub_lang)
        items.append(dec.to_json())
    plan = {"version": 1, "input_root": str(src_root), "output_root": str(out_root),
            "settings": settings_dict(st), "items": items}
    a.plan.write_text(json.dumps(plan, indent=2))
    for it in items:
        console.print(f"  {escape(str(Path(it['source']).relative_to(src_root)))}")
        console.print(f"    video: {it['video']['action']}  audio: {it['audio']['action']}")
        if a.verbose:
            raw(" ".join(it["ffmpeg_args"]), "    ")
    console.print(f"\nwrote {a.plan} — then: audadio apply --plan {a.plan}")
    return 0


def cmd_apply(a: argparse.Namespace) -> int:
    plan = json.loads(a.plan.read_text())
    items = plan["items"][: a.limit] if a.limit else plan["items"]
    failures = []
    with RunProgress(console, len(items)) as bars:
        for it in items:
            label = Path(it["source"]).name
            bars.start_item(label, it.get("expected_duration") or 1)
            res = apply_mod.run_item(it, dry_run=a.dry_run, overwrite=a.overwrite,
                                     on_progress=lambda t, d=it.get("expected_duration") or 1:
                                     bars.tick(t, d))
            apply_mod.copy_sidecars(it, dry_run=a.dry_run, overwrite=a.overwrite)
            if res["status"] == "failed":
                failures.append((label, res.get("detail", "")))
                bars.finish_item(f"[red]✗[/] {label}")
            else:
                bars.finish_item(f"[green]✓[/] {label} — {res['status']} in {hms(res['seconds'])}")
    console.print(f"\n{len(items) - len(failures)} ok, {len(failures)} failed")
    for label, err in failures:
        console.print(f"\n[bold red]{escape(label)}[/]")
        raw(err)
    return 1 if failures else 0


def cmd_scan_legacy(a: argparse.Namespace) -> int:
    """`inspect` — the old scan: print what's in the library without touching state."""
    root = a.input.resolve()
    movies = find_movies(root)
    console.print(f"{len(movies)} video file(s) under {root}\n")
    for p in movies:
        mf = probe(p)
        console.print(f"  [bold]{escape(str(p.relative_to(root)))}[/]")
        console.print(f"    {human_size(mf.size)}  {mf.duration / 60:.0f} min")
        if mf.video:
            v, vbr = mf.video, mf.video_bit_rate
            rate = f" {vbr / 1e6:.2f} Mbps" if vbr else ""
            console.print(f"    video: {v.codec} {v.profile} {v.width}x{v.height}{rate}")
        for s in mf.audio:
            console.print(f"    audio: {s.codec} {s.channels}ch [{s.channel_layout}] "
                          f"lang={s.language or '-'}")
        for s in mf.subtitles:
            console.print(f"    subs : {s.codec} lang={s.language or '-'}")
    return 0


# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="audadio", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def lib_arg(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--library", type=Path,
                        help="library root (remembered after the first scan)")

    s = sub.add_parser("scan", help="index the library; incremental and cached")
    s.add_argument("--input", type=Path, help="library root (first time only)")
    lib_arg(s)
    s.add_argument("--output", type=Path, help="remember this as the output tree")
    s.add_argument("--refresh", action="store_true", help="re-probe everything, ignore the cache")
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("status", help="one-line summary of the library")
    lib_arg(s)
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("list", help="list movies and their state")
    lib_arg(s)
    s.add_argument("pattern", nargs="*")
    s.add_argument("--status", choices=state_mod.STATUSES)
    s.add_argument("--limit", type=int)
    s.add_argument("-e", "--errors", action="store_true", help="print full error text")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("queue", help="add movies to the queue by name")
    lib_arg(s)
    s.add_argument("pattern", nargs="*")
    s.add_argument("--all", action="store_true", help="the whole library")
    s.add_argument("--limit", type=int)
    s.add_argument("--redo", action="store_true", help="include movies already done")
    s.add_argument("-y", "--yes", action="store_true", help="don't ask")
    s.set_defaults(func=cmd_queue)

    s = sub.add_parser("unqueue", help="take movies back out of the queue")
    lib_arg(s)
    s.add_argument("pattern", nargs="*")
    s.add_argument("--all", action="store_true")
    s.set_defaults(func=cmd_unqueue)

    s = sub.add_parser("retry", help="re-queue failed movies")
    lib_arg(s)
    s.add_argument("pattern", nargs="*")
    s.add_argument("--all", action="store_true")
    s.set_defaults(func=cmd_retry)

    s = sub.add_parser("show", help="what would happen to a movie, and why")
    lib_arg(s)
    s.add_argument("pattern", nargs="+")
    s.add_argument("--output", type=Path)
    s.add_argument("--limit", type=int)
    s.add_argument("--cmd", action="store_true", help="also print the ffmpeg command")
    add_settings_args(s)
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("run", help="work the queue")
    lib_arg(s)
    s.add_argument("--output", type=Path, help="override the output tree")
    s.add_argument("--limit", type=int, help="only do the first N")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--overwrite", action="store_true", help="redo items whose output exists")
    add_settings_args(s)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("pick", help="browse and queue interactively")
    lib_arg(s)
    s.set_defaults(func=cmd_pick)

    s = sub.add_parser("prune", help="remove originals left beside a converted .mp4")
    lib_arg(s)
    s.add_argument("pattern", nargs="*", help="limit to matching movies")
    s.add_argument("--delete", action="store_true",
                   help="actually delete (default is a report only)")
    s.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    s.set_defaults(func=cmd_prune)

    s = sub.add_parser("config", help="show or save this library's defaults")
    lib_arg(s)
    s.add_argument("--output", type=Path, help="set the output tree")
    s.add_argument("--save", action="store_true", help="save the given settings as defaults")
    add_settings_args(s)
    s.set_defaults(func=cmd_config)

    s = sub.add_parser("inspect", help="print what's in a library, without using state")
    s.add_argument("--input", type=Path, required=True)
    s.set_defaults(func=cmd_scan_legacy)

    s = sub.add_parser("plan", help="write a standalone plan file")
    s.add_argument("--input", type=Path, required=True)
    s.add_argument("--output", type=Path)
    s.add_argument("--plan", type=Path, default=Path("plan.json"))
    s.add_argument("--limit", type=int)
    s.add_argument("-v", "--verbose", action="store_true")
    add_settings_args(s)
    s.set_defaults(func=cmd_plan)

    s = sub.add_parser("apply", help="run a standalone plan file")
    s.add_argument("--plan", type=Path, default=Path("plan.json"))
    s.add_argument("--limit", type=int)
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--overwrite", action="store_true")
    s.set_defaults(func=cmd_apply)

    a = p.parse_args(argv)
    try:
        require_tools("ffmpeg", "ffprobe")
    except ToolMissing as e:
        console.print(f"[red]error:[/] {e}")
        return 2
    try:
        return a.func(a)
    except KeyboardInterrupt:
        console.print("\n[yellow]interrupted[/]")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
