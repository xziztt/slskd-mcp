"""Optional post-download step: move a job's files into a tidy folder layout,
e.g. "<Album Artist>/<Album> (<Year>)/". Files are renamed in place on the same
filesystem; tags are never modified. Only the job's own files are touched, nothing
is ever overwritten, and the old folder is removed only if it ends up empty.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

DEFAULT_TEMPLATE = "{artist}/{album} ({year})"

_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe(name: str, limit: int = 120) -> str:
    """A path component that is valid on Linux, Windows (Samba/NTFS) and macOS."""
    s = _BAD.sub("_", name).strip().rstrip(". ")
    s = re.sub(r"\s+", " ", s)
    return (s[:limit].rstrip(". ") or "_")


def _tag(tags, key: str) -> str:
    try:
        v = tags.get(key) if tags else None
    except Exception:
        return ""
    return str(v[0]).strip() if isinstance(v, list) and v else str(v or "").strip()


def _year(s: str) -> str:
    m = re.search(r"\d{4}", s or "")
    return m.group(0) if m else ""


def render(template: str, fields: dict) -> list[str]:
    """Fill the template and drop empty bits such as '()' when the year is unknown."""
    out = []
    for part in template.split("/"):
        p = part.format(**fields)
        p = re.sub(r"\(\s*\)|\[\s*\]", "", p)
        p = re.sub(r"\s+", " ", p).strip(" -")
        if p:
            out.append(safe(p))
    return out


def plan(music_dir: Path, paths: list[Path], fallback: dict, template: str = DEFAULT_TEMPLATE
         ) -> tuple[Path, list[tuple[Path, Path]]]:
    """Decide the destination folder and (src, dst) pairs for one job."""
    import mutagen

    first = None
    discs: dict[Path, str] = {}
    for p in paths:
        try:
            m = mutagen.File(p, easy=True)
        except Exception:
            m = None
        tags = m.tags if m else None
        if first is None and tags:
            first = tags
        discs[p] = (_tag(tags, "discnumber").split("/")[0] or "").lstrip("0")
    fields = {
        "artist": _tag(first, "albumartist") or _tag(first, "artist") or fallback.get("artist", ""),
        "album": _tag(first, "album") or fallback.get("album", "") or "Singles",
        "year": _year(_tag(first, "date") or _tag(first, "originaldate")) or str(fallback.get("year") or ""),
    }
    rel = render(template, fields) or ["_unsorted"]
    dest = music_dir.joinpath(*rel)

    # Never merge into an existing folder that already holds any of these names.
    names = [p.name for p in paths]
    multi_disc = len({p.parent for p in paths}) > 1 or len(set(names)) < len(names)
    def target_names():
        out = []
        for p in paths:
            n = p.name
            if multi_disc and discs.get(p) and not re.match(rf"^{discs[p]}[-.]", n):
                n = f"{discs[p]}-{n}"
            out.append(n)
        return out
    tnames = target_names()
    candidate, i = dest, 2
    while candidate.exists() and any((candidate / n).exists() for n in tnames):
        candidate = dest.with_name(f"{dest.name} ({i})")
        i += 1
    return candidate, [(p, candidate / n) for p, n in zip(paths, tnames)]


def organize(music_dir: Path | None, located: list[str], fallback: dict,
             template: str = DEFAULT_TEMPLATE) -> dict:
    if music_dir is None or not music_dir.is_dir():
        return {"organized": False, "note": "music dir not mounted"}
    if not os.access(music_dir, os.W_OK):
        return {"organized": False, "note": "music dir is mounted read-only; mount it read-write "
                                            "to let the server organise downloads"}
    paths = [Path(p) for p in located if Path(p).exists()]
    if not paths:
        return {"organized": False, "note": "no files to move"}
    dest, moves = plan(music_dir, paths, fallback, template)
    if all(src == dst for src, dst in moves):
        return {"organized": True, "location": str(dest), "moved": 0, "note": "already in place"}
    dest.mkdir(parents=True, exist_ok=True)
    moved, errors = [], []
    for src, dst in moves:
        if dst.exists():
            errors.append(f"exists, left in place: {dst.name}")
            continue
        try:
            os.rename(src, dst)  # same filesystem: atomic, no copy
            moved.append(dst.name)
        except OSError as e:
            errors.append(f"{src.name}: {e.strerror}")
    removed = []
    for d in sorted({src.parent for src, _ in moves}, key=lambda x: -len(x.parts)):
        if d != music_dir and d.is_dir() and music_dir in d.parents:
            try:
                d.rmdir()  # only succeeds if empty
                removed.append(d.name)
            except OSError:
                pass
    return {"organized": not errors, "location": str(dest), "moved": len(moved),
            "errors": errors, "removed_empty_folders": removed}
