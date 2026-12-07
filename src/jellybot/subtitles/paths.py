"""Media path mapping, target planning and the no-overwrite atomic SRT write.

Rules (spec §4.4 / §5):
* *arr-reported paths are mapped into this container with `media_path_map`
  ("src=dst;src2=dst2", longest prefix wins, matched on path boundaries).
* The only file Jellykeeperr ever creates is `<video stem>.en.srt`, next to the video,
  inside `media_root` (checked with realpath, so symlinks cannot escape).
* Existing English sidecars (`<stem>.en*.srt`, `.eng*`, `.english*`, any case) mean
  "already has subtitles": nothing is written. Existing files are never modified,
  replaced or deleted.
* Writes go to a temp file in the same directory (O_EXCL, 0644, fsync) and are
  published with `link()` so an existing target makes the publish fail instead
  of being overwritten. Filesystems without hard links (some SMB mounts) fall
  back to an O_EXCL create of the target itself (still never overwrites).
"""

from __future__ import annotations

import errno
import os
import posixpath
import secrets
import struct
from dataclasses import dataclass

from ..sanitize import safe_child_path

VIDEO_EXTENSIONS = frozenset(
    {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".mts", ".mpg", ".mpeg", ".webm", ".ogm", ".flv"}
)
ENGLISH_TAGS = ("en", "eng", "english")

# PathRefused codes
BAD_PATH = "bad_path"
NOT_VIDEO = "not_video"
OUTSIDE_ROOT = "outside_root"
VIDEO_MISSING = "video_missing"
BAD_STEM = "bad_stem"
EXISTS = "exists"  # an English sidecar (or the exact target) already exists
DIR_CHANGED = "dir_changed"
WRITE_FAILED = "write_failed"

_NO_LINK_ERRNOS = frozenset(
    e for e in (getattr(errno, n, None) for n in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "EXDEV", "EMLINK", "ENOSYS"))
    if e is not None
)


class PathRefused(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code} {detail}".strip())
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class SubtitleTarget:
    video_path: str  # container path (mapped)
    directory: str  # realpath of the video's directory
    stem: str
    name: str  # "<stem>.en.srt"

    @property
    def path(self) -> str:
        return os.path.join(self.directory, self.name)


# --- mapping ------------------------------------------------------------------------

def parse_path_map(spec: str) -> list[tuple[str, str]]:
    """"src=dst;src2=dst2" -> [(src, dst)] sorted longest source first."""
    pairs: list[tuple[str, str]] = []
    for part in (spec or "").split(";"):
        if "=" not in part:
            continue
        src, dst = (x.strip() for x in part.split("=", 1))
        if src and dst:
            pairs.append((posixpath.normpath(src), posixpath.normpath(dst)))
    pairs.sort(key=lambda p: len(p[0]), reverse=True)
    return pairs


def map_arr_path(arr_path: str, path_map: str) -> str:
    """Map an *arr path into the container. Longest matching prefix wins; unmapped paths pass through
    unchanged (the media_root containment check still applies)."""
    if not arr_path or "\x00" in arr_path or not arr_path.startswith("/"):
        raise PathRefused(BAD_PATH, "not an absolute path")
    if ".." in arr_path.split("/"):
        raise PathRefused(BAD_PATH, "traversal component")
    p = posixpath.normpath(arr_path)
    for src, dst in parse_path_map(path_map):
        if p == src:
            return dst
        if p.startswith(src.rstrip("/") + "/"):
            return posixpath.join(dst, p[len(src.rstrip("/")) + 1:])
    return p


OSDB_CHUNK = 64 * 1024


def osdb_hash(path: str) -> str | None:
    """OpenSubtitles moviehash: file size + sum of the first and last 64 KiB read as little-endian
    uint64, modulo 2**64, as 16 lower-case hex digits. Reads 128 KiB. Returns None (silently) when the
    file is shorter than 64 KiB or cannot be read: the search then simply runs without the hint."""
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            if size < OSDB_CHUNK:
                return None
            head = f.read(OSDB_CHUNK)
            f.seek(size - OSDB_CHUNK)
            tail = f.read(OSDB_CHUNK)
    except OSError:
        return None
    if len(head) != OSDB_CHUNK or len(tail) != OSDB_CHUNK:
        return None
    words = f"<{OSDB_CHUNK // 8}Q"
    total = size + sum(struct.unpack(words, head)) + sum(struct.unpack(words, tail))
    return f"{total & 0xFFFFFFFFFFFFFFFF:016x}"


# --- inspection ---------------------------------------------------------------------

def media_root_available(media_root: str) -> bool:
    """Root exists, is a directory and is not empty (an unmounted mount point is usually empty)."""
    try:
        return os.path.isdir(media_root) and any(True for _ in os.scandir(media_root))
    except OSError:
        return False


def is_english_sidecar(file_name: str, stem: str) -> bool:
    """`<stem>.<tags>.srt` where the first tag starts with en/eng/english, or any tag is an English
    language tag (en, eng, english, en-XX, en_XX). Case-insensitive (SMB shares often are)."""
    fn, st = file_name.lower(), stem.lower()
    if not (fn.startswith(st + ".") and fn.endswith(".srt")):
        return False
    tags = fn[len(st) + 1:-4].split(".")
    if not tags or tags == [""]:
        return False
    if tags[0].startswith("en"):
        return True
    return any(t in ENGLISH_TAGS or t.startswith(("en-", "en_")) for t in tags)


def existing_english_srt(directory: str | int, stem: str) -> list[str]:
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return sorted(n for n in names if is_english_sidecar(n, stem))


def plan_target(arr_video_path: str, *, media_root: str, path_map: str, lang: str = "en") -> SubtitleTarget:
    """Validate everything about where a subtitle for this video would go. Raises PathRefused."""
    video = map_arr_path(arr_video_path, path_map)
    base = posixpath.basename(video)
    stem, ext = posixpath.splitext(base)
    if ext.lower() not in VIDEO_EXTENSIONS:
        raise PathRefused(NOT_VIDEO, ext.lower()[:10])
    if not stem or stem in (".", "..") or any(c in stem for c in ("/", "\\", "\x00")):
        raise PathRefused(BAD_STEM)
    if not safe_child_path(media_root, video) or not safe_child_path(media_root, posixpath.dirname(video)):
        raise PathRefused(OUTSIDE_ROOT)
    if not os.path.isfile(video):
        raise PathRefused(VIDEO_MISSING)
    directory = os.path.realpath(posixpath.dirname(video))
    if not safe_child_path(media_root, directory) or not safe_child_path(media_root, os.path.realpath(video)):
        raise PathRefused(OUTSIDE_ROOT)
    target = SubtitleTarget(video_path=video, directory=directory, stem=stem, name=f"{stem}.{lang}.srt")
    if not safe_child_path(media_root, target.path):
        raise PathRefused(OUTSIDE_ROOT)
    if os.path.lexists(target.path) or existing_english_srt(directory, stem):
        raise PathRefused(EXISTS)
    return target


# --- writing ------------------------------------------------------------------------

def write_srt_atomic(target: SubtitleTarget, data: bytes, *, media_root: str) -> str:
    """Create `target.path` with `data`. Never overwrites, never follows a symlink at the target.

    Returns the written path. Raises PathRefused(EXISTS) if anything English appeared meanwhile.
    """
    if not safe_child_path(media_root, target.directory) or os.path.realpath(target.directory) != target.directory:
        raise PathRefused(DIR_CHANGED)
    flags_dir = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dfd = os.open(target.directory, flags_dir)
    except OSError as e:
        raise PathRefused(DIR_CHANGED, type(e).__name__) from e
    try:
        st_fd, st_path = os.fstat(dfd), os.stat(target.directory, follow_symlinks=False)
        if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
            raise PathRefused(DIR_CHANGED)
        if existing_english_srt(dfd, target.stem):
            raise PathRefused(EXISTS)
        excl = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        tmp = f".jellybot-{secrets.token_hex(6)}.srt.tmp"
        fd = os.open(tmp, excl, 0o644, dir_fd=dfd)
        try:
            try:
                _write_all(fd, data)
            finally:
                os.close(fd)
            try:
                os.link(tmp, target.name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
            except FileExistsError as e:
                raise PathRefused(EXISTS) from e
            except OSError as e:
                if e.errno not in _NO_LINK_ERRNOS:
                    raise PathRefused(WRITE_FAILED, type(e).__name__) from e
                _create_exclusive(dfd, target.name, data, excl)
        finally:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
        try:
            os.fsync(dfd)
        except OSError:
            pass
    finally:
        os.close(dfd)
    return target.path


def _write_all(fd: int, data: bytes) -> None:
    try:
        os.fchmod(fd, 0o644)
    except OSError:  # some network filesystems ignore modes
        pass
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]
    os.fsync(fd)


def _create_exclusive(dfd: int, name: str, data: bytes, flags: int) -> None:
    """Fallback without hard links: O_EXCL create of the final name (never overwrites)."""
    try:
        fd = os.open(name, flags, 0o644, dir_fd=dfd)
    except FileExistsError as e:
        raise PathRefused(EXISTS) from e
    except OSError as e:
        raise PathRefused(WRITE_FAILED, type(e).__name__) from e
    try:
        _write_all(fd, data)
    except OSError as e:
        os.close(fd)
        try:  # only ever removes the file this call just created
            os.unlink(name, dir_fd=dfd)
        except OSError:
            pass
        raise PathRefused(WRITE_FAILED, type(e).__name__) from e
    os.close(fd)
