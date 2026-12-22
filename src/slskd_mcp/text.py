"""String normalisation shared by the resolver and the matcher."""
from __future__ import annotations

import re
import unicodedata

# Words that mark a different version of a track or release. A candidate that
# contains one of these is rejected unless the request contains it too.
VARIANT_WORDS = (
    "live", "remix", "rmx", "mix", "edit", "instrumental", "karaoke", "acoustic",
    "demo", "cover", "tribute", "8 bit", "8bit", "lullaby", "reprise", "acapella",
    "a cappella", "piano version", "orchestral", "sped up", "slowed", "nightcore",
    "bootleg", "rehearsal", "session", "unplugged", "radio", "extended", "dub",
)

_FEAT = re.compile(r"\b(feat|ft|featuring)\b\.?.*$")


def norm(s: str | None) -> str:
    """Lowercase, strip accents and punctuation, collapse whitespace."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace("&", " and ").replace("’", "'").replace("'", "")
    s = re.sub(r"[^\w\s]", " ", s)
    s = s.replace("_", " ")
    return re.sub(r"\s+", " ", s).strip()


def strip_feat(s: str) -> str:
    return _FEAT.sub("", norm(s)).strip()


def _words(s: str) -> str:
    return f" {norm(s)} "


def variant_markers(s: str) -> set[str]:
    w = _words(s)
    return {v for v in VARIANT_WORDS if f" {v} " in w}


# Edits are the same recording cut differently: offered to the user as versions
# of a song rather than discarded.
EDIT_WORDS = {"edit", "radio", "extended", "mix"}


def has_variant_marker(candidate: str, request: str, *, edits_count: bool = True) -> bool:
    """True if `candidate` carries a version marker that `request` does not.

    With edits_count=False, radio edits / extended versions are not counted.
    """
    extra = variant_markers(candidate) - variant_markers(request)
    if not edits_count:
        extra -= EDIT_WORDS
    return bool(extra)


_TRACKNO = re.compile(
    r"""^\s*(
        (cd|disc|disk)?\s*\d{1,2}[-.]\d{2,3}(?=[\s._-])  # 1-01, 2.05, cd1-03 (never spaced:
                                                        # "01 - 15 Step" is track 1, "15 Step")
      | [a-d]\d{1,2}                                # vinyl sides: A1, B2
      | \d{1,3}                                     # 01
    )(\s*[-._)\]]\s*|\s+)""",
    re.X | re.I,
)


def track_stem(basename: str, artist: str | None = None, album: str | None = None,
               drop_brackets: bool = False) -> str:
    """Reduce a filename to its probable track title.

    '1-01 15 Step.flac'                -> '15 step'
    '03 - Radiohead - Nude.mp3'        -> 'nude'
    'Radiohead - In Rainbows - 04 - Weird Fishes.flac' -> 'weird fishes'
    """
    stem = basename.rsplit(".", 1)[0] if "." in basename else basename
    # Scene style: '214-axwell_and_shapov-belong_(original)'. Underscores are spaces
    # and a bare '-' separates fields.
    scene = "_" in stem and " " not in stem
    s = stem.replace("_", " ")
    sep = r"\s*-\s*|\s*–\s*" if scene else r"\s+-\s+|\s*–\s*"
    # Peel "Artist -" / "Album -" segments and ONE leading track number, in any
    # order. Only one number: titles like "15 Step" start with digits.
    number_done = False
    for _ in range(4):
        before = s
        m = None if number_done else _TRACKNO.match(s)
        if m and len(s) > m.end():
            s = s[m.end():]
            number_done = True
        parts = re.split(sep, s, maxsplit=1)
        if len(parts) == 2 and parts[1].strip():
            head = parts[0]
            if (artist and same_artist(head, artist)) or (album and head and norm(head) == norm(album)):
                s = parts[1]
        if s == before:
            break
    if scene:
        # trailing scene tags after the title: '-proper', '-zzzz'
        s = re.split(sep, s, maxsplit=1)[0]
    s = strip_neutral(s)
    if drop_brackets:
        s = strip_brackets(s)
    return norm(s)


# Tags that say nothing about which version a file is.
_NEUTRAL = re.compile(
    r"[(\[]\s*(original( mix| version)?|album version|clean|explicit|dirty|remaster(ed)?( \d{4})?"
    r"|\d{4} remaster(ed)?|official audio|hq|hd|mono|stereo|\d+\s*kbps|flac|mp3)\s*[)\]]", re.I)
_BRACKETS = re.compile(r"[(\[][^)\]]*[)\]]")


def strip_neutral(s: str) -> str:
    return _NEUTRAL.sub(" ", s.replace("_", " "))


def strip_brackets(s: str) -> str:
    return _BRACKETS.sub(" ", s.replace("_", " "))


_CONNECTORS = {"and", "feat", "ft", "featuring", "x", "vs", "with", "the"}


def artist_tokens(artist: str) -> set[str]:
    """'Axwell & Shapov' -> {'axwell', 'shapov'}: comparable with 'Axwell, Shapov'."""
    return {w for w in norm(artist).split() if w not in _CONNECTORS}


def same_artist(a: str, b: str) -> bool:
    ta, tb = artist_tokens(a), artist_tokens(b)
    return bool(ta) and ta == tb


def search_text(*parts: str) -> str:
    """Soulseek requires every word to appear in the path, so drop connector words
    ('&' may be written 'and', ',' or 'x') and keep the rest."""
    words = norm(" ".join(p for p in parts if p)).split()
    return " ".join(w for w in words if w not in {"and", "feat", "ft", "featuring"})
