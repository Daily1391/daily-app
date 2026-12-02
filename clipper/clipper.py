"""Clipper: turn a long video into vertical Shorts and (optionally) upload them.

Pipeline: fetch -> transcribe -> pick moments with Claude -> cut to 9:16 with
captions -> upload to YouTube as private for you to review.

Usage:
    python clipper.py path/to/video.mp4
    python clipper.py https://example.com/video --count 5 --upload
"""

from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
from pathlib import Path

import anthropic
from typing import Literal

from pydantic import BaseModel, Field

OUT_DIR = Path(__file__).parent / "output"
MIN_LEN, MAX_LEN = 15.0, 59.0  # Shorts must be under 60s to be safe everywhere
TARGET = "15 to 30"  # seconds; shorter clips get watched to the end more often
GAP = 0.35  # pauses longer than this get cut out
MODEL = "claude-opus-5-5"


# ─── 1. Fetch ────────────────────────────────────────────────────────────────
def fetch(source: str) -> Path:
    """Return a local video path. Downloads with yt-dlp if given a URL."""
    if not re.match(r"^https?://", source):
        path = Path(source).expanduser().resolve()
        if not path.exists():
            raise ClipperError(f"File not found: {path}")
        return path

    import fcntl

    import yt_dlp

    dl_dir = OUT_DIR / "source"
    dl_dir.mkdir(parents=True, exist_ok=True)
    opts = {
        "format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
        "merge_output_format": "mp4",
        "outtmpl": str(dl_dir / "%(id)s.%(ext)s"),
        "quiet": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(source, download=False)
            if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
                raise ClipperError("That stream is still live. Clip it after it ends and the replay is up.")
            final = dl_dir / f"{info['id']}.mp4"
            # One download per video at a time: a second click or a second tab waits for
            # the first download instead of racing it, then reuses the finished file.
            with open(dl_dir / f"{info['id']}.lock", "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if final.exists() and final.stat().st_size > 0:
                    return final  # already downloaded earlier
                ydl.process_ie_result(info, download=True)
            if final.exists():
                return final
            got = sorted(dl_dir.glob(f"{info['id']}.*"), key=lambda p: p.stat().st_size)
            got = [g for g in got if g.suffix in (".mp4", ".mkv", ".webm")]
            if got:
                return got[-1]
            raise ClipperError("The download finished but the video file is missing. Try again.")
    except yt_dlp.utils.DownloadError as e:
        msg = str(e)
        if "not a bot" in msg or "Sign in" in msg:
            hint = (" YouTube is blocking automated downloads right now. Download the video "
                    "another way and upload the file instead.")
        elif "Unable to rename" in msg:
            hint = " Two downloads of the same video collided. Click Make clips again once and let it run."
        elif any(k in msg for k in ("format is not available", "JavaScript", "JS runtime", "challenge")):
            hint = " Close Clipper, run 'brew install deno' in Terminal, and try again."
        else:
            hint = ""
        raise ClipperError(f"Couldn't download that video.{hint}\n\nDetails: {msg}") from e


# ─── 2. Transcribe ───────────────────────────────────────────────────────────
def transcribe(video: Path, model_size: str, progress=None) -> list[dict]:
    """Return a list of words: {"start", "end", "text"}. Cached next to output."""
    cache = OUT_DIR / f"{video.stem}.words.json"
    if cache.exists():
        return json.loads(cache.read_text())

    from faster_whisper import WhisperModel

    print(f"Transcribing with whisper '{model_size}' (first run downloads the model)...")
    model = WhisperModel(model_size, device="auto", compute_type="int8")
    segments, info = model.transcribe(str(video), word_timestamps=True, vad_filter=True)
    words, shown = [], -1
    for seg in segments:
        words += [{"start": round(w.start, 2), "end": round(w.end, 2), "text": w.word.strip()}
                  for w in (seg.words or [])]
        if progress and info.duration:
            pct = min(int(seg.end / info.duration * 100), 100)
            if pct >= shown + 2:  # every 2% so the page isn't redrawn constantly
                shown = pct
                progress(pct / 100)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(words))
    return words


def loudness(video: Path) -> list[float]:
    """Loudness (dB) of each second of audio. Shouting, laughing and screaming show up as
    spikes, which the transcript alone can't show Claude. Cached next to the transcript."""
    cache = OUT_DIR / f"{video.stem}.loud.json"
    if cache.exists():
        return json.loads(cache.read_text())
    ffmpeg, _ = find_ffmpeg()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostats", "-i", str(video), "-vn", "-af",
         "aresample=8000,asetnsamples=8000,astats=metadata=1:reset=1,"
         "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-", "-f", "null", "-"],
        capture_output=True, text=True)
    levels = []
    for line in proc.stdout.splitlines():
        if "RMS_level=" in line:
            v = line.split("=", 1)[1].strip()
            levels.append(float(v) if v not in ("-inf", "inf", "nan") else -90.0)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(levels))
    return levels


def sentences(words: list[dict], max_words: int = 30) -> list[tuple[int, int]]:
    """Split words into sentences as (first index, last index). A sentence ends at . ? or !,
    at a pause longer than 0.8s, or after max_words for run-on talking."""
    spans, start = [], 0
    for i, w in enumerate(words):
        last = i == len(words) - 1
        ends = w["text"].rstrip("\"')").endswith((".", "?", "!", "…"))
        pause = not last and words[i + 1]["start"] - w["end"] > 0.8
        if last or ends or pause or i - start + 1 >= max_words:
            spans.append((start, i))
            start = i + 1
    return spans


def transcript_lines(words: list[dict], chunk: int = 12, loud: list[float] | None = None) -> str:
    """One sentence per line, so every timestamp Claude can pick is a sentence boundary:
    [12.3-16.1] text   Lines where the audio spikes get a [LOUD] or [VERY LOUD] tag."""
    marks: dict[int, str] = {}
    if loud and len(loud) > 30:
        ordered = sorted(loud)
        median = ordered[len(ordered) // 2]
        # must be in the loudest slice of the video AND clearly louder than normal talking
        p85 = max(ordered[int(len(ordered) * 0.85)], median + 6)
        p95 = max(ordered[int(len(ordered) * 0.95)], median + 10)
        for sec, db in enumerate(loud):
            if db >= p95:
                marks[sec] = " [VERY LOUD]"
            elif db >= p85:
                marks.setdefault(sec, " [LOUD]")
    lines = []
    for a, b in sentences(words):
        part = words[a : b + 1]
        text = " ".join(w["text"] for w in part)
        secs = range(int(part[0]["start"]), int(part[-1]["end"]) + 1)
        tags = [marks[t] for t in secs if t in marks]
        tag = " [VERY LOUD]" if " [VERY LOUD]" in tags else (" [LOUD]" if tags else "")
        lines.append(f"[{part[0]['start']:.1f}-{part[-1]['end']:.1f}]{tag} {text}")
    return "\n".join(lines)


# ─── 3. Pick moments ─────────────────────────────────────────────────────────
class Clip(BaseModel):
    start: float = Field(description="Start time in seconds, at the start of a sentence")
    end: float = Field(description="End time in seconds, at the end of a sentence")
    title: str = Field(description="YouTube Shorts title, under 70 characters, no clickbait lies")
    hook: str = Field(description="The first line viewers hear, quoted from the transcript")
    reason: str = Field(description="One sentence on why this moment will hold attention")
    score: int = Field(description="Virality score from 1 to 10")
    overlay: str = Field(
        description="On-screen hook text shown for the whole clip, 3 to 8 words, no emojis",
    )
    kind: Literal["funny", "hype", "drama", "story", "insight"] = Field(
        description="What kind of moment this is",
    )
    mood: Literal["hype", "funny", "suspense", "emotional", "chill"] = Field(
        description="Mood of background music that fits this clip",
    )
    tease_start: float = Field(
        description="Start (seconds, transcript time) of the 1 to 3 second peak inside the clip "
                    "shown first as a teaser; 0 if there is no clear peak",
    )
    tease_end: float = Field(description="End of that teaser window; 0 if none")
    emphasis: list[str] = Field(
        description="5 to 12 single words spoken in the clip to highlight in colour in the captions",
    )


class ClipPlan(BaseModel):
    clips: list[Clip]


SYSTEM = """You are a short-form video editor who finds the moments in long videos \
that perform as YouTube Shorts.

Your only goal is retention: viewers who don't swipe away, watch to the end, and replay.

A good clip:
- Wins the first second. The very first words are the hook: a bold claim, a question, \
a surprise, conflict, or a strong emotion. Start in the middle of the action, not on \
the setup. Never open on filler like "so", "um", "anyway" or "okay so".
- Stands alone. A viewer with zero context understands it.
- Has a payoff: a punchline, a reveal, a useful insight, or a strong opinion.
- Ends the moment the payoff lands. No wind-down, no "anyway", no laughing it off. \
A hard stop on the best line makes people replay it.
- Is as short as it can be while still landing. Aim for 15 to 30 seconds.
- Starts and ends on sentence boundaries so it doesn't cut mid-word.
Score each clip on how likely a stranger is to watch it to the end, not on how \
interesting it is to a fan.

For each clip also write overlay: the fixed text shown on screen for the whole clip, \
the thing that stops a scroller. 3 to 8 words. Build curiosity without spoiling the \
payoff, for example "JYNXZI REACTS TO A CLIP OF HIMSELF..." or "HE DID NOT EXPECT THIS". \
Name the creator if the transcript makes clear who it is. It must be true to the clip. \
No emojis and no hashtags.

Also list emphasis: 5 to 12 single words, spoken inside the clip, that carry the meaning \
(names, numbers, surprising or emotional words). They light up in colour in the captions. \
Never pick filler like "the", "and" or "like".

Pick mood for the background music: hype for big reactions and wins, funny for jokes, \
suspense for build-ups and reveals, emotional for heartfelt moments, chill for calm talk.

Funny moments are the easiest to miss in a transcript, so hunt for them on purpose: \
absurd or unhinged lines, roasts and comebacks, someone getting caught out or \
embarrassed, awkward silences broken by a punchline, chat or a friend saying something \
wild, failing at something confidently, and anything followed by "bro", "nah", "what", \
"I'm crying", "stop" or laughter written out. Lines tagged [LOUD] or [VERY LOUD] are \
where the audio spikes: shouting, screaming, laughing, a big reaction. Check every one \
of those; many of the best funny and hype clips start a few seconds before the spike \
and end right after it. Label each clip's kind.

Also pick tease_start and tease_end: the 1 to 3 seconds inside the clip with the \
funniest line, the biggest reaction, or the shocking reveal. The clip opens on those \
seconds as a teaser, then plays from the start, so a scroller sees the payoff first \
and stays to find out how it happened. It must not be the first 2 seconds of the clip. \
Set both to 0 if there is no clear peak.

Use only timestamps that appear in the transcript. Clips must not overlap. \
Rank clips best first. Skip weak moments rather than padding the list."""


FOCUS = {
    "mix": "Give a mix of kinds. If the video has funny moments, at least a third of the "
           "clips should be funny.",
    "funny": "Mostly funny clips. Only include another kind if it is clearly stronger than "
             "every funny moment left.",
    "hype": "Mostly hype clips: big reactions, wins, shocking moments.",
}


def pick_clips(words: list[dict], count: int, loud: list[float] | None = None,
               focus: str = "mix", history: str = "", taste: str = "") -> list[Clip]:
    client = anthropic.Anthropic()
    prompt = (
        f"Find up to {count} clips, ideally {TARGET} seconds and never under {MIN_LEN:.0f} "
        f"or over {MAX_LEN:.0f} seconds. {FOCUS.get(focus, FOCUS['mix'])}\n\n"
        + (f"<channel_history>\nThis channel's past Shorts, best to worst by how much of each "
           f"video viewers watched on average:\n{history}\n</channel_history>\n"
           "Work out what the best ones have in common (kind of moment, length, how they open, "
           "the on-screen text) and favour moments like those; avoid what the worst share.\n\n"
           if history else "")
        + (f"<your_taste>\nThe person running this channel rated clips you picked before. "
           f"Their sense of what is funny and worth posting is the standard to meet:\n{taste}\n"
           "</your_taste>\nWork out what the liked clips share and what the disliked ones got "
           "wrong (their reasons matter most), then pick moments they would like.\n\n"
           if taste else "")
        + f"<transcript>\n{transcript_lines(words, loud=loud)}\n</transcript>"
    )
    print("Asking Claude for the best moments...")
    response = client.beta.messages.parse(
        model=MODEL,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",  # if a request is declined, retry on a fallback model
        output_config={"effort": "high"},
        system=SYSTEM,
        messages=[{"role": "user", "content": prompt}],
        output_format=ClipPlan,
    )
    if response.stop_reason == "refusal" or response.parsed_output is None:
        raise ClipperError(f"Claude did not return clips (stop_reason={response.stop_reason}).")

    clips, taken = [], []
    for c in sorted(response.parsed_output.clips, key=lambda c: -c.score):
        c = snap_clip(c, words)
        if c.end - c.start < MIN_LEN:
            continue
        if any(c.start < e and s < c.end for s, e in taken):
            continue
        taken.append((c.start, c.end))
        clips.append(c)
    return clips[:count]


# ─── 4. Render ───────────────────────────────────────────────────────────────
def ass_time(t: float) -> str:
    h, rem = divmod(max(t, 0), 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


STYLES = {"full": "Full screen with zooms", "stream": "Streamer: facecam top, gameplay bottom",
          "blur": "Blurred background"}
GLOW = ["&H0050FF39&", "&H00FFE500&"]  # green, cyan (ASS colours are BGR)


def norm(word: str) -> str:
    return re.sub(r"[^a-z0-9']", "", word.lower())


def esc(text: str) -> str:
    return text.replace("{", "").replace("}", "").replace("\\", "")


def write_captions(words: list[dict], clip: Clip, path: Path, per_line: int = 3,
                   style: str = "blur", watermark: str = "") -> None:
    """blur: 3-words-at-a-time captions under the video.
    full: one big glowing word at a time in the middle, key words in green or cyan."""
    header_tpl = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,Arial,84,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,6,2,2,20,20,560,1
Style: Hook,Arial,{hook_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,7,3,2,20,20,{hook_margin},1
Style: Word,Arial,128,&H00FFFFFF,&H00FFFFFF,&H00000000,&H90000000,-1,0,0,0,100,100,0,0,1,5,4,2,20,20,980,1
Style: Mark,Arial,36,&H60FFFFFF,&H60FFFFFF,&H00000000,&HFF000000,0,0,0,0,100,100,0,0,1,1,0,8,20,20,955,1

[Events]
Format: Layer, Start, End, Style, Text
"""
    inside = [w for w in words if w["start"] >= clip.start and w["end"] <= clip.end]
    events = []
    # The hook is drawn as a picture by hook_image() and laid over the video, because some
    # ffmpeg/libass builds silently skipped it. Nothing hook-related goes in this file.
    hook_lines, hook_size = [], 64
    if hook_lines:
        # first half of the lines white, the rest cyan, like the usual Shorts style
        parts = list(hook_lines)
        if len(parts) > 1:
            split = len(parts) // 2  # colour stays on for every line after this
            parts[split] = "{\\c&H00FFFF00&}" + parts[split]
        text = "\\N".join(parts)
        # Spell out position, size and look on the line itself so it doesn't depend on
        # how a given ffmpeg/libass reads the style. stream: on the line between halves.
        an, y = {"stream": (5, 960), "blur": (2, 620)}.get(style, (2, 500))
        look = f"\\an{an}\\pos(540,{y})\\fs{{size}}\\b1\\bord7\\shad3\\fscx100\\fscy100\\1a&H00&\\c&HFFFFFF&"
        text = "{" + look + "}" + text
        events.append(f"Dialogue: 5,{ass_time(0)},{ass_time(clip.end - clip.start)},Hook,{text}")
    hook_margin = "1300" if style == "blur" else "1420"  # full: near the top of the screen
    events = [e.replace("{size}", str(hook_size)) for e in events]

    if style in ("full", "stream"):
        keys = {norm(k) for phrase in clip.emphasis for k in phrase.split()} - {""}
        n_key = 0
        for i, w in enumerate(inside):
            start = w["start"] - clip.start
            end = (inside[i + 1]["start"] if i + 1 < len(inside) else w["end"]) - clip.start
            end = min(end, start + 1.2)  # don't leave a word up through a long pause
            word = esc(w["text"]).upper().strip()
            if not word:
                continue
            if norm(w["text"]) in keys:
                colour, n_key = GLOW[n_key % 2], n_key + 1
                fill, glow_alpha = colour, "&H40&"
            else:
                fill, colour, glow_alpha = "&H00FFFFFF&", "&H00FFFFFF&", "&HB0&"
            pop = "\\fscx80\\fscy80\\t(0,90,\\fscx100\\fscy100)"
            if style == "stream":  # in the gameplay half, below the hook
                pop = "\\an2\\pos(540,1430)" + pop
            t0, t1 = ass_time(start), ass_time(end)
            # layer 2: soft coloured glow behind; layer 3: crisp word on top
            events.append(f"Dialogue: 2,{t0},{t1},Word,{{{pop}\\1a&HFF&\\3c{colour}\\3a{glow_alpha}\\bord16\\blur14}}{word}")
            events.append(f"Dialogue: 3,{t0},{t1},Word,{{{pop}\\c{fill}}}{word}")
        mark_pos = "{\\an8\\pos(540,1445)}" if style == "stream" else ""
        if watermark.strip():
            events.append(f"Dialogue: 1,{ass_time(0)},{ass_time(clip.end - clip.start)},Mark,{mark_pos}{esc(watermark).upper()}")
        header = header_tpl.replace("{hook_size}", str(hook_size)).replace("{hook_margin}", hook_margin)
        path.write_text(header + "\n".join(events) + "\n")
        return

    for i in range(0, len(inside), per_line):
        group = inside[i : i + per_line]
        start = group[0]["start"] - clip.start
        end = (inside[i + per_line]["start"] if i + per_line < len(inside) else group[-1]["end"]) - clip.start
        text = " ".join(w["text"] for w in group).upper().replace("{", "").replace("}", "")
        events.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Cap,{text}")
    # sits in the blurred band above a 16:9 video (video top is about y=656)
    header = header_tpl.replace("{hook_size}", str(hook_size)).replace("{hook_margin}", hook_margin)
    path.write_text(header + "\n".join(events) + "\n")


FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Black.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/crosextra/Carlito-Bold.ttf",
]


def hook_layout(text: str) -> tuple[list[str], int]:
    lines = wrap_overlay(text)
    size = {1: 96, 2: 92, 3: 80}.get(len(lines), 0)
    if not size:  # long text: smaller font, wider lines, never cut words off
        lines, size = wrap_overlay(text, width=24), 64
    return lines, size


def hook_image(text: str, out: Path) -> tuple[Path, int] | None:
    """Draw the hook as a transparent 1080-wide PNG: white first half, cyan second half,
    thick black outline and a soft shadow. Returns the file and its height."""
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    lines, size = hook_layout(text)
    if not lines:
        return None
    font_path = next((f for f in FONT_CANDIDATES if Path(f).exists()), None)
    def load(sz):
        return ImageFont.truetype(font_path, sz) if font_path else ImageFont.load_default(sz)

    font = load(size)
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    while size > 40 and max(probe.textlength(l, font=font) for l in lines) + 2 * max(size // 12, 4) > 990:
        size -= 4  # shrink until the widest line fits with a margin
        font = load(size)
    stroke, gap = max(size // 12, 4), int(size * 0.18)
    line_h = size + gap
    height = line_h * len(lines) + stroke * 2 + 20
    split = len(lines) // 2 if len(lines) > 1 else len(lines)
    text_layer = Image.new("RGBA", (1080, height), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (1080, height), (0, 0, 0, 0))
    draw, sdraw = ImageDraw.Draw(text_layer), ImageDraw.Draw(shadow)
    for n, line in enumerate(lines):
        width = draw.textlength(line, font=font)
        x, y = (1080 - width) / 2, stroke + 10 + n * line_h
        colour = (255, 255, 255, 255) if n < split else (0, 255, 255, 255)
        sdraw.text((x + 5, y + 7), line, font=font, fill=(0, 0, 0, 170),
                   stroke_width=stroke, stroke_fill=(0, 0, 0, 170))
        draw.text((x, y), line, font=font, fill=colour, stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
    shadow = shadow.filter(ImageFilter.GaussianBlur(6))
    Image.alpha_composite(shadow, text_layer).save(out)
    return out, height


EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")


def wrap_overlay(text: str, width: int = 17) -> list[str]:
    """Upper-case, strip emojis and caption-breaking characters, wrap into short lines."""
    text = EMOJI.sub("", text or "").upper().replace("{", "").replace("}", "").replace("\\", "")
    lines: list[str] = []
    for word in text.split():
        if lines and len(lines[-1]) + 1 + len(word) <= width:
            lines[-1] += " " + word
        else:
            lines.append(word)
    return lines


_FFMPEG: tuple[str, bool] | None = None


def find_ffmpeg() -> tuple[str, bool]:
    """Pick an ffmpeg that can burn captions. Homebrew's plain 'ffmpeg' can't
    (no libass); 'ffmpeg-full' can. Falls back to no captions with a warning."""
    global _FFMPEG
    if _FFMPEG:
        return _FFMPEG
    candidates = [
        "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
        "/usr/local/opt/ffmpeg-full/bin/ffmpeg",
        "ffmpeg",
    ]
    for exe in candidates:
        try:
            filters = subprocess.run(
                [exe, "-hide_banner", "-filters"], capture_output=True, text=True
            ).stdout
        except FileNotFoundError:
            continue
        if re.search(r"\ssubtitles\s", filters):
            _FFMPEG = (exe, True)
            return _FFMPEG
    print("Warning: your ffmpeg can't add captions. Clips will have none.\n"
          "  Fix: brew install ffmpeg-full")
    _FFMPEG = ("ffmpeg", False)
    return _FFMPEG


def key_times(words: list[dict], clip: Clip) -> list[float]:
    """When each highlighted word is spoken, in clip time."""
    keys = {norm(k) for phrase in clip.emphasis for k in phrase.split()} - {""}
    return [w["start"] - clip.start for w in words
            if clip.start <= w["start"] <= clip.end and norm(w["text"]) in keys]


# ─── Sound: music and effects ────────────────────────────────────────────────
HERE = Path(__file__).parent
MUSIC_DIR = HERE / "music"
SFX_DIR = HERE / "sfx"
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
MOODS = ["hype", "funny", "suspense", "emotional", "chill"]

# Built-in effects, synthesised by ffmpeg so there's nothing to license.
SYNTH_SFX = {
    "boom": "aevalsrc='0.9*sin(2*PI*(45+140*exp(-9*t))*t)*exp(-3.5*t)':d=0.9:s=44100",
    "whoosh": "anoisesrc=d=0.45:c=pink:a=0.5:r=44100,highpass=f=700,lowpass=f=5000,"
              "afade=t=in:d=0.3:curve=exp,afade=t=out:st=0.3:d=0.15",
}


def music_tracks(mood: str = "") -> list[Path]:
    """Tracks in music/<mood>/, falling back to every track in music/."""
    def scan(d: Path) -> list[Path]:
        return sorted(p for p in d.rglob("*") if p.suffix.lower() in AUDIO_EXT) if d.exists() else []
    return scan(MUSIC_DIR / mood) if mood and scan(MUSIC_DIR / mood) else scan(MUSIC_DIR)


def sfx_file(name: str) -> Path:
    """Your own sfx/<name>.* if you added one, otherwise a built-in synthesised one."""
    if SFX_DIR.exists():
        for p in sorted(SFX_DIR.glob(f"{name}.*")):
            if p.suffix.lower() in AUDIO_EXT:
                return p
    cache = OUT_DIR / "sfx" / f"{name}.wav"
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        ffmpeg, _ = find_ffmpeg()
        subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i", SYNTH_SFX[name],
                        "-ac", "2", str(cache)], check=True)
    return cache


def channels(video: Path) -> int:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                          "stream=channels", "-of", "csv=p=0", str(video)],
                         capture_output=True, text=True).stdout.strip()
    return int(out) if out.isdigit() else 2


def sfx_times(words: list[dict], clip: Clip, min_gap: float = 2.0, limit: int = 6) -> list[float]:
    """Whooshes on key words, spaced out so they don't get annoying."""
    picked: list[float] = []
    for t in key_times(words, clip):
        if t > 0.8 and (not picked or t - picked[-1] >= min_gap):
            picked.append(t)
    return picked[:limit]


def zoom_expr(words: list[dict], clip: Clip) -> str:
    """Slow push in and out all the time, plus a quick punch-in on each key word."""
    z = "1.06+0.05*sin(2*PI*t/7)"
    for a in key_times(words, clip)[:20]:
        z += f"+0.10*between(t,{a:.2f},{a + 0.45:.2f})"
    return z


def speech_segments(words: list[dict], clip: Clip, gap: float = GAP, pad: float = 0.08):
    """Stretches of talking inside the clip, in clip time, with pauses removed."""
    inside = [w for w in words if w["start"] >= clip.start and w["end"] <= clip.end]
    segs: list[list[float]] = []
    for w in inside:
        a = max(w["start"] - clip.start - pad, 0)
        b = min(w["end"] - clip.start + pad, clip.end - clip.start)
        if segs and a - segs[-1][1] <= gap:
            segs[-1][1] = max(segs[-1][1], b)
        else:
            segs.append([a, b])
    return segs


TAIL = 0.35  # a beat after the last word so it isn't clipped


def snap_clip(clip: Clip, words: list[dict]) -> Clip:
    """Move the start back to the start of its sentence and the end forward to the end of the
    sentence the payoff is in, so a clip never starts or stops mid-sentence. Snaps the teaser
    to one whole sentence too. Safe to run more than once."""
    spans = sentences(words)
    if not spans:
        return clip

    def span_at(t: float):
        for a, b in spans:  # the sentence being spoken at time t, or the next one to start
            if words[b]["end"] >= t:
                return a, b
        return spans[-1]

    a, _ = span_at(clip.start + 0.05)
    start = max(words[a]["start"] - 0.1, 0.0)
    # the sentence the chosen end falls in; if the end lands in a gap, the one just before it
    _, b = span_at(clip.end - 0.3)
    if words[b]["start"] > clip.end + 0.3:
        earlier = [sp for sp in spans if words[sp[1]]["end"] <= clip.end + 0.3]
        b = earlier[-1][1] if earlier else b
    # too long? end on the last whole sentence that fits
    if words[b]["end"] + TAIL - start > MAX_LEN:
        fits = [sp for sp in spans if words[sp[0]]["start"] >= start - 0.2
                and words[sp[1]]["end"] + TAIL - start <= MAX_LEN]
        if fits:
            b = fits[-1][1]
    end = max(words[b]["end"] + TAIL, start + 1.0)
    update = {"start": round(start, 2), "end": round(end, 2)}

    if clip.tease_end > clip.tease_start > 0:
        ta, tb = span_at(clip.tease_start + 0.05)
        t0, t1 = max(words[ta]["start"] - 0.05, start), words[tb]["end"] + 0.15
        ok = 0.8 <= t1 - t0 <= 4.0 and t0 - start >= 2.0 and t1 <= end
        update.update(tease_start=round(t0, 2) if ok else 0.0, tease_end=round(t1, 2) if ok else 0.0)
    return clip.model_copy(update=update)


def teaser_window(clip: Clip) -> list[float] | None:
    """The teaser as [a, b] in clip time, or None if Claude gave no usable one."""
    a, b = clip.tease_start - clip.start, clip.tease_end - clip.start
    dur = clip.end - clip.start
    a, b = max(a, 0.0), min(b, dur)
    if a < 2.0 or not 0.8 <= b - a <= 4.0:  # skip if missing, too short/long, or at the very start
        return None
    return [a, b]


def build_timeline(words: list[dict], clip: Clip, cut_pauses: bool = True, tease: bool = False):
    """Decide which pieces of the clip play, in order: optional teaser first, then the clip
    (with pauses cut if asked). Returns (pieces, words, clip, teaser_length) with words and
    clip re-timed so captions, zooms and effects line up. pieces is None for a plain cut."""
    dur = clip.end - clip.start
    main = [[0.0, dur]]
    if cut_pauses:
        segs = speech_segments(words, clip)
        if segs and dur - sum(b - a for a, b in segs) >= 0.5:  # skip if there's barely any dead air
            segs[-1][1] = dur  # keep the beat after the last word
            main = segs
    tw = teaser_window(clip) if tease else None
    pieces = ([tw] if tw else []) + main
    if pieces == [[0.0, dur]]:
        return None, words, clip, 0.0

    inside = [w for w in words if w["start"] >= clip.start and w["end"] <= clip.end]
    new_words, offset = [], 0.0
    for a, b in pieces:
        for w in inside:
            s, e = w["start"] - clip.start, w["end"] - clip.start
            if a <= s < b:
                new_words.append({**w, "start": offset + s - a, "end": offset + min(e, b) - a})
        offset += b - a
    tease_len = (tw[1] - tw[0]) if tw else 0.0
    return pieces, new_words, clip.model_copy(update={"start": 0.0, "end": offset}), tease_len


def tighten(words: list[dict], clip: Clip):
    """Cut the pauses only (kept for older callers)."""
    pieces, new_words, new_clip, _ = build_timeline(words, clip, cut_pauses=True)
    return pieces, new_words, new_clip


# ─── Facecam ─────────────────────────────────────────────────────────────────
def video_size(video: Path) -> tuple[int, int]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height", "-of", "csv=p=0", str(video)],
                         capture_output=True, text=True).stdout.strip().split(",")
    return int(out[0]), int(out[1])


def grab_frame(video: Path, t: float, out: Path, width: int = 960) -> Path:
    ffmpeg, _ = find_ffmpeg()
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(video),
                    "-frames:v", "1", "-vf", f"scale={width}:-2", str(out)], check=True)
    return out


def find_facecam(video: Path, samples: int = 14) -> list[float] | None:
    """Look for the streamer's face in frames spread through the video and return the
    facecam box as [x, y, w, h] fractions of the frame. None if no steady face is found."""
    cache = OUT_DIR / f"{video.stem}.cam.json"
    if cache.exists():
        return json.loads(cache.read_text())["cam"]
    import cv2

    cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "csv=p=0", str(video)], capture_output=True, text=True).stdout or 0)
    tmp = OUT_DIR / "frames"
    tmp.mkdir(parents=True, exist_ok=True)
    faces = []  # (cx, cy, size) as fractions
    for k in range(samples):
        t = dur * (k + 0.5) / samples
        img = cv2.imread(str(grab_frame(video, t, tmp / f"f{k}.png")))
        if img is None:
            continue
        h, w = img.shape[:2]
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        found = cascade.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=6, minSize=(int(h * 0.06),) * 2)
        for fx, fy, fw, fh in found:
            faces.append(((fx + fw / 2) / w, (fy + fh / 2) / h, fw / w, h))
    if not faces:
        result = None
    else:
        # the facecam is the face that shows up in the same spot most often
        def near(a, b):
            return abs(a[0] - b[0]) < 0.06 and abs(a[1] - b[1]) < 0.06
        best = max(faces, key=lambda f: sum(near(f, g) for g in faces))
        group = [g for g in faces if near(best, g)]
        if len(group) < max(2, samples // 4):
            result = None
        else:
            cx = sorted(g[0] for g in group)[len(group) // 2]
            cy = sorted(g[1] for g in group)[len(group) // 2]
            size = sorted(g[2] for g in group)[len(group) // 2]
            frame_w, frame_h = video_size(video)
            # a 9:8 box about 3.4 face-widths wide, face a little above centre
            bw = min(size * 3.4, 1.0)
            bh = min(bw * frame_w / frame_h * 8 / 9, 1.0)
            bx = min(max(cx - bw / 2, 0), 1 - bw)
            by = min(max(cy - bh * 0.45, 0), 1 - bh)
            result = [round(float(v), 4) for v in (bx, by, bw, bh)]
    cache.write_text(json.dumps({"cam": result}))
    return result


def cam_preview(video: Path, cam: list[float], out: Path) -> Path:
    """A frame from the video with the facecam box drawn on it."""
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                "csv=p=0", str(video)], capture_output=True, text=True).stdout or 60)
    grab_frame(video, min(30.0, dur / 2), out, width=640)
    x, y, w, h = cam
    ffmpeg, _ = find_ffmpeg()
    tmp = out.with_name(out.stem + "-box.png")
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(out), "-vf",
                    f"drawbox=x=iw*{x}:y=ih*{y}:w=iw*{w}:h=ih*{h}:color=lime:t=4", str(tmp)], check=True)
    return tmp


def render(video: Path, words: list[dict], clip: Clip, index: int, prefix: str = "",
           out: Path | None = None, style: str = "blur", watermark: str = "",
           cut_pauses: bool = True, music: bool = True, music_volume: float = 0.22,
           sfx: bool = True, cam: list[float] | None = None, tease: bool = False) -> Path:
    """Cut the clip to 1080x1920. blur: sharp video over a blurred fill.
    full: fill the screen, zoom, punchier colour.
    stream: facecam box (cam) on top, gameplay below."""
    if style == "stream" and not cam:
        style = "full"  # no facecam to put on top
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", clip.title.lower()).strip("-")[:40] or "clip"
    tag = f"{prefix}-" if prefix else ""
    out = out or OUT_DIR / f"{tag}{index:02d}-{slug}.mp4"
    subs = out.with_suffix(".ass")
    clip = snap_clip(clip, words)  # whole sentences, also for clips made before this existed
    source_clip = clip
    # captions, zooms and effects all follow the new timing
    segs, words, clip, tease_len = build_timeline(words, clip, cut_pauses=cut_pauses, tease=tease)
    write_captions(words, clip, subs, style=style, watermark=watermark)

    if segs:
        parts = "".join(
            f"[0:v]trim={a:.3f}:{b:.3f},setpts=PTS-STARTPTS[v{i}];"
            f"[0:a]atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS[a{i}];"
            for i, (a, b) in enumerate(segs)
        )
        joined = "".join(f"[v{i}][a{i}]" for i in range(len(segs)))
        pre = f"{parts}{joined}concat=n={len(segs)}:v=1:a=1[cv][ca];"
        vin, audio = "[cv]", "[ca]"
    else:
        pre, vin, audio = "", "[0:v]", "[0:a]"

    # Sound: speech on top, music ducked under it, effects on the hook and key words
    duration = clip.end - clip.start
    inputs: list[str] = []
    track = None
    if music:
        tracks = music_tracks(clip.mood)
        if tracks:
            track = random.choice(tracks)
            inputs += ["-stream_loop", "-1", "-ss", f"{random.uniform(0, 25):.1f}", "-i", str(track)]
    hits = ([("boom", 0.0)] + [("whoosh", max(t - 0.25, 0)) for t in sfx_times(words, clip)]) if sfx else []
    if sfx and tease_len:  # whoosh as the teaser cuts back to the start of the story
        hits = [h for h in hits if abs(h[1] - tease_len) > 1.0] + [("whoosh", max(tease_len - 0.3, 0))]
    af, mix = "", [audio]
    if track or hits:
        # mono sources: copy to both channels so speech keeps its full loudness in the mix
        up = "pan=stereo|c0=c0|c1=c0," if channels(video) == 1 else "aformat=channel_layouts=stereo,"
        af += f"{audio}{up}asplit=2[sp][key];"
        mix = ["[sp]"]
        if track:
            fade = max(duration - 0.8, 0)
            af += (f"[1:a]aformat=channel_layouts=stereo,atrim=0:{duration:.3f},asetpts=PTS-STARTPTS,"
                   f"volume={music_volume},afade=t=in:d=0.4,afade=t=out:st={fade:.3f}:d=0.8[mu];"
                   "[mu][key]sidechaincompress=threshold=0.03:ratio=8:attack=15:release=400[duck];")
            mix.append("[duck]")
        else:
            af += "[key]anullsink;"
        first_sfx = 2 if track else 1
        for n, (name, t) in enumerate(hits):
            inputs += ["-i", str(sfx_file(name))]
            vol = 0.7 if name == "boom" else 0.35
            af += (f"[{first_sfx + n}:a]aformat=channel_layouts=stereo,volume={vol},"
                   f"adelay={int(t * 1000)}:all=1[fx{n}];")
            mix.append(f"[fx{n}]")
        af += (f"{''.join(mix)}amix=inputs={len(mix)}:duration=first:normalize=0,"
               "alimiter=limit=0.95:level=0[aout];")
        audio = "[aout]"

    ffmpeg, has_subs = find_ffmpeg()
    captions = f",subtitles='{subs.as_posix()}'" if has_subs else ""
    hook = hook_image(clip.overlay, out.with_suffix(".hook.png"))
    if hook:
        img, h = hook
        idx = 1 + inputs.count("-i")  # inputs so far: music and sound effects
        inputs += ["-i", str(img)]
        y = {"stream": 960 - h // 2, "blur": 620 - h}.get(style, 500 - h)
        captions += f"[base];[base][{idx}:v]overlay=0:{max(y, 0)}:format=auto"
    if style == "full":
        z = zoom_expr(words, clip)
        vf = (
            f"{pre}{vin}scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
            f"scale=w='trunc(1080*({z})/2)*2':h='trunc(1920*({z})/2)*2':eval=frame,"
            "crop=1080:1920,setsar=1,"
            "eq=contrast=1.08:saturation=1.18,unsharp=5:5:0.6"
            f"{captions}[v]"
        )
        vf = af + vf
    elif style == "stream":
        z = zoom_expr(words, clip)
        fw, fh = video_size(video)
        x, y, w, h = cam
        cx, cy = int(fw * x) // 2 * 2, int(fh * y) // 2 * 2
        cw, ch = max(int(fw * w) // 2 * 2, 16), max(int(fh * h) // 2 * 2, 16)
        vf = (
            f"{pre}{vin}split[cam][game];"
            f"[cam]crop={cw}:{ch}:{cx}:{cy},scale=1080:960:force_original_aspect_ratio=increase,"
            f"crop=1080:960,scale=w='trunc(1080*({z})/2)*2':h='trunc(960*({z})/2)*2':eval=frame,"
            "crop=1080:960[top];"
            "[game]scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960[bottom];"
            "[top][bottom]vstack,setsar=1,eq=contrast=1.06:saturation=1.15,unsharp=5:5:0.5"
            f"{captions}[v]"
        )
        vf = af + vf
    else:
        vf = (
            f"{pre}{vin}split[a][b];"
            "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20:2[bg];"
            "[b]scale=1080:-2[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2{captions}[v]"
        )
        vf = af + vf
    if audio == "[0:a]":
        audio = "0:a?"  # plain copy of the original sound, no filter needed
    cmd = [
        ffmpeg, "-y", "-loglevel", "error",
        "-ss", f"{source_clip.start:.2f}", "-to", f"{source_clip.end:.2f}", "-i", str(video),
        *inputs,
        "-filter_complex", vf, "-map", "[v]", "-map", audio,
        "-c:v", "libx264", "-preset", "medium", "-crf", "20",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
        str(out),
    ]
    subprocess.run(cmd, check=True)
    return out


# ─── 5. Upload ───────────────────────────────────────────────────────────────
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/yt-analytics.readonly"]


def google_creds():
    """Your saved YouTube login, refreshed. Opens a browser to log in when there is none,
    it expired, or it is missing a permission the bot now needs (like reading stats)."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    here = Path(__file__).parent
    token, secret = here / "token.json", here / "client_secret.json"
    creds = Credentials.from_authorized_user_file(token) if token.exists() else None
    if creds and not set(SCOPES) <= set(creds.scopes or []):
        creds = None  # older login without the stats permission: log in again once
    if creds and not creds.valid and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError:
            creds = None  # logins for apps in Google's "Testing" mode expire after about a week
    if not creds or not creds.valid:
        if not secret.exists():
            raise ClipperError("Missing client_secret.json. See README, step 'YouTube setup'.")
        creds = InstalledAppFlow.from_client_secrets_file(secret, SCOPES).run_local_server(port=0)
    token.write_text(creds.to_json())
    return creds


def youtube_client():
    from googleapiclient.discovery import build

    # 5-minute network timeout instead of the library's 60 seconds, for slow upload speeds
    return build("youtube", "v3", http=authorized_http(google_creds()))


# ─── 6. Learn from your channel ──────────────────────────────────────────────
def video_id(url: str) -> str:
    return url.rstrip("/").split("/")[-1].split("?")[0]


def fetch_stats(analytics=None) -> int:
    """Pull views and average % watched for every Short the bot posted, and save them on
    each clip. Returns how many clips got numbers. YouTube's numbers lag a day or two."""
    from datetime import date

    from googleapiclient.discovery import build

    manifests = sorted(OUT_DIR.glob("*.clips.json"))
    posted = {}
    for m in manifests:
        for e in json.loads(m.read_text()):
            if e.get("url"):
                posted[video_id(e["url"])] = m
    if not posted:
        return 0
    if analytics is None:
        analytics = build("youtubeAnalytics", "v2", http=authorized_http(google_creds()))
    rows = {}
    ids = list(posted)
    for i in range(0, len(ids), 200):
        resp = analytics.reports().query(
            ids="channel==MINE", startDate="2020-01-01", endDate=date.today().isoformat(),
            metrics="views,averageViewPercentage,averageViewDuration,likes,subscribersGained",
            dimensions="video", filters="video==" + ",".join(ids[i:i + 200]), maxResults=200,
        ).execute()
        names = [h["name"] for h in resp.get("columnHeaders", [])]
        for r in resp.get("rows", []) or []:
            row = dict(zip(names, r))
            rows[row["video"]] = row
    today = date.today().isoformat()
    for m in set(posted.values()):
        entries = json.loads(m.read_text())
        for e in entries:
            row = rows.get(video_id(e.get("url", "")))
            if row:
                e["stats"] = {"views": int(row["views"]),
                              "watched": round(float(row["averageViewPercentage"]), 1),
                              "likes": int(row["likes"]), "subs": int(row["subscribersGained"]),
                              "updated": today}
        m.write_text(json.dumps(entries, indent=2))
    return len(rows)


def clip_words(entry: dict, limit: int = 400) -> str:
    """What was actually said in a clip, from the saved transcript of its source video."""
    src = entry.get("source")
    if not src:
        return ""
    cache = OUT_DIR / f"{Path(src).stem}.words.json"
    if not cache.exists():
        return ""
    words = json.loads(cache.read_text())
    text = " ".join(w["text"] for w in words if entry["start"] <= w["start"] <= entry["end"])
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "..."


def taste_notes(each: int = 8) -> str:
    """Clips you rated, newest first, with what was said and your reason, written for Claude."""
    rated = []
    for m in sorted(OUT_DIR.glob("*.clips.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        rated += [e for e in json.loads(m.read_text()) if e.get("rating") in (1, -1)]
    liked = [e for e in rated if e["rating"] == 1][:each]
    disliked = [e for e in rated if e["rating"] == -1][:each]
    if not liked and not disliked:
        return ""

    def block(e):
        note = f"\n  Their reason: {e['rating_note']}" if e.get("rating_note") else ""
        said = clip_words(e)
        return (f"- {e.get('kind', '?')}, {e['end'] - e['start']:.0f}s, on-screen \"{e.get('overlay', '')}\""
                + (f"\n  What was said: \"{said}\"" if said else "") + note)
    parts = []
    if liked:
        parts.append("LIKED:\n" + "\n".join(block(e) for e in liked))
    if disliked:
        parts.append("DISLIKED:\n" + "\n".join(block(e) for e in disliked))
    return "\n\n".join(parts)


def performance_notes(min_views: int = 50, each: int = 6) -> str:
    """Your best and worst Shorts by how much viewers watched, written for Claude."""
    done = []
    for m in OUT_DIR.glob("*.clips.json"):
        for e in json.loads(m.read_text()):
            st = e.get("stats") or {}
            if st.get("views", 0) >= min_views:
                done.append(e)
    if len(done) < 4:  # too little data to learn from yet
        return ""
    done.sort(key=lambda e: e["stats"]["watched"], reverse=True)
    picks = done if len(done) <= each * 2 else done[:each] + done[-each:]

    def line(e):
        st = e["stats"]
        return (f"- {st['watched']:.0f}% watched, {st['views']} views | {e.get('kind', '?')} | "
                f"{e['end'] - e['start']:.0f}s | on-screen: \"{e.get('overlay', '')}\" | "
                f"opens with: \"{e.get('hook', '')}\"")
    return "\n".join(line(e) for e in picks)


def authorized_http(creds):
    """Google's own connection setup (it stops YouTube's "send the next piece" reply, code
    308, being treated as a redirect), with a 5-minute timeout instead of 60 seconds."""
    import google_auth_httplib2
    from googleapiclient.http import build_http

    base = build_http()
    base.timeout = 300
    return google_auth_httplib2.AuthorizedHttp(creds, http=base)


UPLOAD_CHUNK = 4 * 1024 * 1024  # small pieces, so no single request takes long on slow Wi-Fi


def upload(yt, path: Path, clip: Clip, privacy: str, credit: str, progress=None) -> str:
    from googleapiclient.http import MediaFileUpload

    description = f"{clip.hook}\n\n{credit}\n\n#Shorts".strip()
    body = {
        "snippet": {"title": clip.title[:100], "description": description, "categoryId": "22"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    request = yt.videos().insert(
        part="snippet,status", body=body,
        media_body=MediaFileUpload(str(path), chunksize=UPLOAD_CHUNK, resumable=True),
    )
    response = None
    while response is None:
        status, response = request.next_chunk(num_retries=5)  # retries dropped pieces
        if status and progress:
            progress(status.progress())
    return f"https://youtube.com/shorts/{response['id']}"


class ClipperError(Exception):
    pass


def clip_from_entry(entry: dict) -> Clip:
    data = {k: entry[k] for k in Clip.model_fields if k in entry}
    data.setdefault("overlay", "")  # clips made before on-screen text existed
    data.setdefault("emphasis", [])
    data.setdefault("mood", "hype")
    data.setdefault("kind", "story")
    data.setdefault("tease_start", 0.0)
    data.setdefault("tease_end", 0.0)
    return Clip(**data)


def make_clips(source: str, count: int, whisper: str, log=print,
               style: str = "full", watermark: str = "", cut_pauses: bool = True,
               music: bool = True, music_volume: float = 0.22, sfx: bool = True,
               focus: str = "mix", progress=None, tease: bool = True) -> Path:
    """Fetch, transcribe, pick and render. Returns the path of the clips list."""
    cam = None
    log("Getting the video...")
    video = fetch(source)
    log("Transcribing (the slow part)...")
    words = transcribe(video, whisper, progress=progress)
    if not words:
        raise ClipperError("No speech found. This bot picks clips from what people say.")
    log("Listening for laughs, yelling and big reactions...")
    loud = loudness(video)
    log("Asking Claude for the best moments...")
    history = performance_notes()
    if history:
        log("Using what worked on your channel so far...")
    taste = taste_notes()
    if taste:
        log("Using your 👍 and 👎 ratings...")
    clips = pick_clips(words, count, loud=loud, focus=focus, history=history, taste=taste)
    if not clips:
        raise ClipperError("Claude found no clips worth posting in this video.")

    if style == "stream":
        log("Finding the facecam...")
        cam = find_facecam(video)
        if not cam:
            log("No facecam found, so these clips use the full screen look. "
                "You can set the facecam box by hand in My clips.")

    stem = re.sub(r"[^A-Za-z0-9]+", "-", video.stem).strip("-")[:40] or "video"
    results = []
    for i, clip in enumerate(clips, 1):
        log(f"Cutting clip {i} of {len(clips)}: {clip.title}")
        path = render(video, words, clip, i, prefix=stem, style=style, watermark=watermark,
                      cut_pauses=cut_pauses, music=music, music_volume=music_volume, sfx=sfx,
                      cam=cam, tease=tease)
        results.append({**clip.model_dump(), "file": str(path), "source": str(video),
                        "style": style, "watermark": watermark, "cut_pauses": cut_pauses,
                        "music": music, "music_volume": music_volume, "sfx": sfx, "cam": cam,
                        "tease": tease})

    manifest = OUT_DIR / f"{stem}.clips.json"
    manifest.write_text(json.dumps(results, indent=2))
    return manifest


def upload_existing(manifest: Path, privacy: str, credit: str) -> None:
    """Upload clips the bot already made, asking about each one first."""
    if not manifest.exists():
        sys.exit(f"Not found: {manifest}\nLook in the output folder for a file ending in .clips.json")
    entries = json.loads(manifest.read_text())
    pending = [e for e in entries if not e.get("url")]
    if not pending:
        sys.exit("Every clip in this list is already uploaded.")

    print(f"{len(pending)} clips not uploaded yet. For each one: y = upload, n = skip, e = edit title.\n")
    yt = youtube_client()
    for entry in pending:
        path = Path(entry["file"])
        if not path.exists():
            print(f"Skipping, file missing: {path.name}")
            continue
        print(f"{entry['score']}/10  {entry['title']}\n    {path.name}")
        answer = input("    Upload? [y/n/e] ").strip().lower()
        if answer == "e":
            entry["title"] = input("    New title: ").strip() or entry["title"]
            answer = "y"
        if answer != "y":
            print("    skipped\n")
            continue
        clip = clip_from_entry(entry)
        entry["url"] = upload(yt, path, clip, privacy, credit)
        manifest.write_text(json.dumps(entries, indent=2))  # save after each so a crash loses nothing
        print(f"    uploaded ({privacy}): {entry['url']}\n")
    print("Done.")


# ─── Main ────────────────────────────────────────────────────────────────────
def main() -> None:
    p = argparse.ArgumentParser(description="Turn a long video into YouTube Shorts.")
    p.add_argument("source", nargs="?", help="Video file path or URL")
    p.add_argument("--upload-existing", metavar="CLIPS_JSON",
                   help="Upload clips already made, from an output/*.clips.json file")
    p.add_argument("--count", type=int, default=5, help="Max clips to make (default 5)")
    p.add_argument("--focus", default="mix", choices=list(FOCUS), help="mix, funny or hype")
    p.add_argument("--whisper", default="small", help="Whisper model: tiny, base, small, medium")
    p.add_argument("--upload", action="store_true", help="Upload clips to YouTube")
    p.add_argument("--privacy", default="private", choices=["private", "unlisted", "public"])
    p.add_argument("--style", default="full", choices=list(STYLES), help="full (zooms, glowing words) or blur")
    p.add_argument("--no-music", action="store_true", help="No background music")
    p.add_argument("--no-sfx", action="store_true", help="No sound effects")
    p.add_argument("--no-tease", action="store_true", help="Don't open on the punchline")
    p.add_argument("--stats", action="store_true", help="Refresh YouTube stats for posted clips and exit")
    p.add_argument("--keep-pauses", action="store_true", help="Don't cut out pauses")
    p.add_argument("--watermark", default="", help="Small channel name under the captions, full style only")
    p.add_argument("--credit", default="", help='Credit line, e.g. "Clipped from @creator with permission"')
    args = p.parse_args()

    if args.stats:
        print(f"Updated stats for {fetch_stats()} clips.")
        print(performance_notes() or "Not enough data yet (need 4+ Shorts with 50+ views).")
        return
    if args.upload_existing:
        upload_existing(Path(args.upload_existing).expanduser(), args.privacy, args.credit)
        return
    if not args.source:
        p.error("give a video file or URL, or use --upload-existing")

    try:
        manifest = make_clips(args.source, args.count, args.whisper, style=args.style, watermark=args.watermark,
                              cut_pauses=not args.keep_pauses, music=not args.no_music,
                              sfx=not args.no_sfx, focus=args.focus, tease=not args.no_tease)
    except ClipperError as e:
        sys.exit(str(e))
    entries = json.loads(manifest.read_text())
    if args.upload:
        yt = youtube_client()
        for entry in entries:
            clip = clip_from_entry(entry)
            entry["url"] = upload(yt, Path(entry["file"]), clip, args.privacy, args.credit)
            manifest.write_text(json.dumps(entries, indent=2))
            print(f"    uploaded ({args.privacy}): {entry['url']}")
    print(f"\nDone. {len(entries)} clips in {OUT_DIR}. Details: {manifest}")


if __name__ == "__main__":
    main()
