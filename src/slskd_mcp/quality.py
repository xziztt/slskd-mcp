"""Audio quality tiers derived from slskd file metadata."""
from __future__ import annotations

from dataclasses import dataclass

LOSSLESS_EXT = {"flac", "alac", "wav", "aiff", "aif", "ape", "wv"}
LOSSY_EXT = {"mp3", "m4a", "aac", "ogg", "opus", "wma"}
AUDIO_EXT = LOSSLESS_EXT | LOSSY_EXT

# Higher is better.
TIER_HIRES = 5      # lossless, >16 bit or >48 kHz
TIER_LOSSLESS = 4   # lossless, CD quality (or depth unknown)
TIER_HIGH = 3       # MP3 320 / AAC >= 256
TIER_GOOD = 2       # MP3 V0 / >= 192
TIER_LOW = 1        # anything else

TIER_NAMES = {
    TIER_HIRES: "lossless hi-res",
    TIER_LOSSLESS: "lossless",
    TIER_HIGH: "lossy 320/256",
    TIER_GOOD: "lossy V0/192+",
    TIER_LOW: "lossy low",
}


def ext_of(filename: str) -> str:
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


@dataclass
class FileQuality:
    tier: int
    label: str


def file_quality(f: dict) -> FileQuality:
    ext = (f.get("extension") or "").lower() or ext_of(f.get("filename", ""))
    br = f.get("bitRate")
    depth = f.get("bitDepth")
    rate = f.get("sampleRate")
    # m4a can be ALAC (lossless, reports bit depth) or AAC (lossy, reports bitrate only).
    lossless = ext in LOSSLESS_EXT or (ext == "m4a" and depth and not br)
    if lossless:
        # NB: a lossy->FLAC transcode cannot be detected from metadata (it has a
        # normal FLAC size); that needs spectral analysis, which is not done here.
        hires = (depth and depth > 16) or (rate and rate > 48000)
        tier = TIER_HIRES if hires else TIER_LOSSLESS
        label = ext.upper()
        if depth or rate:
            label += f" {depth or '?'}bit/{(rate or 0) / 1000:g}kHz"
        return FileQuality(tier, label)
    if ext in LOSSY_EXT:
        label = ext.upper() + (f" {br}" if br else "")
        if f.get("isVariableBitRate"):
            label += " VBR"
        if br is None:
            return FileQuality(TIER_LOW, label + " (bitrate unknown)")
        if (ext == "mp3" and br >= 315) or (ext in {"m4a", "aac", "ogg", "opus"} and br >= 256):
            return FileQuality(TIER_HIGH, label)
        if br >= 190:
            return FileQuality(TIER_GOOD, label)
        return FileQuality(TIER_LOW, label)
    return FileQuality(0, ext or "unknown")


def fidelity(f: dict) -> float:
    """Tie-breaker within a tier: bits x kHz for lossless, kbps for lossy."""
    if file_quality(f).tier >= TIER_LOSSLESS:
        return (f.get("bitDepth") or 16) * (f.get("sampleRate") or 44100) / 1000
    return float(f.get("bitRate") or 0)


def is_audio(filename: str) -> bool:
    return ext_of(filename) in AUDIO_EXT
