![auDADio — Turn up the dialogue, not the TV. Clearer dialogue, stereo downmix, TV + soundbar friendly.](assets/banner.svg)

# auDADio

*Say it like "aw-DAD-ee-oh". Hear what people say without turning up the TV!*

## What is auDADio?

Have you ever turned up the TV to hear someone talk, only to have the next big action scene be way too loud?

Many movies and shows use 5.1 surround sound. When a TV or soundbar turns that sound into stereo (left and right speakers), music and sound effects can drown out the voices.

auDADio helps fix this. It adds a new stereo audio track to your movie files. It makes voices louder, turns down surround sounds, removes the extra deep bass channel (LFE), and helps keep the sound level steady. Your player uses this new track first.

It also cleans up file details, keeps movie chapters, fixes subtitle file names, and keeps the original video quality whenever possible.

auDADio was made for Plex, a NAS (network storage), a Roku, and a soundbar. But you do not need all of these. It can help with any collection of video files played on stereo speakers.

**Your original files are safe during conversion.** New files go into a separate folder with the same folder layout. You can watch both versions before deciding which one to keep. The `prune` command can delete old files, but only when you ask it to and the files pass its safety checks.

## What you need

First, install FFmpeg. This is the tool that works with your video and sound files.

On a Mac with Homebrew:

```sh
brew install ffmpeg
```

On Linux or Windows, install FFmpeg with your usual package manager.

You also need [uv](https://docs.astral.sh/uv/) to run auDADio.

Get auDADio from GitHub, open its folder, and view the help menu:

```sh
git clone https://github.com/gitobic/auDADio.git && cd auDADio
uv run audadio --help
```

## Quick start

There are three main steps:

1. Scan your movie folder to make a list of your movies.
2. Pick the movies you want to fix. This makes a work list called a queue.
3. Run auDADio to make the new movie files.

```sh
# 1. scan your movie folder (the first time takes longest)
uv run audadio scan --input "/Volumes/video/Movies"

# 2. choose some movies to fix
uv run audadio pick                    # choose from a list
uv run audadio queue "Some Movie"      # or add one by name

# 3. make the new files, with a progress bar
uv run audadio run
```

The first scan builds a list of your movies. Later scans reuse saved results and check for changes.

After your first scan, auDADio remembers your movie folder. You do not need to enter its path each time.

### Other useful commands

| Command | What it does |
|---|---|
| `audadio status` | Shows a short summary, such as `412 movies: 37 done, 3 queued, 2 failed`. |
| `audadio list` | Lists every movie and whether it is new, queued, done, or failed. |
| `audadio show NAME` | Shows what auDADio would do to one movie, and why. Add `--cmd` to see the FFmpeg command. |
| `audadio retry --all` | Puts every failed movie back on the work list. |
| `audadio prune` | After you copy new files into your library, shows which old files are no longer needed. |

Replace `NAME` with the name of a movie.

Use `--library PATH` to work on a different movie folder. Replace `PATH` with the path to that folder.

### Watching your progress

When you use `run`, you see two progress bars:

- One shows how much of the current movie is done, how fast it is going, and how much time is left (ETA).
- The other shows the progress of your full work list.

You can press Ctrl-C to stop safely. The unfinished movie stays on the work list. The next time you use `run`, auDADio will try it again.

If one movie fails, the others keep going. You will see the full error messages at the end. Use `retry` to add failed movies back to your work list.

## Choosing a movie library

A library is a folder that holds your movies or shows.

The `scan` command uses `--input` to find your library and remember it. When you run another command, auDADio checks these settings from top to bottom. It uses the first one it finds.

| Setting | What it means |
|---|---|
| `--library PATH` | Your first choice. Use this to pick a different library. |
| `--input PATH` | Used by `scan` to name a library for the first time. |
| `$AUDADIO_LIBRARY` | A default folder set in your terminal or script. |
| Remembered library | The last library saved by `scan` in `~/.config/audadio/pointer.json`. |

You can use `--library` with `scan`, `status`, `list`, `queue`, `unqueue`, `retry`, `show`, `run`, `pick`, `prune`, and `config`.

For example:

```sh
# the library auDADio remembers
audadio status

# a different library (auDADio still remembers the first one)
audadio status --library "/Volumes/video/Kids Movies"
```

The `plan`, `apply`, and `inspect` tools work outside the shared work list. See the Plan files section for how to use them.

## Using more than one Mac

auDADio saves its work records (called state) in a folder named `.audadio/` inside your movie library.

This lets several Macs share the same work list over SMB, a way to share files on a network. The movie list is saved in one file. Each movie also has its own small work record. This keeps computers from writing over each other's results.

Each Mac only remembers where the library is. To use the same library on another Mac, run `scan --input` with the library path once on that Mac. It then sees the same movie list and work list.

Before a computer starts a movie, it claims that job. Only one worker can make that claim at a time.

You can even open three terminal windows and start `run` in each one. They will share the work instead of fixing the same movie at the same time.

Each claim sends a regular check-in called a heartbeat. If a computer shuts down or a laptop closes, the claim expires after five minutes without a check-in. Another worker can then take over the job.

### Where do the new files go?

By default, auDADio makes a new folder named `<library>-clean` next to your library. It keeps the same folder layout as the original library.

For example, a library named `Movies` gets a new folder named `Movies-clean`.

Use `audadio config --output ...` to change the output folder. Use `config --save` to save your settings for that library so you do not have to enter them again.

## What auDADio changes

### Audio (sound)

This is the main reason to use auDADio.

For movies with surround sound, auDADio makes a new stereo track. It:

- Makes the center channel (where most voices are heard) louder.
- Turns down the surround channels.
- Leaves out the LFE channel (extra deep bass).
- Sets the loudness to -16 LUFS, a standard way to measure sound levels.

The new stereo track becomes track 1 and is marked as the default. Plex can send it to your Roku instead of asking the NAS to mix the sound into stereo.

The original 5.1 sound stays as track 2. Use `--drop-multichannel` if you do not want to keep it in the new file.

![Diagram of the stereo downmix: from a 5.1 track, center (dialogue) goes into both stereo channels at 0.9, left and right at 0.6, the surrounds at 0.4, and the LFE bass channel is left out. The stereo result is leveled to -16 LUFS and becomes track 1, the default; the original 5.1 is copied unchanged as track 2.](assets/audio-downmix.svg)

If a movie already has stereo sound, auDADio copies it without changing it. Use `--normalize-stereo` if you also want to adjust its loudness.

Here are some settings you can try:

| Setting | What it does |
|---|---|
| `--center 0.9 --front 0.6 --surround 0.4` | Sets how much sound to use from each speaker group. |
| `--stereo-bitrate 192k` | Sets the amount of data used for stereo sound. |
| `--loudnorm "I=-16:TP=-1.5:LRA=11"` | Sets the loudness and sound level limits. |
| `--loudnorm off` | Turns off loudness adjustment. |

Try one movie first. Listen to it before using the same settings on a large group of movies.

### Video (picture)

auDADio usually copies the video without changing it. This saves time and keeps the picture quality.

A typical movie file may already use H.264 video at about 2 Mbps. Encoding it again could take an hour and lower the picture quality.

You can choose how auDADio handles video:

| Setting | What it does |
|---|---|
| `--video-policy auto` | The default. Encodes video again only if it is not H.264 or HEVC, or if its bitrate is above the set limit. |
| `--video-policy copy` | Never encodes the video again. |
| `--video-policy force` | Always encodes the video again. |
| `--video-threshold-mbps 6` | Sets the bitrate limit used by `auto` to 6 Mbps. |

Bitrate means how much data is used each second. Mbps means megabits per second.

#### HEVC video

HEVC is a type of video format. auDADio treats it as a format that can play directly. Many newer Roku players support it. Copying HEVC instead of encoding it again saves time and avoids losing picture quality.

When auDADio copies HEVC video, it marks it with the `hvc1` tag. This helps Plex play the file directly instead of rejecting it because of the `hev1` tag.

For an older player that does not support HEVC, use `--no-hevc` together with `--video-codec libx264` to make H.264 video instead.

#### Checking video size and quality

auDADio reads the bitrate from the file itself, also called the container. It does not trust old stream tags that may be wrong.

For example, an MKV file may have a `BPS` tag that says its video uses 40 Mbps, even though the whole file uses only 1.4 Mbps. That cannot be right, so auDADio ignores that tag.

When 10-bit video is encoded again as HEVC, it stays 10-bit. This helps keep its HDR picture quality instead of changing it to 8-bit.

### Metadata (file details)

Metadata is extra information stored in or with a movie file.

auDADio removes old tags such as `encoder`, extra `creation_time` tags, and leftover release group tags. It sets a clean `title`, keeps chapters, and uses `+faststart` to help playback start sooner.

Use `--keep-metadata` if you want to keep the old tags.

Files that Plex uses for movie details, such as `.nfo`, `-mediainfo.xml`, and artwork files, are copied without changes.

### Subtitles

auDADio fixes the names of separate subtitle files (also called sidecars) so Plex can find them.

Each subtitle file is renamed to match the movie: `<video stem>.<language>.srt`. The video stem is the movie file name without its file type at the end. This works for `.srt` and the other common subtitle types, such as `.ass` and `.vtt`.

For example, `Movie.mp4` can have a subtitle file named `Movie.en.srt`.

If a subtitle file name already has a language code, auDADio keeps it. If it has none, auDADio adds `.en`. Use `--sub-lang` to pick a different language. `.forced`, `.sdh`, and `.cc` labels are kept.

Subtitles stay in separate files instead of being added inside the MP4. This is because Roku does not handle MP4 `mov_text` subtitles well.

## Safety: how your files are protected

![Workflow diagram: your library's original files are never changed. auDADio scans the library, you queue a few movies, and it converts and checks each one into a separate Movies-clean folder with the same layout. Optionally, you later move the new files back and prune removes the checked originals.](assets/workflow.svg)

While a movie is being made, auDADio saves it as a temporary `.part.mp4` file.

Before saving the finished file, it checks that:

- The movie length is within two seconds of the original.
- All expected video and sound tracks are present.
- The stereo track really has two sound channels.

Only after these checks pass does the new file get moved into place. If the job fails or is stopped, no unfinished movie file is left behind.

Run auDADio on a desktop computer connected to your NAS over SMB. Do not run it on the NAS itself.

## Replacing your original movies

The clean folder is a holding area for your new files. Once you have watched and checked them, you can move or copy them into your main movie library. You can then remove extra clean copies to save space.

Your old movie might be an `.m4v` or `.mkv` file, but auDADio always makes an `.mp4` file. Since the file name changes, you might wonder if auDADio will try to fix that movie again.

It will not. Every new file has a special mark called `audadio/1` in its file comment. When you scan again, auDADio sees this mark and lists the movie as **done**. Older files made before this mark was added are matched using the saved output path in the work records (the ledger).

Here is an example of what you might see:

```
41 recognised as already converted (moved back over the original)
   — recorded as done, not queued again
```

You can follow these steps with small or large groups of movies:

```sh
audadio run                  # make new files for a few movies
# watch them, move them into your library, remove the clean copies
audadio scan                 # sees the new files and keeps them marked done
```

If you want to fix a finished movie again, use `audadio queue NAME --redo`.

### Removing old movie files

When you copy new files into your library, you may end up with two versions of a movie:

- `Movie (2018).m4v` — the old file.
- `Movie (2018).mp4` — the new file.

The `prune` command finds these pairs.

**`prune` only shows a report. `prune --delete` can permanently delete old files.**

Both commands run the same checks and show the same list. Without `--delete`, no files are changed or removed. You can safely run the report as often as you want.

```sh
audadio prune --library /Volumes/video/Movies
```

Here is a sample report:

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

In this example, auDADio found 92 old files. It found 88 that passed its safety checks. It kept four because it could not prove they were safe to remove.

Adding `--delete` shows the same report and then asks:

```
About to permanently delete 88 original movie file(s), freeing 230.9GB.
type 'delete' to proceed:
```

You must type the word `delete` to go ahead. If you type anything else, auDADio prints `nothing deleted` and stops without removing a file.

If you confirm, auDADio deletes the approved old files and keeps every `.mp4` file. It then reminds you to run `scan` again to update the movie list.

The `-y` option skips the question. This can be useful in a script, but it is better to check the report yourself when working in a terminal.

### How does auDADio know which files are safe to remove?

It never decides based on file dates. A new version of a movie can have an older file date. Deleting files based only on their dates could remove the wrong movie.

The MP4 file next to an old movie must pass ALL of these checks before the old file can be removed:

1. **It must be a file made by auDADio.** It must have the `audadio/1` mark, or, for an older conversion without the mark, its exact size in bytes must match the saved work record. A matching file name alone is not enough. A file from somewhere else with a different size will fail this check.
2. **Its first sound track must be stereo.**
3. **It must have both video and sound.**
4. **Its length must be within two seconds of the original movie.**

If any check fails, the old movie stays where it is. auDADio tells you why it was kept.

Take time to check these movies. A difference of `+4.9s`, for example, is more than a small rounding difference and could mean part of a movie is missing.

## Plan files (advanced use)

Most people can use the normal work list. But if you want more control, you can use `plan` and `apply`.

A plan is a JSON file that holds the exact FFmpeg command for each movie. You can open it in a text editor and change the commands before running them.

These tools do not use the shared work records.

```sh
uv run audadio plan --input SRC --output DST --plan plan.json -v
uv run audadio apply --plan plan.json
```

Replace `SRC` with your original movie folder and `DST` with the folder where you want the new files to go.

Use `inspect --input SRC` to see what is in a library without changing its saved work records.
