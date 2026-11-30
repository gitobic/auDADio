"""The `pick` screen: filter the library, mark a few movies, queue them.

Deliberately one screen. It is a view over the ledger, not a second way to
drive the tool — everything it does, `queue` does from the command line.
"""

from __future__ import annotations

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import DataTable, Footer, Header, Input, Static

from .state import Entry, Library

STATUS_MARK = {
    "new": "", "queued": "queued", "done": "done",
    "failed": "failed", "skipped": "skipped",
}


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n:.0f}B"
        n /= 1024
    return f"{n:.1f}TB"


def hms(seconds: float) -> str:
    m, s = divmod(int(max(seconds, 0)), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class PickApp(App[list[str]]):
    CSS = """
    Screen { layers: base; }
    #filter { dock: top; border: none; background: $surface; }
    #summary { height: 1; padding: 0 1; color: $text-muted; }
    DataTable { height: 1fr; }
    """

    BINDINGS = [
        Binding("space", "toggle", "mark"),
        Binding("a", "mark_visible", "mark all shown"),
        Binding("n", "clear_marks", "clear marks"),
        Binding("enter", "confirm", "queue marked"),
        Binding("escape", "quit_empty", "cancel"),
        Binding("ctrl+c", "quit_empty", "cancel", show=False),
    ]

    def __init__(self, lib: Library, entries: dict[str, Entry]):
        super().__init__()
        self.lib = lib
        self.entries = entries
        self.order: list[Entry] = sorted(entries.values(), key=lambda e: e.rel)
        self.marked: set[str] = set()
        self.shown: list[Entry] = []

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Vertical():
            yield Input(placeholder="filter — type part of a title", id="filter")
            yield DataTable(cursor_type="row", zebra_stripes=True)
            # Inside the column, not docked: a second bottom dock would land on
            # the same row as the Footer and be painted over.
            yield Static(id="summary")
        yield Footer()

    def on_mount(self) -> None:
        self.title = "auDADio"
        self.sub_title = str(self.lib.root)
        t = self.query_one(DataTable)
        t.add_column(" ", width=2, key="mark")
        t.add_column("movie", width=52, key="title")
        t.add_column("size", width=9, key="size")
        t.add_column("length", width=8, key="len")
        t.add_column("state", width=9, key="state")
        self.refresh_rows("")
        t.focus()

    # -- rendering --------------------------------------------------------- #

    def refresh_rows(self, needle: str) -> None:
        t = self.query_one(DataTable)
        t.clear()
        low = needle.lower().strip()
        self.shown = [e for e in self.order
                        if not low or low in e.title.lower() or low in e.rel.lower()]
        for e in self.shown:
            t.add_row(
                "●" if e.rel in self.marked else " ",
                e.title,
                human_size(e.size),
                hms(e.duration),
                STATUS_MARK.get(e.status, e.status),
                key=e.rel,
            )
        self.update_summary()

    def update_summary(self) -> None:
        counts: dict[str, int] = {}
        for e in self.entries.values():
            counts[e.status] = counts.get(e.status, 0) + 1
        bits = [f"{n} {s}" for s, n in sorted(counts.items()) if n]
        marked_size = sum(e.size for e in self.entries.values() if e.rel in self.marked)
        # DataTable's own hidden Enter binding shadows ours in the Footer, so the
        # most important key gets spelled out here instead.
        hint = (f"[b]{len(self.marked)} marked[/] ({human_size(marked_size)}) — enter to queue"
                if self.marked else "enter queues the row under the cursor")
        self.query_one("#summary", Static).update(
            f"{len(self.shown)} shown · " + " · ".join(bits) + f"  —  {hint}"
        )

    # -- actions ----------------------------------------------------------- #

    def _cursor_entry(self) -> Entry | None:
        t = self.query_one(DataTable)
        if not self.shown or t.cursor_row is None:
            return None
        try:
            return self.shown[t.cursor_row]
        except IndexError:
            return None

    def action_toggle(self) -> None:
        e = self._cursor_entry()
        if e is None:
            return
        t = self.query_one(DataTable)
        row = t.cursor_row
        if e.rel in self.marked:
            self.marked.discard(e.rel)
            t.update_cell(e.rel, "mark", " ")
        else:
            self.marked.add(e.rel)
            t.update_cell(e.rel, "mark", "●")
        self.update_summary()
        if row is not None and row + 1 < len(self.shown):
            t.move_cursor(row=row + 1)

    def action_mark_visible(self) -> None:
        for e in self.shown:
            self.marked.add(e.rel)
        self.refresh_rows(self.query_one(Input).value)

    def action_clear_marks(self) -> None:
        self.marked.clear()
        self.refresh_rows(self.query_one(Input).value)

    def action_confirm(self) -> None:
        # Enter with nothing marked takes the row under the cursor — the common case.
        if not self.marked and (e := self._cursor_entry()):
            self.marked.add(e.rel)
        self.exit(sorted(self.marked))

    def action_quit_empty(self) -> None:
        self.exit([])

    def on_data_table_row_selected(self) -> None:
        # DataTable claims Enter for its own row selection before an app binding
        # sees it, so confirm from the event it raises instead.
        self.action_confirm()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.refresh_rows(event.value)

    def on_input_submitted(self) -> None:
        self.query_one(DataTable).focus()


def pick(lib: Library, entries: dict[str, Entry]) -> list[Entry]:
    if not entries:
        return []
    chosen = PickApp(lib, entries).run() or []
    return [entries[rel] for rel in chosen if rel in entries]
