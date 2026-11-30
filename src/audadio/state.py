"""Shared state, kept next to the library so several Macs can work the same pile.

Layout, under `<library>/.audadio/` (`.movie-cleanup/` before the rename):

    config.json         library root, default output root, saved settings
    index.json          the scan: one entry per movie, with its cached ffprobe
    items/<id>.json     mutable per-movie state (queued / done / failed)
    claims/<id>.json    "a runner has this one right now", with a heartbeat

The split matters. `index.json` has a single writer (`scan`) and is rewritten
whole; the mutable bits live in one small file per movie, so two runners on two
machines can never clobber each other's results. Claims are created with
`O_EXCL`, which is atomic even over SMB, so two runners can't take the same
movie — and they carry a heartbeat, so a closed laptop doesn't strand work.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path

from .probe import MediaFile, Stream

STATE_DIRNAME = ".audadio"
LEGACY_STATE_DIRNAME = ".movie-cleanup"  # before the rename to auDADio
INDEX_VERSION = 2
# A claim whose heartbeat is older than this is assumed dead and may be taken.
CLAIM_STALE_SECONDS = 300
HEARTBEAT_INTERVAL = 30

STATUSES = ("new", "queued", "done", "failed", "skipped")

# Local pointer file, so you only name the library once per machine.
POINTER = Path.home() / ".config" / "audadio" / "pointer.json"
LEGACY_POINTER = Path.home() / ".config" / "movie-cleanup" / "pointer.json"


def item_id(rel: str) -> str:
    return hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16]


def write_atomic(path: Path, text: str) -> None:
    """Write via a same-directory temp file; os.replace is atomic on SMB too."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


# --------------------------------------------------------------------------- #
# the library pointer


def remember_library(root: Path) -> None:
    POINTER.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(POINTER, json.dumps({"library": str(root)}, indent=2))


def last_library() -> Path | None:
    if env := os.environ.get("AUDADIO_LIBRARY") or os.environ.get("MOVIE_CLEANUP_LIBRARY"):
        return Path(env)
    d = read_json(POINTER) or read_json(LEGACY_POINTER) or {}
    return Path(d["library"]) if d.get("library") else None


# --------------------------------------------------------------------------- #
# entries


@dataclass
class Entry:
    """One movie: what the scan found, plus where it got to."""

    rel: str
    size: int
    mtime: float
    duration: float
    probe_raw: dict = field(default_factory=dict, repr=False)
    # mutable state
    status: str = "new"
    output: str | None = None
    queued_at: float | None = None
    finished_at: float | None = None
    seconds: float = 0.0
    output_size: int = 0
    attempts: int = 0
    error: str | None = None
    host: str | None = None
    adopted: bool = False  # recognised by its stamp, not converted by this machine

    @property
    def id(self) -> str:
        return item_id(self.rel)

    @property
    def title(self) -> str:
        # The folder name is the reliable one; tinyMediaManager writes it.
        parent = Path(self.rel).parent.name
        return parent or Path(self.rel).stem

    def media_file(self, library_root: Path) -> MediaFile:
        return media_from_raw(library_root / self.rel, self.probe_raw)

    def index_json(self) -> dict:
        return {"size": self.size, "mtime": self.mtime,
                "duration": self.duration, "probe": self.probe_raw}

    def state_json(self) -> dict:
        return {
            "rel": self.rel, "status": self.status, "output": self.output,
            "queued_at": self.queued_at, "finished_at": self.finished_at,
            "seconds": self.seconds, "output_size": self.output_size,
            "attempts": self.attempts, "error": self.error, "host": self.host,
            "adopted": self.adopted,
        }


def media_from_raw(path: Path, raw: dict) -> MediaFile:
    fmt = raw.get("format", {})
    br = str(fmt.get("bit_rate", ""))
    return MediaFile(
        path=path,
        duration=float(fmt.get("duration", 0.0)),
        size=int(fmt.get("size", 0)),
        format_name=fmt.get("format_name", "?"),
        overall_bit_rate=int(br) if br.isdigit() else None,
        streams=[Stream.from_json(s) for s in raw.get("streams", [])],
        tags=fmt.get("tags") or {},
    )


# --------------------------------------------------------------------------- #
# the library


class Library:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.dir = self.root / STATE_DIRNAME
        legacy = self.root / LEGACY_STATE_DIRNAME
        if not self.dir.exists() and legacy.is_dir():
            # A library first scanned under the old name: adopt its state in
            # place. A directory rename is atomic, SMB included; if it is
            # refused (read-only share), keep working from the old folder.
            try:
                legacy.rename(self.dir)
            except OSError:
                self.dir = legacy
        self.items = self.dir / "items"
        self.claims = self.dir / "claims"

    # -- setup ------------------------------------------------------------- #

    def ensure(self) -> None:
        for d in (self.dir, self.items, self.claims):
            d.mkdir(parents=True, exist_ok=True)

    @property
    def exists(self) -> bool:
        return (self.dir / "index.json").exists()

    # -- config ------------------------------------------------------------ #

    def config(self) -> dict:
        return read_json(self.dir / "config.json") or {}

    def save_config(self, **kw) -> dict:
        cfg = {**self.config(), **{k: v for k, v in kw.items() if v is not None}}
        write_atomic(self.dir / "config.json", json.dumps(cfg, indent=2))
        return cfg

    def default_output(self) -> Path:
        if out := self.config().get("output_root"):
            return Path(out)
        return self.root.with_name(self.root.name + "-clean")

    def output_for(self, entry: Entry, out_root: Path) -> Path:
        """Mirror the library's own layout — never whatever path was typed today."""
        return (out_root / entry.rel).with_suffix(".mp4")

    # -- index ------------------------------------------------------------- #

    def load(self) -> dict[str, Entry]:
        """Every known movie, index merged with its mutable state."""
        idx = read_json(self.dir / "index.json") or {}
        entries: dict[str, Entry] = {}
        for rel, d in (idx.get("entries") or {}).items():
            entries[rel] = Entry(
                rel=rel, size=d.get("size", 0), mtime=d.get("mtime", 0.0),
                duration=d.get("duration", 0.0), probe_raw=d.get("probe") or {},
            )
        # Overlay state. Only touched movies have a state file, so this stays cheap.
        if self.items.is_dir():
            for f in self.items.glob("*.json"):
                st = read_json(f)
                if not st or st.get("rel") not in entries:
                    continue
                e = entries[st["rel"]]
                for k, v in st.items():
                    if k != "rel" and hasattr(e, k):
                        setattr(e, k, v)
        return entries

    def save_index(self, entries: dict[str, Entry]) -> None:
        self.ensure()
        write_atomic(self.dir / "index.json", json.dumps({
            "version": INDEX_VERSION,
            "library_root": str(self.root),
            "generated": time.time(),
            "entries": {rel: e.index_json() for rel, e in sorted(entries.items())},
        }, indent=1))

    def save_state(self, entry: Entry) -> None:
        self.ensure()
        entry.host = entry.host or socket.gethostname()
        write_atomic(self.items / f"{entry.id}.json", json.dumps(entry.state_json(), indent=2))

    # -- claims ------------------------------------------------------------ #

    def claim(self, entry: Entry) -> "Claim | None":
        """Take exclusive ownership of one movie, or None if someone else has it."""
        self.ensure()
        path = self.claims / f"{entry.id}.json"
        payload = json.dumps({
            "rel": entry.rel, "host": socket.gethostname(),
            "pid": os.getpid(), "started": time.time(), "heartbeat": time.time(),
        }, indent=2)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            held = read_json(path) or {}
            age = time.time() - float(held.get("heartbeat") or 0)
            if age < CLAIM_STALE_SECONDS:
                return None
            # Stale: the holder died or the laptop closed. Take it over.
            write_atomic(path, payload)
            return Claim(path, entry)
        with os.fdopen(fd, "w") as fh:
            fh.write(payload)
        return Claim(path, entry)

    def claim_holder(self, entry: Entry) -> dict | None:
        held = read_json(self.claims / f"{entry.id}.json")
        if not held:
            return None
        if time.time() - float(held.get("heartbeat") or 0) >= CLAIM_STALE_SECONDS:
            return None
        return held


class Claim:
    """A held claim. Beat it periodically; release it when done."""

    def __init__(self, path: Path, entry: Entry):
        self.path = path
        self.entry = entry
        self._last = time.time()

    def beat(self) -> None:
        if time.time() - self._last < HEARTBEAT_INTERVAL:
            return
        self._last = time.time()
        d = read_json(self.path) or {}
        d["heartbeat"] = self._last
        try:
            write_atomic(self.path, json.dumps(d, indent=2))
        except OSError:
            pass  # a lost heartbeat only risks another runner taking over later

    def release(self) -> None:
        self.path.unlink(missing_ok=True)

    def __enter__(self) -> "Claim":
        return self

    def __exit__(self, *exc) -> None:
        self.release()
