"""Recording mode: just the words and who said them.

For recordings that are not lectures: game sessions, meetings, calls,
interviews. There is no slide detection, OCR or deck matching. The audio of
one or more files is joined into one track, transcribed, aligned and labelled
by speaker with WhisperX, and written as a faithful, timestamped transcript
that is honest about what it is unsure of.

Each step's result is saved in the job folder, so a late failure, a cancelled
run or a new number of people redoes only what is needed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import shutil
import wave
import zipfile
from typing import Any, Callable

import numpy as np

AUDIO_SUFFIXES = {".m4a", ".mp3", ".wav", ".aac", ".flac", ".ogg", ".opus", ".wma"}
SAMPLE_RATE = 16000
GAP_SECONDS = 120.0
CONVERSATION_PROMPT = "A recorded conversation. Names are spelled correctly, with full punctuation."
ORDINALS = ["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth"]

ProgressCallback = Callable[[str, int, int, str], None]


def is_audio_file(path: Path) -> bool:
    return Path(path).suffix.lower() in AUDIO_SUFFIXES


def clock(seconds: float) -> str:
    whole = max(0, int(seconds))
    return f"{whole // 3600:02d}:{whole % 3600 // 60:02d}:{whole % 60:02d}"


def duration_words(seconds: float) -> str:
    whole = int(round(seconds))
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    if hours:
        parts.append(f"{hours} h")
    if minutes or hours:
        parts.append(f"{minutes} min")
    parts.append(f"{secs} s")
    return " ".join(parts)


# --- audio ------------------------------------------------------------------

def extract_audio(
    sources: list[Path] | Path,
    destination: Path,
    progress_callback: ProgressCallback | None = None,
) -> tuple[Path, float, list[dict[str, Any]]]:
    """Join the audio of the files, in order, as 16 kHz mono WAV.

    Returns the WAV path, the total duration in seconds, and the joins: for
    each file, the time it starts at in the joined track and its name.
    Only audio streams are decoded, so this is much quicker than reading video.
    """
    import av

    if isinstance(sources, (str, Path)):
        sources = [Path(sources)]
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    joins: list[dict[str, Any]] = []
    written = 0
    with wave.open(str(partial), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        for number, source in enumerate(sources, 1):
            joins.append({"start": written / SAMPLE_RATE, "name": Path(source).name})
            with av.open(str(source)) as container:
                if not container.streams.audio:
                    raise RuntimeError(f"{Path(source).name} has no audio track to transcribe.")
                stream = container.streams.audio[0]
                total = float(container.duration or 0) / 1_000_000
                resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
                file_start = written
                last_report = -1
                for frame in container.decode(stream):
                    for converted in resampler.resample(frame):
                        out.writeframes(converted.to_ndarray().astype(np.int16).tobytes())
                        written += converted.samples
                    minute = (written - file_start) // (SAMPLE_RATE * 60)
                    if progress_callback and total and minute != last_report:
                        last_report = minute
                        label = f"file {number} of {len(sources)}, " if len(sources) > 1 else ""
                        progress_callback(
                            "audio", int(minute), max(1, int(total // 60)),
                            f"Extracting the audio — {label}{minute} of {int(total // 60)} min",
                        )
                for converted in resampler.resample(None):
                    out.writeframes(converted.to_ndarray().astype(np.int16).tobytes())
                    written += converted.samples
    partial.replace(destination)
    return destination, written / SAMPLE_RATE, joins


# --- speakers and text --------------------------------------------------------

def speaker_names(segments: list[dict[str, Any]]) -> dict[str, str]:
    """Map WhisperX labels (SPEAKER_00…) to Speaker 1, 2… in order of first speech."""
    names: dict[str, str] = {}
    for segment in sorted(segments, key=lambda item: float(item["start"])):
        label = segment.get("speaker")
        if label and label not in names:
            names[label] = f"Speaker {len(names) + 1}"
    return names


PAUSE_SECONDS = 2.0


def split_turns(segments: list[dict[str, Any]], pause: float = PAUSE_SECONDS) -> list[dict[str, Any]]:
    """Split segments at long pauses and wherever the speaker of the words changes.

    Whisper can run speech either side of a long silence into one segment,
    and WhisperX labels each word, so one segment can hold two people. Each
    piece gets its own start time and the speaker of its words.
    """
    from lecture_to_docx import _segment_from_words

    pieces: list[dict[str, Any]] = []
    for segment in segments:
        words = [w for w in segment.get("words") or [] if "start" in w and "end" in w]
        if len(words) < 2:
            pieces.append(segment)
            continue
        current = [words[0]]
        for word in words[1:]:
            previous = current[-1]
            speaker_changed = (
                word.get("speaker") and previous.get("speaker") and word["speaker"] != previous["speaker"]
            )
            if float(word["start"]) - float(previous["end"]) >= pause or speaker_changed:
                pieces.append(_piece(segment, current, _segment_from_words))
                current = []
            current.append(word)
        pieces.append(_piece(segment, current, _segment_from_words))
    return pieces


def _piece(segment, words, build):
    piece = build(segment, words)
    speakers = [w.get("speaker") for w in words if w.get("speaker")]
    if speakers:
        piece["speaker"] = max(set(speakers), key=speakers.count)
    return piece


def transcript_paragraphs(
    segments: list[dict[str, Any]], known_terms: set[str] | None = None
) -> list[dict[str, Any]]:
    from claude_pack import build_paragraphs

    segments = split_turns(segments)
    names = speaker_names(segments)
    named = [dict(segment, speaker=names.get(segment.get("speaker"))) for segment in segments]
    return build_paragraphs(named, known_terms or set())


def find_gaps(
    segments: list[dict[str, Any]], duration: float, minimum: float = GAP_SECONDS
) -> list[tuple[float, float]]:
    """Stretches of at least ``minimum`` seconds with no transcribed words."""
    spans = sorted(
        (float(s["start"]), float(s["end"])) for s in split_turns(segments) if str(s.get("text", "")).strip()
    )
    gaps: list[tuple[float, float]] = []
    cursor = 0.0
    for start, end in spans:
        if start - cursor >= minimum:
            gaps.append((cursor, start))
        cursor = max(cursor, end)
    if duration - cursor >= minimum:
        gaps.append((cursor, duration))
    return gaps


def gaps_and_joins(
    segments: list[dict[str, Any]], duration: float, joins: list[dict[str, Any]]
) -> list[str]:
    events: list[tuple[int, int, str]] = []
    for index, join in enumerate(joins[1:], 2):
        ordinal = ORDINALS[index - 1] if index <= len(ORDINALS) else f"number {index}"
        events.append((int(join["start"]), 0, f"{clock(join['start'])} {ordinal} file starts ({join['name']})"))
    for start, end in find_gaps(segments, duration):
        events.append(
            (int(start), 1, f"{clock(start)} to {clock(end)} nothing transcribed ({duration_words(end - start)})")
        )
    return [text for _time, _kind, text in sorted(events)]


@dataclass
class TranscriptInfo:
    title: str
    sources: list[str]
    duration: float
    joins: list[dict[str, Any]]
    model_name: str
    speaker_note: str
    date_recorded: str = ""
    known_terms: set[str] = field(default_factory=set)


def _heading_lines(info: TranscriptInfo) -> list[str]:
    files = ", ".join(info.sources)
    if len(info.sources) > 1:
        files += " (joined in this order)"
    recorded = f"Recorded {info.date_recorded}" if info.date_recorded.strip() else "Date recorded not given"
    return [
        f"Recording: {files} · {clock(info.duration)} · {recorded}",
        f"Transcribed {date.today().isoformat()} on this PC with Whisper {info.model_name} · {info.speaker_note}",
    ]


NOTES = [
    "Fillers (um, uh) are removed; nothing else is reworded. `⟦word?⟧` marks a word the software wasn't sure of.",
    "Speaker labels are software guesses, line by line, even where a person's name is shown.",
]


def write_transcript_markdown(path: Path, info: TranscriptInfo, segments: list[dict[str, Any]]) -> dict[str, Any]:
    paragraphs = transcript_paragraphs(segments, info.known_terms)
    events = gaps_and_joins(segments, info.duration, info.joins)
    lines = [f"# {info.title}", ""] + _heading_lines(info) + [""] + NOTES + ["", "## Gaps and joins", ""]
    lines += [f"- {event}" for event in events] or ["- None found"]
    lines += ["", "## Transcript", ""]
    for paragraph in paragraphs:
        speaker = f"**{paragraph['speaker']}:** " if paragraph.get("speaker") else ""
        lines.append(f"[{clock(paragraph['start'])}] {speaker}{paragraph['text']}")
        lines.append("")
    lines.append("END OF TRANSCRIPT")
    text = "\n".join(lines) + "\n"
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    speakers = {p["speaker"] for p in paragraphs if p.get("speaker")}
    return {
        "paragraphs": len(paragraphs),
        "speakers": len(speakers),
        "words": len(text.split()),
        "events": len(events),
        "uncertain": text.split("## Transcript", 1)[-1].count("⟦"),
    }


def write_transcript_docx(path: Path, info: TranscriptInfo, segments: list[dict[str, Any]]) -> None:
    from docx import Document
    from docx.shared import Pt, RGBColor

    from lecture_to_docx import xml_safe_text

    grey = RGBColor(0x5F, 0x58, 0x68)
    document = Document()
    document.styles["Normal"].font.name = "Aptos"
    document.styles["Normal"].font.size = Pt(11)
    document.add_heading(xml_safe_text(info.title), level=0)
    for line in _heading_lines(info) + NOTES:
        run = document.add_paragraph().add_run(xml_safe_text(line.replace("`", "")))
        run.font.size = Pt(9)
        run.font.color.rgb = grey
    document.add_heading("Gaps and joins", level=1)
    events = gaps_and_joins(segments, info.duration, info.joins) or ["None found"]
    for event in events:
        document.add_paragraph(xml_safe_text(event), style="List Bullet")
    document.add_heading("Transcript", level=1)
    for paragraph in transcript_paragraphs(segments, info.known_terms):
        block = document.add_paragraph()
        stamp = block.add_run(f"[{clock(paragraph['start'])}] ")
        stamp.font.size = Pt(9)
        stamp.font.color.rgb = grey
        if paragraph.get("speaker"):
            block.add_run(f"{paragraph['speaker']}: ").bold = True
        block.add_run(xml_safe_text(paragraph["text"]))
    document.add_paragraph("END OF TRANSCRIPT")
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(path))


# --- the pipeline ---------------------------------------------------------------

@dataclass
class RecordingJob:
    sources: list[Path]
    title: str
    output_dir: Path
    work_dir: Path
    model_name: str
    model_cache: Path
    date_recorded: str = ""
    names: list[str] = field(default_factory=list)
    hotword_tokens: int = 96
    speakers: dict[str, int] = field(default_factory=dict)  # num_speakers / min_speakers / max_speakers
    whisperx_python: Path | None = None
    hf_token: str | None = None
    write_markdown: bool = True
    write_docx: bool = True
    bundle_zip: bool = True
    also_include: list[Path] = field(default_factory=list)
    reuse: bool = True
    allow_cpu: bool = False


@dataclass
class RecordingResult:
    files: list[Path]
    notes: list[str]
    speakers_ok: bool
    speaker_note: str
    names_used: int
    names_total: int


def safe_stem(text: str) -> str:
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", text)
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    return stem[:120].rstrip(" .") or "Recording"


def speaker_cache_name(speakers: dict[str, int], aligned: bool) -> str:
    parts = [f"{key.split('_')[0]}{value}" for key, value in sorted(speakers.items()) if value]
    return f"speakers-{'-'.join(parts) or 'auto'}-{'aligned' if aligned else 'whisper'}.json"


def run_recording(
    job: RecordingJob,
    progress: ProgressCallback,
    cancel_requested: Callable[[], bool],
    log: Callable[[str], None] = print,
) -> RecordingResult:
    from lecture_to_docx import TRANSCRIPTION_SETTINGS_VERSION, prepare_whisper_model, transcribe, write_transcript_files
    from names_list import fit_names, hotword_text, whisper_token_counter
    from whisperx_bridge import WhisperXStepError, carry_word_confidence, run_whisperx_step

    job.work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Joined audio (kept until the next run replaces it, so later steps can retry).
    audio = job.work_dir / "recording.wav"
    joins_file = job.work_dir / "recording-joins.json"
    if job.reuse and audio.is_file() and joins_file.is_file():
        saved = json.loads(joins_file.read_text(encoding="utf-8"))
        duration, joins = float(saved["duration"]), saved["joins"]
        log(f"Reusing the joined audio ({clock(duration)})")
    else:
        progress("audio", 0, 0, "Extracting the audio…")
        audio, duration, joins = extract_audio(job.sources, audio, progress)
        joins_file.write_text(json.dumps({"duration": duration, "joins": joins}), encoding="utf-8")
        log(f"Joined {len(job.sources)} file(s): {clock(duration)} of audio")

    # 2. Transcription, with the names that fit.
    progress("model", 0, 0, f"Preparing the Whisper {job.model_name} speech model…")
    model_dir = prepare_whisper_model(job.model_name, job.model_cache, progress)
    counter, _exact = whisper_token_counter(model_dir)
    names_used = fit_names(job.names, counter, job.hotword_tokens)
    hotwords = hotword_text(names_used)
    if job.names:
        log(f"Names to listen for: the first {len(names_used)} of {len(job.names)} fit")
    key = hashlib.sha256(
        f"{TRANSCRIPTION_SETTINGS_VERSION}|recording|{job.hotword_tokens}|{hotwords}".encode("utf-8")
    ).hexdigest()[:12]
    transcript_dir = job.work_dir / f"transcript-{job.model_name}-{key}"
    transcript_json = transcript_dir / "transcript.json"
    if job.reuse and transcript_json.is_file():
        segments = json.loads(transcript_json.read_text(encoding="utf-8"))
        log(f"Reusing the saved transcription ({len(segments)} segments)")
    else:
        progress("transcribe", 0, 0, "Transcribing…")
        segments, device = transcribe(
            audio, job.work_dir, job.model_name, model_cache=job.model_cache,
            progress_callback=progress, hotwords=hotwords, initial_prompt=CONVERSATION_PROMPT,
            allow_cpu_fallback=False, hotword_tokens=job.hotword_tokens,
            device_preference="cpu" if job.allow_cpu else "auto",
        )
        write_transcript_files(segments, transcript_dir)
        log(f"Transcribed {len(segments)} speech segments on the {device.upper()}")

    # 3. Word timing and 4. speakers, each saved and retried on its own.
    final = segments
    timeout = max(7200.0, duration * 3)
    speakers_ok = False
    if not job.whisperx_python:
        speaker_note = "speakers not labelled (WhisperX is not set up; see Settings)"
    else:
        aligned_file = transcript_dir / "aligned.json"
        aligned = None
        if job.reuse and aligned_file.is_file():
            aligned = json.loads(aligned_file.read_text(encoding="utf-8"))
        else:
            try:
                aligned = run_whisperx_step(
                    "align", audio, segments, transcript_dir, job.whisperx_python,
                    progress, cancel_requested=cancel_requested, timeout_seconds=timeout,
                )
                aligned = carry_word_confidence(segments, aligned)
                aligned_file.write_text(json.dumps(aligned, ensure_ascii=False), encoding="utf-8")
            except WhisperXStepError as exc:
                log(f"Word alignment did not finish; using Whisper's own timing: {exc}")
        base = aligned or segments
        final = base
        if not job.hf_token:
            speaker_note = "speakers not labelled (speaker labels need a Hugging Face token in Settings)"
        else:
            speakers_file = transcript_dir / speaker_cache_name(job.speakers, aligned is not None)
            labelled = None
            if job.reuse and speakers_file.is_file():
                labelled = json.loads(speakers_file.read_text(encoding="utf-8"))
                log("Reusing the saved speaker labels")
            else:
                try:
                    labelled = run_whisperx_step(
                        "speakers", audio, base, transcript_dir, job.whisperx_python, progress,
                        hf_token=job.hf_token, speakers=job.speakers,
                        cancel_requested=cancel_requested, timeout_seconds=timeout,
                    )
                except WhisperXStepError as exc:
                    log(f"The speaker step did not finish: {exc}")
            if labelled and any(segment.get("speaker") for segment in labelled):
                # Only a result that really has speakers is saved as one.
                if not speakers_file.is_file():
                    speakers_file.write_text(json.dumps(labelled, ensure_ascii=False), encoding="utf-8")
                final = labelled
                speakers_ok = True
                count = len({segment.get("speaker") for segment in labelled if segment.get("speaker")})
                speaker_note = f"{count} speakers detected"
            else:
                speaker_note = "speakers not labelled: the speaker step did not finish (Try the speakers again)"

    # 5. The transcript, named after the title alone.
    stem = safe_stem(job.title)
    info = TranscriptInfo(
        title=job.title, sources=[Path(s).name for s in job.sources], duration=duration, joins=joins,
        model_name=job.model_name, speaker_note=speaker_note, date_recorded=job.date_recorded,
        known_terms={word.casefold() for name in job.names for word in re.findall(r"[\w’'\-]+", name)},
    )
    outputs: list[Path] = []
    notes: list[str] = []
    if job.write_markdown:
        markdown = job.output_dir / f"{stem}.md"
        summary = write_transcript_markdown(markdown, info, final)
        outputs.append(markdown)
        notes.append(
            f"Transcript: {summary['paragraphs']} paragraphs, about {summary['words']:,} words, "
            f"{summary['uncertain']} doubtful word(s) marked, {summary['events']} gap/join note(s)."
        )
    if job.write_docx:
        document = job.output_dir / f"{stem}.docx"
        write_transcript_docx(document, info, final)
        outputs.append(document)
    notes.append(speaker_note[0].upper() + speaker_note[1:] + ".")
    if job.names:
        notes.append(f"Names to listen for: the first {len(names_used)} of {len(job.names)} were used.")
    if job.bundle_zip and outputs:
        bundle = job.output_dir / f"{stem}.zip"
        missing = [path for path in job.also_include if not Path(path).is_file()]
        for path in missing:
            log(f"Not included (file not found): {path}")
        partial = bundle.with_name(f".{bundle.stem}.partial.zip")
        with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            used: set[str] = set()
            for path in outputs + [Path(p) for p in job.also_include if Path(p).is_file()]:
                name = path.name
                counter_suffix = 2
                while name.casefold() in used:
                    name = f"{path.stem} ({counter_suffix}){path.suffix}"
                    counter_suffix += 1
                used.add(name.casefold())
                archive.write(path, name)  # also-included files are copied exactly as they are
        shutil.move(str(partial), str(bundle))
        for path in outputs:
            path.unlink(missing_ok=True)
        outputs = [bundle]
    for path in outputs:
        log(f"Created {path}")
    return RecordingResult(outputs, notes, speakers_ok, speaker_note, len(names_used), len(job.names))
