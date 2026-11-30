# auDADio

*Pronounced "aw-DAD-ee-oh". The cure for turning the TV way up to hear what they said.*

Most movies and shows ship with 5.1 surround audio. On a TV or a soundbar, that
gets folded down to stereo with a formula that buries dialogue under music and
explosions, so you ride the volume all evening. auDADio adds a properly mixed
stereo track to each file: center channel (where the voices live) up, surrounds
down, LFE out, and loudness levelled. Your player picks that track by default.

While it's in there it also tidies the rest of the file: stale container tags
stripped, chapters kept, sidecar subtitles renamed so media servers find them,
and video copied untouched unless it is an outlier worth re-encoding.

It was built for a Plex server on a NAS feeding a Roku and a soundbar, but
nothing in it depends on that setup. Any library of video files played back on
stereo speakers can use it.

It writes a **parallel output tree**, so converting never touches an original.
You can A/B the results and then swap the tree in yourself when you're happy.
The one command that does delete originals is `prune`, and only ones it can
prove are superseded.

## Requires

```sh
brew install ffmpeg   # or your platform's package manager
```

and [uv](https://docs.astral.sh/uv/) to run it:

```sh
git clone https://github.com/gitobic/auDADio.git && cd auDADio
uv run audadio --help
```

## Use

```sh
# 1. index the library — once. Incremental and cached afterwards.
uv run audadio scan --input "/Volumes/video/Movies"

# 2. pick a few titles to work on
uv run audadio pick                    # interactive: filter, mark, queue
uv run audadio queue "Some Movie"      # or by name

# 3. convert them, with live progress
uv run audadio run
```

After the first `scan` the library is remembered, so the later commands take no
arguments. Come back whenever — `status` says where you left off:

```
audadio status       412 movies: 37 done, 3 queued, 2 failed
audadio list         every movie and its state
audadio show NAME    what would happen to it, and why (--cmd for the ffmpeg line)
audadio retry --all  re-queue whatever failed
audadio prune        after a swap-in: which originals are now redundant
```

Any of these takes `--library PATH` to act on a library other than the
remembered one.

`run` prints a bar per movie with percentage, speed and ETA, and a second bar
for the queue. It is safe to Ctrl-C: the movie in flight is abandoned rather
than half-written, stays queued, and the next `run` picks it up.

Failures never stop the queue. The rest keep going and every error is printed
in full at the end, with `retry` to re-queue them.

## Which library a command acts on

`scan` learns the library from `--input` and remembers it on this machine. Every
command after that resolves the library in this order:

| | |
|---|---|
| `--library PATH` | wins over everything; use it to act on a library that isn't the remembered one |
| `--input PATH` | `scan` only — names a library for the first time |
| `$AUDADIO_LIBRARY` | an environment default, handy per shell or per script |
| remembered | `~/.config/audadio/pointer.json`, written by the last `scan` |

`--library` is accepted by `scan`, `status`, `list`, `queue`, `unqueue`, `retry`,
`show`, `run`, `pick`, `prune` and `config`:

```sh
# the remembered library
audadio status

# a different one, without disturbing what is remembered
audadio status --library "/Volumes/video/Kids Movies"
```

Only the remembered *pointer* is per-machine — everything that matters (the
index, what is done, what is queued) lives with the library itself, so another
Mac needs one `scan --input` and is then in step with the first.

`plan`, `apply` and `inspect` are the exception: they take `--input` and ignore
the shared state entirely.

## State, and working from more than one Mac

State lives in `.audadio/` **inside the library**, not on any one machine,
so several Macs can share one queue over SMB. The index is one file; everything
that changes is one small file per movie, so two machines can never overwrite
each other's results.

Before working on a movie a runner takes a claim, which is an atomic
create — so you can open three terminals, run `run` in each, and they will
divide the queue between them rather than all encoding the same film. Claims
carry a heartbeat; if a machine dies or a laptop closes, its claim goes stale
after five minutes and the work is picked up again instead of being stranded.

The output tree defaults to `<library>-clean` alongside the library, and always
mirrors the library's own folder layout — so a movie lands in its own folder,
whatever path you happened to type. `audadio config --output ...` changes
it; `config --save` stores your tuning as the library's defaults so you don't
retype them.

## What it does

**Audio (the point of the exercise).** Multichannel sources get a second audio
track added: a downmix that boosts the center channel, pulls back the surrounds
and drops LFE entirely, then loudness-normalizes to -16 LUFS. That track is
marked default, so Plex sends it to the Roku instead of asking the NAS to
downmix 5.1 with a formula that buries dialogue. The original 5.1 is kept as
track 2 (`--drop-multichannel` to discard it). Already-stereo files are copied
untouched unless you pass `--normalize-stereo`.

Tuning knobs: `--center 0.9 --front 0.6 --surround 0.4`, `--stereo-bitrate 192k`,
`--loudnorm "I=-16:TP=-1.5:LRA=11"` (or `--loudnorm off`). Worth trying one
movie by ear before batching.

**Video.** Copied, not re-encoded, by default. A typical library encode is
already ~2 Mbps H.264; re-encoding costs an hour of CPU to make it look worse.
`--video-policy auto` (the default) only re-encodes outliers: anything that is
neither H.264 nor HEVC, or anything above `--video-threshold-mbps 6`. `copy`
never re-encodes, `force` always does.

HEVC counts as direct-playable, so an HEVC source is copied rather than
re-encoded — any Roku worth pointing this at plays it, and re-encoding HEVC into
HEVC spends an hour to lose a generation of quality. Copied HEVC is tagged
`hvc1`, without which Plex sees `hev1` and refuses to direct-play. Pass
`--no-hevc` for an older box, and pair it with `--video-codec libx264` so the
output is actually something that box can play.

Bitrates are read from the container, not from stream tags: MKV `BPS` tags are
routinely stale and will claim 40 Mbps inside a 1.4 Mbps file. A stream cannot
outrun the file holding it, so a tag that does is discarded.

A 10-bit source stays 10-bit when re-encoded to HEVC, rather than being flattened
to 8-bit and losing its HDR grade.

**Metadata.** Container tags are stripped (`encoder`, stray `creation_time`,
release-group leftovers), a clean `title` is set, chapters are preserved, and
`+faststart` is applied. `--keep-metadata` disables the strip. The `.nfo` /
`-mediainfo.xml` / artwork files are what Plex actually reads for metadata —
those are copied through verbatim.

**Subtitles.** Sidecar `.srt` files are renamed to `<video stem>.en.srt`, which
is what Plex needs to auto-detect them (`--sub-lang` to change; existing
language codes and `.forced` / `.sdh` flags are preserved). Kept as sidecars
rather than embedded — Roku's handling of mp4 `mov_text` is poor.

## Safety

Each movie encodes to a `.part.mp4`, is verified (duration within 2s of source,
expected streams present, stereo track really is 2ch), and only then moved into
place. A failed or interrupted run leaves no partial file behind.

Run it on a desktop machine against the NAS over SMB, not on the NAS itself.

## Replacing the originals

The output tree is a staging area. Once you have checked a batch, you can move
the converted files back over the originals and delete the clean copies to get
the space back.

That renames the file: sources are mostly `.m4v` / `.mkv`, and every output is
`.mp4`. The path alone therefore stops identifying a movie, and a naive rescan
would treat the finished file as a brand-new one and convert it all over again.

It doesn't. Every output carries an `audadio/1` stamp in its container
comment, and a rescan recognises that stamp and records the movie as **done**
instead of queueing it. Files converted before the stamp existed are matched
against the output path the ledger recorded for them, so they are recognised
too. A rescan after a swap-in reports:

```
41 recognised as already converted (moved back over the original)
   — recorded as done, not queued again
```

So the order below is safe, in whatever batches you like:

```sh
audadio run                  # convert a batch
# check them, move them over the originals, delete the clean copies
audadio scan                 # picks up the swap, keeps them done
```

To deliberately redo one after swapping it in, `audadio queue NAME --redo`.

### Clearing out the originals

Copying the output over the library leaves two files per movie wherever the
container changed — `Movie (2018).m4v` beside `Movie (2018).mp4`. `prune` finds
those pairs.

**`prune` reports; `prune --delete` acts.** Both do the identical scan and print
the identical list. Without `--delete` nothing is touched, so it is safe to run
as often as you like:

```sh
audadio prune --library /Volumes/video/Movies
```

```
checking 92 original(s) sitting beside a converted .mp4 …
    frees  original to remove                       verified by
   12.5GB  Example Film (2017) 1080p DTS-HD.mkv     stamp
    4.9GB  Another Film (1979) 1080p AAC.m4v        ledger+size
    ...

keeping 4 — not provably safe:
  Third Film (1986)
    the .mp4 is +4.9s against the original (7473.6s vs 7478.5s)
  Fourth Film (1989)
    the .mp4 is not one of ours (no stamp, not in the ledger)

88 original(s) safe to remove, freeing 230.9GB

this was a report only — add --delete to remove them
```

Adding `--delete` prints the same list, then asks:

```
About to permanently delete 88 original movie file(s), freeing 230.9GB.
type 'delete' to proceed:
```

You have to type the word `delete`. Anything else prints `nothing deleted` and
exits without touching a file. On confirmation the originals go, every `.mp4`
stays, and you are reminded to re-run `scan` so the index matches the library
again. `-y` skips the prompt — reasonable in a script, not at the keyboard.

#### What earns an original its deletion

Never the file date. Dates are not a reliable signal: a library can easily hold
an `.mp4` *older* than the original next to it, and when that happens
"delete the older file" would destroy the converted copy and keep the original.

Instead, an original is removed only when the `.mp4` beside it passes every check:

- **it is provably this tool's output** — either it carries the `audadio/1`
  stamp, or, for a conversion made before the stamp existed, it is the exact byte
  size the ledger recorded writing. Sharing a filename with a ledger row is not
  enough; a differently-sourced `.mp4` dropped into the folder is rejected on size.
- **it has a stereo first track** — the entire point of the exercise
- **it has video and audio streams at all**
- **it matches the original's running time** within two seconds

Anything that fails is kept, with the reason printed. A held-back movie usually
means something worth looking at rather than a quirk of the checks — a `+4.9s`
mismatch is a real truncation, not a rounding artifact.

## Plan files

`plan` and `apply` still exist for the case the queue doesn't cover: a plain
JSON file holding the exact `ffmpeg` command for every movie, which you can
edit by hand before running it. They ignore the shared state entirely.

```sh
uv run audadio plan --input SRC --output DST --plan plan.json -v
uv run audadio apply --plan plan.json
```

`inspect --input SRC` prints what is in a library without touching state.

## Upgrading from movie-cleanup

auDADio used to be called `movie-cleanup`. Libraries set up under the old name
keep working with nothing to do: the `.movie-cleanup/` state folder is renamed
to `.audadio/` the first time a library is opened, files stamped
`movie-cleanup/1` are still recognised as converted, and the old remembered
library and `MOVIE_CLEANUP_LIBRARY` are still read.
