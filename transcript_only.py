"""Transcript-only mode: just the words and who said them.

For recordings that are not lectures (a meeting, an interview, a video call):
no slide detection, OCR or deck matching. The audio is pulled out of the
video once, transcribed, optionally labelled by speaker with WhisperX, and
written as a clean timestamped transcript.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
import re
import wave
from typing import Any, Callable

import numpy as np

AUDIO_SUFFIXES = {".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg", ".opus", ".wma"}
SAMPLE_RATE = 16000

ProgressCallback = Callable[[str, int, int, str], None]


def is_audio_file(path: Path) -> bool:
    return Path(path).suffix.lower() in AUDIO_SUFFIXES


def extract_audio(
    source: Path,
    destination: Path,
    progress_callback: ProgressCallback | None = None,
) -> tuple[Path, float]:
    """Write the first audio track as 16 kHz mono WAV (Whisper's own format).

    Returns the WAV path and the duration in seconds. Only the audio stream is
    decoded, so this is far quicker than reading the video.
    """
    import av

    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    with av.open(str(source)) as container:
        if not container.streams.audio:
            raise RuntimeError("This file has no audio track to transcribe.")
        stream = container.streams.audio[0]
        total = float(container.duration or 0) / 1_000_000
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        written = 0
        with wave.open(str(partial), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(SAMPLE_RATE)
            for frame in container.decode(stream):
                for converted in resampler.resample(frame):
                    data = converted.to_ndarray().astype(np.int16).tobytes()
                    out.writeframes(data)
                    written += converted.samples
                if progress_callback and total and written % (SAMPLE_RATE * 30) < 2048:
                    seconds = written / SAMPLE_RATE
                    progress_callback(
                        "audio", int(seconds), int(total),
                        f"Extracting the audio — {int(seconds // 60)} of {int(total // 60)} min",
                    )
            for converted in resampler.resample(None):
                out.writeframes(converted.to_ndarray().astype(np.int16).tobytes())
                written += converted.samples
    partial.replace(destination)
    return destination, written / SAMPLE_RATE


def speaker_names(segments: list[dict[str, Any]]) -> dict[str, str]:
    """Map WhisperX labels (SPEAKER_00…) to Speaker 1, 2… in order of first speech."""
    names: dict[str, str] = {}
    for segment in sorted(segments, key=lambda item: float(item["start"])):
        label = segment.get("speaker")
        if label and label not in names:
            names[label] = f"Speaker {len(names) + 1}"
    return names


def clock(seconds: float) -> str:
    whole = max(0, int(seconds))
    return f"{whole // 3600:02d}:{whole % 3600 // 60:02d}:{whole % 60:02d}"


def transcript_paragraphs(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from claude_pack import build_paragraphs

    names = speaker_names(segments)
    named = [dict(segment, speaker=names.get(segment.get("speaker"))) for segment in segments]
    return build_paragraphs(named, set())


def write_transcript_markdown(
    path: Path,
    title: str,
    source_name: str,
    duration: float,
    segments: list[dict[str, Any]],
    model_name: str,
    speaker_note: str,
) -> dict[str, Any]:
    paragraphs = transcript_paragraphs(segments)
    speakers = sorted({p["speaker"] for p in paragraphs if p.get("speaker")})
    lines = [
        f"# {title}",
        "",
        f"Source: {source_name} · Duration: {clock(duration)} · Transcribed {date.today().isoformat()} "
        f"with Whisper {model_name} · {speaker_note}",
        "",
        "Fillers (um, uh) are removed; nothing else is reworded. `⟦word?⟧` marks a low-confidence word.",
        "",
    ]
    for paragraph in paragraphs:
        speaker = f"**{paragraph['speaker']}:** " if paragraph.get("speaker") else ""
        lines.append(f"[{clock(paragraph['start'])}] {speaker}{paragraph['text']}")
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines).rstrip() + "\n"
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    path.write_text(text, encoding="utf-8")
    return {"paragraphs": len(paragraphs), "speakers": len(speakers), "words": len(text.split())}


def write_transcript_docx(
    path: Path,
    title: str,
    source_name: str,
    duration: float,
    segments: list[dict[str, Any]],
    speaker_note: str,
) -> None:
    from docx import Document
    from docx.shared import Pt, RGBColor

    from lecture_to_docx import xml_safe_text

    document = Document()
    document.styles["Normal"].font.name = "Aptos"
    document.styles["Normal"].font.size = Pt(11)
    document.add_heading(xml_safe_text(title), level=0)
    meta = document.add_paragraph()
    meta_run = meta.add_run(f"{source_name} · {clock(duration)} · {speaker_note}")
    meta_run.font.size = Pt(9)
    meta_run.font.color.rgb = RGBColor(0x5F, 0x58, 0x68)
    for paragraph in transcript_paragraphs(segments):
        block = document.add_paragraph()
        stamp = block.add_run(f"[{clock(paragraph['start'])}] ")
        stamp.font.size = Pt(9)
        stamp.font.color.rgb = RGBColor(0x5F, 0x58, 0x68)
        if paragraph.get("speaker"):
            label = block.add_run(f"{paragraph['speaker']}: ")
            label.bold = True
        block.add_run(xml_safe_text(paragraph["text"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(path))
