"""Optional bridge to a separately installed WhisperX environment.

WhisperX is deliberately not bundled because PyTorch and diarization models
would make the normal installer extremely large.  Users can point LectureWeave+
at a Python executable where WhisperX is installed.  Alignment remains local;
anonymous speaker labels are added when that environment also has an accepted
pyannote model and ``HF_TOKEN`` is set.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Callable


ProgressCallback = Callable[[str, int, int, str], None]


def default_whisperx_python() -> Path:
    app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return app_data / "LectureWeavePlus" / "whisperx-env" / "Scripts" / "python.exe"


def inspect_whisperx_environment(python_executable: Path) -> dict[str, Any]:
    """Return versions and GPU readiness without exposing environment secrets."""
    if not python_executable.is_file():
        return {"ready": False, "reason": "Python environment not found"}
    probe = r'''
import json, os, shutil
try:
    import torch, whisperx
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        try:
            import imageio_ffmpeg
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg = ""
    result = {
        "ready": bool(ffmpeg),
        "torch": torch.__version__,
        "cuda_build": torch.version.cuda,
        "cuda_available": bool(torch.cuda.is_available()),
        "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else "",
        "ffmpeg": ffmpeg,
        "reason": "" if ffmpeg else "FFmpeg is missing; choose Install / repair",
    }
except Exception as exc:
    result = {"ready": False, "reason": f"{type(exc).__name__}: {exc}"}
print(json.dumps(result))
'''
    try:
        result = subprocess.run(
            [str(python_executable), "-c", probe],
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if result.returncode == 0 and lines:
            return json.loads(lines[-1])
        detail = (result.stderr or result.stdout or "WhisperX check failed").strip()
        return {"ready": False, "reason": detail[-500:]}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        return {"ready": False, "reason": str(exc)}

HELPER_SOURCE = r'''
import json, os, sys
from pathlib import Path
import torch
import whisperx
try:
    from whisperx.diarize import DiarizationPipeline
except ImportError:
    DiarizationPipeline = whisperx.DiarizationPipeline

request_path, output_path = map(Path, sys.argv[1:3])
request = json.loads(request_path.read_text(encoding="utf-8"))
device = "cuda" if torch.cuda.is_available() else "cpu"
audio = whisperx.load_audio(request["video"])
align_model, metadata = whisperx.load_align_model(language_code="en", device=device)
aligned = whisperx.align(
    request["segments"], align_model, metadata, audio, device,
    return_char_alignments=False,
)
token = os.environ.get("HF_TOKEN", "").strip()
if token:
    # Speaker labels are optional: a failure here must not discard the word
    # alignment that has already finished.
    try:
        try:
            diarizer = DiarizationPipeline(token=token, device=device)
        except OSError:
            # On some Windows set-ups the Hugging Face cache stores files as
            # links that cannot be opened ("Invalid argument"). Download real
            # copies into a plain folder and load the pipeline from there.
            from huggingface_hub import snapshot_download
            local = Path(os.environ.get("HF_HOME", ".")) / "local" / "speaker-diarization-community-1"
            snapshot_download(
                "pyannote/speaker-diarization-community-1", local_dir=str(local), token=token
            )
            diarizer = DiarizationPipeline(model_name=str(local), token=token, device=device)
        turns = diarizer(audio)
        aligned = whisperx.assign_word_speakers(turns, aligned)
    except Exception as exc:
        print(f"LECTUREWEAVE_SPEAKERS_SKIPPED: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
output_path.write_text(
    json.dumps(aligned.get("segments", []), ensure_ascii=False), encoding="utf-8"
)
'''


def whisperx_environment_ready(python_executable: Path) -> bool:
    return bool(inspect_whisperx_environment(python_executable).get("ready"))


def whisperx_ffmpeg_path(python_executable: Path) -> Path | None:
    """Locate imageio-ffmpeg inside the external environment without importing it here."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return Path(system_ffmpeg)
    try:
        result = subprocess.run(
            [
                str(python_executable),
                "-c",
                "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        candidate = Path(result.stdout.strip())
        return candidate if result.returncode == 0 and candidate.is_file() else None
    except (OSError, subprocess.SubprocessError):
        return None


def prepare_whisperx_environment(
    python_executable: Path, work_dir: Path, environment: dict[str, str]
) -> None:
    """Expose a private FFmpeg binary under the command name WhisperX expects."""
    ffmpeg = whisperx_ffmpeg_path(python_executable)
    if not ffmpeg:
        raise RuntimeError(
            "WhisperX requires FFmpeg. Use Install / repair in LectureWeave+ and retry."
        )
    alias_dir = work_dir / "whisperx-bin"
    alias_dir.mkdir(parents=True, exist_ok=True)
    alias = alias_dir / "ffmpeg.exe"
    if not alias.is_file() or alias.stat().st_size != ffmpeg.stat().st_size:
        if alias.exists():
            alias.unlink()
        try:
            os.link(ffmpeg, alias)
        except OSError:
            shutil.copy2(ffmpeg, alias)
    environment["PATH"] = str(alias_dir) + os.pathsep + environment.get("PATH", "")


def enhance_with_whisperx(
    video_path: Path,
    segments: list[dict[str, Any]],
    work_dir: Path,
    python_executable: Path,
    progress_callback: ProgressCallback | None = None,
    hf_token: str | None = None,
) -> list[dict[str, Any]]:
    """Force-align existing text and optionally assign anonymous speakers."""
    helper = work_dir / "whisperx_helper.py"
    request = work_dir / "whisperx_request.json"
    output = work_dir / "whisperx_aligned.json"
    helper.write_text(HELPER_SOURCE, encoding="utf-8")
    request.write_text(
        json.dumps({
            "video": str(video_path),
            "segments": [
                {"start": item["start"], "end": item["end"], "text": item["text"]}
                for item in segments
            ],
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    if progress_callback:
        detail = "Aligning words with WhisperX"
        if hf_token:
            detail += " and detecting anonymous speakers"
        progress_callback("whisperx", 0, 0, detail + "…")
    child_environment = os.environ.copy()
    prepare_whisperx_environment(python_executable, work_dir, child_environment)
    # Keep WhisperX/pyannote downloads in a private cache: a damaged shared
    # Hugging Face cache (for example a broken Windows link) made the speaker
    # model fail to open with "Invalid argument".
    child_environment["HF_HOME"] = str(default_whisperx_python().parent.parent.parent / "hf-cache")
    child_environment.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    if hf_token:
        child_environment["HF_TOKEN"] = hf_token
    else:
        child_environment.pop("HF_TOKEN", None)
    result = subprocess.run(
        [str(python_executable), str(helper), str(request), str(output)],
        capture_output=True,
        text=True,
        timeout=7200,
        env=child_environment,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode != 0 or not output.is_file():
        detail = (result.stderr or result.stdout or "Unknown WhisperX error").strip()
        raise RuntimeError(f"Optional WhisperX alignment failed: {detail[-1200:]}")
    aligned = json.loads(output.read_text(encoding="utf-8"))
    skipped = [
        line.split(":", 1)[1].strip()
        for line in (result.stderr or "").splitlines()
        if line.startswith("LECTUREWEAVE_SPEAKERS_SKIPPED:")
    ]
    if skipped:
        print(
            "Speaker labels were skipped; word alignment was kept: " + skipped[-1][-400:],
            file=sys.stderr,
            flush=True,
        )
    if progress_callback:
        progress_callback(
            "whisperx", 1, 1,
            "WhisperX word alignment complete" + (" (speaker labels skipped)." if skipped else "."),
        )
    return aligned



# --- Step-by-step WhisperX for Recording mode ---------------------------------
#
# Alignment and speaker detection run as separate steps so each can be cached
# and retried on its own: a new number of people, or a failed speaker step,
# redoes only the speakers. Progress lines come back on stdout, Cancel stops
# the child process, and the time limit scales with the recording's length.

STEP_HELPER_SOURCE = r'''
import json, os, sys
from pathlib import Path

def say(kind, value):
    print(f"LW_{kind} {value}", flush=True)

request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
output_path = Path(sys.argv[2])
say("STAGE", "Loading WhisperX")
import torch
import whisperx
device = "cuda" if torch.cuda.is_available() else "cpu"
say("DEVICE", device)
audio = whisperx.load_audio(request["audio"])

if request["mode"] == "align":
    say("STAGE", "Aligning words")
    model, metadata = whisperx.load_align_model(language_code="en", device=device)
    result = whisperx.align(
        request["segments"], model, metadata, audio, device,
        return_char_alignments=False,
    )
    segments = result.get("segments", [])
else:
    try:
        from whisperx.diarize import DiarizationPipeline
    except ImportError:
        DiarizationPipeline = whisperx.DiarizationPipeline
    token = os.environ.get("HF_TOKEN", "").strip()
    say("STAGE", "Loading the speaker model")
    try:
        diarizer = DiarizationPipeline(token=token, device=device)
    except OSError:
        # Some Windows set-ups store cached files as links that cannot be
        # opened ("Invalid argument"): load real copies from a plain folder.
        from huggingface_hub import snapshot_download
        local = Path(os.environ.get("HF_HOME", ".")) / "local" / "speaker-diarization-community-1"
        snapshot_download("pyannote/speaker-diarization-community-1", local_dir=str(local), token=token)
        diarizer = DiarizationPipeline(model_name=str(local), token=token, device=device)
    say("STAGE", "Telling voices apart")
    options = {key: value for key, value in (request.get("speakers") or {}).items() if value}
    def progress(percent):
        say("PROGRESS", float(percent))
    try:
        turns = diarizer(audio, progress_callback=progress, **options)
    except TypeError:
        turns = diarizer(audio, **options)
    if isinstance(turns, tuple):
        turns = turns[0]
    result = whisperx.assign_word_speakers(turns, {"segments": request["segments"]})
    segments = result.get("segments", [])
output_path.write_text(json.dumps(segments, ensure_ascii=False), encoding="utf-8")
say("DONE", len(segments))
'''


class WhisperXStepError(RuntimeError):
    """A WhisperX step failed; the message is meant for the person."""


def run_whisperx_step(
    mode: str,
    audio_path: Path,
    segments: list[dict[str, Any]],
    work_dir: Path,
    python_executable: Path,
    progress_callback: ProgressCallback | None = None,
    hf_token: str | None = None,
    speakers: dict[str, int] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
    timeout_seconds: float = 7200.0,
    helper_source: str = STEP_HELPER_SOURCE,
) -> list[dict[str, Any]]:
    """Run one WhisperX step ('align' or 'speakers') in the WhisperX environment."""
    import time

    if mode not in {"align", "speakers"}:
        raise ValueError(mode)
    work_dir.mkdir(parents=True, exist_ok=True)
    helper = work_dir / "whisperx_step.py"
    request = work_dir / f"whisperx_{mode}_request.json"
    output = work_dir / f"whisperx_{mode}_output.json"
    output.unlink(missing_ok=True)
    helper.write_text(helper_source, encoding="utf-8")
    payload_segments = (
        [{"start": s["start"], "end": s["end"], "text": s["text"]} for s in segments]
        if mode == "align" else segments
    )
    request.write_text(
        json.dumps(
            {"mode": mode, "audio": str(audio_path), "segments": payload_segments,
             "speakers": speakers or {}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    environment = os.environ.copy()
    prepare_whisperx_environment(python_executable, work_dir, environment)
    environment["HF_HOME"] = str(default_whisperx_python().parent.parent.parent / "hf-cache")
    environment.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    environment["PYTHONUNBUFFERED"] = "1"
    if hf_token and mode == "speakers":
        environment["HF_TOKEN"] = hf_token
    else:
        environment.pop("HF_TOKEN", None)
    label = "Aligning words with WhisperX" if mode == "align" else "Working out who is speaking"
    if progress_callback:
        progress_callback("whisperx", 0, 0, f"{label}…")
    stderr_path = work_dir / f"whisperx_{mode}_stderr.txt"
    with stderr_path.open("w", encoding="utf-8", errors="replace") as stderr_file:
        process = subprocess.Popen(
            [str(python_executable), str(helper), str(request), str(output)],
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            text=True,
            env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        lines: list[str] = []
        reader = threading.Thread(
            target=lambda: [lines.append(line.strip()) for line in process.stdout],  # type: ignore[union-attr]
            daemon=True,
        )
        reader.start()
        started = time.monotonic()
        handled = 0
        try:
            while process.poll() is None:
                time.sleep(0.25)
                if cancel_requested and cancel_requested():
                    raise WhisperXCancelled()
                if time.monotonic() - started > timeout_seconds:
                    raise WhisperXStepError(
                        f"WhisperX stopped after {int(timeout_seconds // 60)} minutes without finishing."
                    )
                while handled < len(lines):
                    line = lines[handled]
                    handled += 1
                    if line.startswith("LW_PROGRESS ") and progress_callback:
                        try:
                            percent = float(line.split(" ", 1)[1])
                        except ValueError:
                            continue
                        progress_callback(
                            "whisperx", int(percent * 10), 1000, f"{label} — {percent:.0f}%"
                        )
                    elif line.startswith("LW_STAGE ") and progress_callback:
                        progress_callback("whisperx", 0, 0, line.split(" ", 1)[1] + "…")
                    elif line.startswith("LW_DEVICE "):
                        print(f"WhisperX {mode} is using the {line.split(' ', 1)[1].upper()}", flush=True)
        except BaseException:
            process.kill()
            process.wait()
            raise
        reader.join(timeout=2)
    if process.returncode != 0 or not output.is_file():
        detail = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
        raise WhisperXStepError(f"WhisperX {mode} step failed: {detail[-1200:] or 'no details'}")
    if progress_callback:
        progress_callback("whisperx", 1, 1, f"{label} — done.")
    return json.loads(output.read_text(encoding="utf-8"))


class WhisperXCancelled(RuntimeError):
    pass


def _norm(word: str) -> str:
    return re.sub(r"[^\w']", "", str(word).casefold())


def carry_word_confidence(
    original: list[dict[str, Any]], aligned: list[dict[str, Any]], search_ahead: int = 40
) -> list[dict[str, Any]]:
    """Copy Whisper's per-word confidence onto WhisperX's realigned words.

    WhisperX rebuilds the words with a 'score' that measures how well the
    timing fitted, not whether the word is right. The doubt marks need
    Whisper's own 'probability', so match the words up in order and copy it
    across. Words that cannot be matched get no probability (and no mark).
    """
    source = [
        (_norm(word.get("word", "")), word.get("probability"))
        for segment in original
        for word in segment.get("words") or []
    ]
    position = 0
    for segment in aligned:
        for word in segment.get("words") or []:
            key = _norm(word.get("word", ""))
            word.pop("probability", None)
            if not key:
                continue
            for offset in range(position, min(len(source), position + search_ahead)):
                if source[offset][0] == key:
                    if source[offset][1] is not None:
                        word["probability"] = float(source[offset][1])
                    position = offset + 1
                    break
    return aligned
