"""Decide what each movie needs, and turn that into a concrete ffmpeg invocation.

Defaults are deliberately conservative: video is copied unless a file is a clear
outlier, because a typical library encode is already ~2 Mbps H.264 and
re-encoding it costs an hour of CPU to make it look worse.
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .probe import MediaFile, Stream

# Codecs a Roku can be relied on to direct-play through Plex. HEVC is in the
# safe set by default: every Roku worth pointing this tool at direct-plays it,
# and re-encoding an already-small HEVC file only costs an hour to make it look
# worse. `--no-hevc` takes it back out for an older box.
SAFE_VIDEO_CODECS = {"h264"}
SAFE_AUDIO_CODECS = {"aac", "ac3", "eac3", "mp3"}

# Written into every output's container `comment`. It is how a later scan
# recognises a file this tool already produced — which matters once you start
# moving finished files back over the originals, where the extension changes
# from .mkv/.m4v to .mp4 and the path alone no longer identifies anything.
STAMP = "audadio/1"
# Stamps written before the tool was renamed to auDADio (it was movie-cleanup).
# Keep these: converted files on the NAS still carry the old stamp in their
# container comment, and dropping it would make every one of them look
# unconverted and get queued again. Re-stamping would mean rewriting each file.
LEGACY_STAMPS = ("movie-cleanup/1",)


def is_stamped(comment: str | None) -> bool:
    """True if a container comment carries any stamp this tool has ever written."""
    c = comment or ""
    return any(s in c for s in (STAMP, *LEGACY_STAMPS))


@dataclass
class Settings:
    # --- audio ---
    stereo_bitrate: str = "192k"
    # Center (dialogue) is boosted, surrounds pulled back, LFE dropped entirely.
    center: float = 0.9
    front: float = 0.6
    surround: float = 0.4
    loudnorm: str = "I=-16:TP=-1.5:LRA=11"
    keep_multichannel: bool = True
    normalize_stereo: bool = False  # re-encode already-stereo audio through loudnorm
    # --- video ---
    video_policy: str = "auto"  # copy | auto | force
    video_bitrate_threshold: int = 6_000_000  # above this, "auto" re-encodes
    video_codec: str = "libx265"
    video_crf: int = 22
    # 'medium' buys very little over 'fast' at these bitrates and costs hours.
    video_preset: str = "fast"
    hevc_ok: bool = True  # treat an HEVC source as direct-playable and copy it
    # --- misc ---
    strip_metadata: bool = True
    sub_lang: str = "en"


@dataclass
class Decision:
    source: str
    output: str
    title: str
    video: dict
    audio: dict
    metadata: dict
    sidecars: list[dict] = field(default_factory=list)
    ffmpeg_args: list[str] = field(default_factory=list)
    expected_duration: float = 0.0
    source_size: int = 0
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return asdict(self)


def title_from_path(path: Path) -> str:
    """'Some Movie (1990)/Some Movie (1990) 1080p AAC.mp4' -> 'Some Movie (1990)'."""
    for candidate in (path.parent.name, path.stem):
        m = re.match(r"^(.*\(\d{4}\))", candidate)
        if m:
            return m.group(1).strip()
    return path.stem


def _pick_audio(mf: MediaFile) -> Stream | None:
    """Prefer the first English track, else the most channels, else the first."""
    audio = mf.audio
    if not audio:
        return None
    eng = [s for s in audio if (s.language or "").lower() in ("eng", "en")]
    pool = eng or audio
    return max(pool, key=lambda s: (s.channels or 0, -s.index))


# Channels in ffmpeg's standard multichannel layouts (`ffmpeg -layouts`), for the
# ones a film soundtrack actually arrives in. Plain "5.1" uses the back pair and
# "7.1" carries both a side and a back pair.
LAYOUT_CHANNELS = {
    "5.1": "FL FR FC LFE BL BR",
    "5.1(side)": "FL FR FC LFE SL SR",
    "6.1": "FL FR FC LFE BC SL SR",
    "6.1(back)": "FL FR FC LFE BL BR BC",
    "7.1": "FL FR FC LFE BL BR SL SR",
    "7.1(wide)": "FL FR FC LFE BL BR FLC FRC",
    "7.1(wide-side)": "FL FR FC LFE FLC FRC SL SR",
}


def _side_terms(weight: float, chans: list[str]) -> list[str]:
    # Several channels feeding one side share its weight by power (w / sqrt(n)),
    # so a 7.1 mix carries as much surround as a 5.1 one rather than twice as much.
    k = weight / math.sqrt(len(chans))
    return [f"{k:.3g}*{c}" for c in chans]


def _downmix_filter(a: Stream, st: Settings) -> str:
    layout = (a.channel_layout or "").lower()
    known = LAYOUT_CHANNELS.get(layout)
    if known:
        have = set(known.split())
    else:
        # Unknown or missing layout: assume the 5.1 shape, side pair if named.
        have = {"FL", "FR", "FC", "SL", "SR"} if "side" in layout else {"FL", "FR", "FC", "BL", "BR"}

    def side(front: str, wide: str, pair: tuple[str, str]) -> str:
        terms = [f"{st.center}*FC"]
        terms += _side_terms(st.front, [c for c in (front, wide) if c in have])
        rears = [c for c in (*pair, "BC") if c in have]
        if rears:
            terms += _side_terms(st.surround, rears)
        return "+".join(terms)

    pan = (
        f"pan=stereo|"
        f"FL={side('FL', 'FLC', ('SL', 'BL'))}|"
        f"FR={side('FR', 'FRC', ('SR', 'BR'))}"
    )
    return f"{pan},loudnorm={st.loudnorm}"


def decide(mf: MediaFile, out_path: Path, st: Settings) -> Decision:
    title = title_from_path(mf.path)
    notes: list[str] = []

    # ---- video ----
    v = mf.video
    vbr = mf.video_bit_rate
    if st.video_policy == "force":
        v_action, v_reason = "encode", "forced by --video-policy force"
    elif st.video_policy == "copy" or v is None:
        v_action, v_reason = "copy", "video policy is copy"
    elif v.codec not in (SAFE_VIDEO_CODECS | ({"hevc"} if st.hevc_ok else set())):
        v_action, v_reason = "encode", f"codec {v.codec} may not direct-play on Roku"
    elif vbr and vbr > st.video_bitrate_threshold:
        v_action, v_reason = "encode", f"{vbr / 1e6:.1f} Mbps is above threshold"
    else:
        v_action = "copy"
        v_reason = f"already {v.codec} at {vbr / 1e6:.1f} Mbps" if vbr else f"already {v.codec}"

    if v_action == "encode" and st.video_codec == "libx265" and not st.hevc_ok:
        # Otherwise we spend an hour re-encoding away from HEVC... into HEVC.
        notes.append("output would be HEVC although --no-hevc says HEVC is unsupported; "
                     "pass --video-codec libx264")

    # ---- audio ----
    a = _pick_audio(mf)
    if a is None:
        audio = {"action": "none", "reason": "no audio stream"}
    elif (a.channels or 0) > 2:
        audio = {
            "action": "add_stereo",
            "reason": f"{a.channels}ch source downmixed with dialogue boost",
            "source_index": a.index,
            "source_channels": a.channels,
            "keep_multichannel": st.keep_multichannel,
        }
    elif st.normalize_stereo:
        audio = {"action": "normalize_stereo", "reason": "stereo source, loudness normalized",
                 "source_index": a.index, "source_channels": a.channels}
    else:
        audio = {
            "action": "copy",
            "reason": f"already {a.channels}ch {a.codec}",
            "source_index": a.index,
            "source_channels": a.channels,
        }
        if a.codec not in SAFE_AUDIO_CODECS:
            audio = {**audio, "action": "encode_stereo",
                     "reason": f"{a.codec} may not direct-play on Roku"}

    dec = Decision(
        source=str(mf.path),
        output=str(out_path),
        title=title,
        video={"action": v_action, "reason": v_reason,
               "codec": v.codec if v else None, "bit_rate": vbr,
               "resolution": f"{v.width}x{v.height}" if v else None},
        audio=audio,
        metadata={"strip": st.strip_metadata, "title": title},
        expected_duration=mf.duration,
        source_size=mf.size,
        notes=notes,
    )
    dec.ffmpeg_args = build_ffmpeg_args(mf, dec, st)
    return dec


def build_ffmpeg_args(mf: MediaFile, dec: Decision, st: Settings) -> list[str]:
    args = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(mf.path)]
    a = next((s for s in mf.audio if s.index == dec.audio.get("source_index")), None)
    action = dec.audio["action"]

    maps: list[str] = []
    codecs: list[str] = []

    if mf.video:
        maps += ["-map", f"0:{mf.video.index}"]
    if action == "add_stereo":
        args += ["-filter_complex", f"[0:{a.index}]{_downmix_filter(a, st)}[stereo]"]
        maps += ["-map", "[stereo]"]
        if st.keep_multichannel:
            maps += ["-map", f"0:{a.index}"]
        codecs += ["-c:a:0", "aac", "-b:a:0", st.stereo_bitrate, "-ac:a:0", "2"]
        if st.keep_multichannel:
            codecs += ["-c:a:1", "copy"]
    elif action in ("normalize_stereo", "encode_stereo"):
        filt = f"loudnorm={st.loudnorm}" if action == "normalize_stereo" else "anull"
        args += ["-filter_complex", f"[0:{a.index}]{filt}[stereo]"]
        maps += ["-map", "[stereo]"]
        codecs += ["-c:a:0", "aac", "-b:a:0", st.stereo_bitrate, "-ac:a:0", "2"]
    elif action == "copy":
        maps += ["-map", f"0:{a.index}", "-c:a", "copy"]

    if dec.video["action"] == "encode":
        codecs += ["-c:v", st.video_codec, "-crf", str(st.video_crf),
                   "-preset", st.video_preset]
        # Keep 10-bit when the encoder can: forcing yuv420p on a Main 10 source
        # throws away the HDR grade for nothing. h264 output stays 8-bit, where
        # 10-bit profiles are the thing Rokus actually choke on.
        src_pix = (mf.video.pix_fmt or "") if mf.video else ""
        if st.video_codec == "libx265" and "10" in src_pix:
            codecs += ["-pix_fmt", "yuv420p10le"]
        else:
            codecs += ["-pix_fmt", "yuv420p"]
        if st.video_codec == "libx265":
            codecs += ["-tag:v", "hvc1"]  # required for Apple/Plex compatibility
    else:
        codecs += ["-c:v", "copy"]
        if mf.video and mf.video.codec == "hevc":
            # A copied HEVC stream still needs the hvc1 tag in MP4, or Plex and
            # the Roku see 'hev1' and refuse to direct-play it.
            codecs += ["-tag:v", "hvc1"]

    args += maps + codecs

    # Track labels: the boosted stereo track is what Plex should pick by default.
    if action in ("add_stereo", "normalize_stereo", "encode_stereo"):
        label = "Stereo (dialogue boost)" if action == "add_stereo" else "Stereo (normalized)"
        args += ["-metadata:s:a:0", f"title={label}",
                 # Inherit the source's language: tagging a French track 'eng'
                 # makes Plex offer it as English.
                 "-metadata:s:a:0", f"language={(a.language if a else None) or 'eng'}",
                 "-disposition:a:0", "default"]
        if action == "add_stereo" and st.keep_multichannel:
            ch = dec.audio["source_channels"]
            args += ["-metadata:s:a:1", f"title={ch}ch original",
                     "-metadata:s:a:1", f"language={a.language or 'eng'}",
                     "-disposition:a:1", "0"]

    if st.strip_metadata:
        args += ["-map_metadata", "-1", "-map_chapters", "0"]
    args += ["-metadata", f"title={dec.title}",
             "-metadata", f"comment={STAMP}",
             "-movflags", "+faststart", str(dec.output)]
    return args
