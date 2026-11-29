"""Voiceover generation with word-level timings (for synced captions).

Primary engine: Microsoft Edge neural voices via `edge-tts` (free, natural sounding).
Fallback: `espeak-ng` (offline, robotic) with estimated word timings.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Word:
    text: str
    start: float  # seconds
    end: float


@dataclass
class Speech:
    audio_path: Path
    duration: float
    words: list[Word]
    engine: str


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    return float(out)


def estimate_word_timings(text: str, duration: float, lead: float = 0.05) -> list[Word]:
    """Spread words over the audio proportionally to their length (+ pause weight for punctuation)."""
    tokens = text.split()
    if not tokens:
        return []
    weights = [len(t) + 2 + (3 if t[-1] in ".!?" else 1.5 if t[-1] in ",;:" else 0) for t in tokens]
    total = sum(weights)
    usable = max(duration - lead, 0.1)
    t, words = lead, []
    for tok, w in zip(tokens, weights):
        span = usable * w / total
        words.append(Word(tok, t, t + span * 0.92))
        t += span
    return words


async def _edge(text: str, voice: str, out: Path, rate: str) -> list[Word]:
    import edge_tts

    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or None  # aiohttp ignores env proxies
    comm = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary", proxy=proxy)
    words: list[Word] = []
    with open(out, "wb") as f:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start = chunk["offset"] / 1e7
                words.append(Word(chunk["text"], start, start + chunk["duration"] / 1e7))
    return words


def _attach_punctuation(text: str, words: list[Word]) -> list[Word]:
    """edge-tts boundaries drop punctuation; map them back onto the original tokens when counts match."""
    tokens = text.split()
    if len(tokens) == len(words):
        return [Word(tok, w.start, w.end) for tok, w in zip(tokens, words)]
    return words


# Natural voices tried in order when the configured one fails on some sentence.
BACKUP_VOICES = ["en-US-AndrewNeural", "en-US-BrianMultilingualNeural", "en-US-ChristopherNeural"]


def synthesize_edge(text: str, out_base: Path, voice: str, rate: str = "+8%", retries: int = 3) -> Speech:
    out_base.parent.mkdir(parents=True, exist_ok=True)
    mp3 = out_base.with_suffix(".mp3")
    last: Exception | None = None
    for attempt in range(retries):
        try:
            words = asyncio.run(_edge(text, voice, mp3, rate))
            if mp3.stat().st_size == 0:
                raise RuntimeError("edge-tts returned no audio")
            duration = probe_duration(mp3)
            words = _attach_punctuation(text, words) if words else estimate_word_timings(text, duration)
            return Speech(mp3, duration, words, f"edge-tts ({voice})")
        except Exception as exc:
            last = exc
            mp3.unlink(missing_ok=True)
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{voice}: {last}")


def synthesize_espeak(text: str, out_base: Path) -> Speech:
    espeak = shutil.which("espeak-ng") or shutil.which("espeak")
    if not espeak:
        raise RuntimeError("no natural voice worked and espeak-ng is not installed")
    out_base.parent.mkdir(parents=True, exist_ok=True)
    wav = out_base.with_suffix(".wav")
    subprocess.run([espeak, "-v", "en-us", "-s", "170", "-w", str(wav), text], check=True, capture_output=True)
    duration = probe_duration(wav)
    return Speech(wav, duration, estimate_word_timings(text, duration), "espeak-ng (robotic fallback)")


def synthesize_all(texts: list[str], out_dir: Path, voice: str, rate: str = "+8%", log=print) -> list[Speech]:
    """Voice every beat with ONE voice, so a video never switches voices part-way through."""
    voices = [voice] + [v for v in BACKUP_VOICES if v != voice]
    for v in voices:
        try:
            return [synthesize_edge(t, out_dir / f"voice_{i:02d}", v, rate) for i, t in enumerate(texts)]
        except RuntimeError as exc:
            log(f"  ! voice failed ({exc}); trying the next natural voice for the whole video")
    log("  !! WARNING: no natural voice was reachable, using the robotic espeak-ng voice for the whole video")
    for f in out_dir.glob("voice_*.mp3"):
        f.unlink()
    return [synthesize_espeak(t, out_dir / f"voice_{i:02d}") for i, t in enumerate(texts)]
