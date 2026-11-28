"""Download a lecture recording from the link copied out of the browser.

Blackboard gives the video's address only to a logged-in browser, so the user
still copies it there (F12 command). This module then fetches it: a direct
video link is streamed to disk; an HLS playlist (.m3u8) is remuxed to MP4 with
PyAV, which the app already bundles. Browser-only addresses (blob:) cannot be
fetched outside the browser and are rejected with an explanation.
"""

from __future__ import annotations

from pathlib import Path
import re
import threading
from typing import Callable
import urllib.error
import urllib.request

ProgressCallback = Callable[[int, int], None]  # received bytes, total bytes (0 if unknown)


class DownloadError(RuntimeError):
    """A download failed with a message meant for the user."""


class DownloadCancelled(RuntimeError):
    pass


def clean_link(text: str) -> str:
    """Strip whitespace and the quotes the browser console adds around copied strings."""
    link = str(text).strip().strip("'\"").strip()
    return link


def check_link(link: str) -> str:
    """Return the kind of link ('direct' or 'hls') or raise DownloadError."""
    if link.startswith("blob:"):
        raise DownloadError(
            "That link is a browser-only 'blob:' address, which only works inside the browser "
            "tab that created it. This recording streams in a way LectureWeave+ cannot fetch; "
            "download it from Blackboard's own download option instead, if it offers one."
        )
    if not re.match(r"^https?://", link, re.IGNORECASE):
        raise DownloadError(
            "Paste the link copied with the F12 command; it should start with https://."
        )
    return "hls" if ".m3u8" in link.lower().split("?", 1)[0] else "direct"


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for number in range(2, 1000):
        candidate = path.with_name(f"{path.stem} ({number}){path.suffix}")
        if not candidate.exists():
            return candidate
    raise DownloadError(f"Could not find a free file name next to {path}.")


def _looks_like_video(head: bytes) -> bool:
    # MP4/MOV ('ftyp'), WebM/Matroska (EBML), MPEG-TS sync byte, FLV, AVI/RIFF.
    return (
        head[4:8] == b"ftyp"
        or head[:4] == b"\x1a\x45\xdf\xa3"
        or head[:1] == b"\x47"
        or head[:3] == b"FLV"
        or head[:4] == b"RIFF"
        or b"moov" in head[:64]
        or b"mdat" in head[:64]
    )


def download_direct(
    link: str,
    destination: Path,
    progress: ProgressCallback | None = None,
    cancel: threading.Event | None = None,
) -> Path:
    partial = destination.with_name(destination.name + ".part")
    request = urllib.request.Request(link, headers={"User-Agent": "Mozilla/5.0 LectureWeavePlus"})
    try:
        response = urllib.request.urlopen(request, timeout=30)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise DownloadError(
                "The link was refused (it has probably expired). Play the recording again in "
                "the browser, copy a fresh link with the F12 command and try again."
            ) from exc
        raise DownloadError(f"The server returned HTTP {exc.code} for that link.") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise DownloadError(f"Could not reach the recording: {exc}") from exc
    with response:
        total = int(response.headers.get("Content-Length") or 0)
        content_type = str(response.headers.get("Content-Type") or "").lower()
        received = 0
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with partial.open("wb") as handle:
                first = True
                while True:
                    if cancel is not None and cancel.is_set():
                        raise DownloadCancelled()
                    chunk = response.read(1024 * 512)
                    if not chunk:
                        break
                    if first:
                        first = False
                        if "text/html" in content_type or not _looks_like_video(chunk[:64]):
                            raise DownloadError(
                                "That link returned a web page, not a video. Copy the link again "
                                "while the recording is playing, using the F12 command."
                            )
                    handle.write(chunk)
                    received += len(chunk)
                    if progress:
                        progress(received, total)
            if received == 0:
                raise DownloadError("The link returned no data.")
            if total and received < total:
                raise DownloadError("The download was cut short. Try again.")
            partial.replace(destination)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
    return destination


def download_hls(
    link: str,
    destination: Path,
    progress: ProgressCallback | None = None,
    cancel: threading.Event | None = None,
) -> Path:
    import av

    partial = destination.with_name(destination.name + ".part.mp4")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with av.open(link, timeout=30) as source, av.open(str(partial), "w", format="mp4") as target:
            mapping = {}
            for stream in source.streams:
                if stream.type in ("video", "audio"):
                    mapping[stream.index] = target.add_stream_from_template(stream)
            if not mapping:
                raise DownloadError("The playlist contains no audio or video.")
            duration = float(source.duration or 0) / 1_000_000
            for packet in source.demux(*[source.streams[i] for i in mapping]):
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelled()
                if packet.dts is None:
                    continue
                packet.stream = mapping[packet.stream.index]
                target.mux(packet)
                if progress and duration and packet.pts is not None and packet.time_base:
                    seconds = float(packet.pts * packet.time_base)
                    progress(int(seconds * 1000), int(duration * 1000))
        partial.replace(destination)
    except (DownloadError, DownloadCancelled):
        partial.unlink(missing_ok=True)
        raise
    except Exception as exc:
        partial.unlink(missing_ok=True)
        raise DownloadError(f"Could not download the streamed recording: {exc}") from exc
    return destination


def download_recording(
    link: str,
    destination: Path,
    progress: ProgressCallback | None = None,
    cancel: threading.Event | None = None,
) -> Path:
    """Download the recording to ``destination`` (an existing file is never overwritten)."""
    link = clean_link(link)
    kind = check_link(link)
    destination = unique_path(destination)
    if kind == "hls":
        return download_hls(link, destination, progress, cancel)
    return download_direct(link, destination, progress, cancel)
