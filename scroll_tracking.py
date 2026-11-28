"""Follow a lecturer scrolling through a PDF.

Slide detection waits for the screen to settle, so a document scrolled
steadily while the lecturer talks becomes one long "slide" filed under
whichever page happened to be captured. For long stretches where the screen
keeps moving, this module samples a frame every few seconds, reads its text
and works out which page of a supplied PDF is on screen, then splits the
stretch at the page changes.

It is deliberately conservative: it only looks at long, moving stretches,
only trusts a frame whose words clearly belong to one page, and leaves a
stretch untouched unless it confidently sees two or more different pages.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Callable

import cv2
import numpy as np

from common_words import COMMON_WORDS

MIN_SPAN_SECONDS = 20.0
SAMPLE_SECONDS = 3.0
MOTION_THRESHOLD = 4.0       # mean absolute grey-level change between samples
MOVING_FRACTION = 0.5        # share of sample pairs that must show motion
MIN_WORDS = 5                # content words a frame needs before it is matched
MIN_SHARE = 0.6              # share of those words that must be on the best page
MIN_MARGIN = 0.15            # lead over the runner-up page

ProgressCallback = Callable[[str, int, int, str], None]


def content_words(text: str) -> set[str]:
    return {
        word for word in re.findall(r"[a-z][a-z'’\-]{3,}", text.casefold())
        if word not in COMMON_WORDS
    }


def best_page(text: str, page_words: list[tuple[Any, set[str]]]) -> Any | None:
    """The page whose text clearly contains the words read off a frame, or None."""
    words = content_words(text)
    if len(words) < MIN_WORDS or not page_words:
        return None
    scores = sorted(
        ((len(words & candidate) / len(words), index) for index, (_page, candidate) in enumerate(page_words)),
        reverse=True,
    )
    share, index = scores[0]
    runner_up = scores[1][0] if len(scores) > 1 else 0.0
    if share >= MIN_SHARE and share - runner_up >= MIN_MARGIN:
        return page_words[index][0]
    return None


def _small_grey(frame: np.ndarray) -> np.ndarray:
    grey = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return cv2.resize(grey, (160, 90), interpolation=cv2.INTER_AREA).astype(np.float32)


def split_scrolling_spans(
    video_path: Path,
    slides: list[dict[str, Any]],
    pages: list[Any],
    frames_dir: Path,
    progress_callback: ProgressCallback | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Return the slides with scrolled stretches split by page, and how many were split."""
    page_words = [(page, content_words(page.text)) for page in pages if content_words(page.text)]
    if not page_words:
        return slides, 0
    long_spans = [
        slide for slide in slides
        if float(slide["end"]) - float(slide["start"]) >= MIN_SPAN_SECONDS
    ]
    if not long_spans:
        return slides, 0

    from content_enrichment import _assign_page
    from rapidocr import RapidOCR

    engine = None
    capture = cv2.VideoCapture(str(video_path))
    frames_dir.mkdir(parents=True, exist_ok=True)
    result: list[dict[str, Any]] = []
    split_count = 0
    next_canonical = max(int(slide.get("canonical_index", slide.get("index", 0))) for slide in slides) + 1
    try:
        for position, slide in enumerate(slides):
            start, end = float(slide["start"]), float(slide["end"])
            if end - start < MIN_SPAN_SECONDS:
                result.append(slide)
                continue
            if progress_callback:
                progress_callback(
                    "scroll", position, len(slides),
                    f"Checking for document scrolling — {position + 1} of {len(slides)}",
                )
            times = list(np.arange(start + 1.0, end - 0.5, SAMPLE_SECONDS))
            frames = []
            for moment in times:
                capture.set(cv2.CAP_PROP_POS_MSEC, moment * 1000)
                ok, frame = capture.read()
                if ok:
                    frames.append((float(moment), frame))
            if len(frames) < 4:
                result.append(slide)
                continue
            greys = [_small_grey(frame) for _moment, frame in frames]
            moving = [
                float(np.mean(np.abs(after - before))) >= MOTION_THRESHOLD
                for before, after in zip(greys, greys[1:])
            ]
            if sum(moving) < MOVING_FRACTION * len(moving):
                result.append(slide)
                continue

            if engine is None:
                engine = RapidOCR()
            labels: list[tuple[float, Any, np.ndarray]] = []
            for moment, frame in frames:
                text = "\n".join(engine(frame).txts or ())
                page = best_page(text, page_words)
                if page is not None:
                    labels.append((moment, page, frame))
            distinct = {(getattr(page, "deck", "A"), page.number) for _m, page, _f in labels}
            if len(distinct) < 2:
                result.append(slide)
                continue

            # Group consecutive samples showing the same page; cut halfway between groups.
            groups: list[list[tuple[float, Any, np.ndarray]]] = []
            for item in labels:
                if groups and groups[-1][-1][1] is item[1]:
                    groups[-1].append(item)
                else:
                    groups.append([item])
            split_count += 1
            for index, group in enumerate(groups):
                piece_start = start if index == 0 else (groups[index - 1][-1][0] + group[0][0]) / 2
                piece_end = end if index == len(groups) - 1 else (group[-1][0] + groups[index + 1][0][0]) / 2
                moment, page, frame = group[len(group) // 2]
                image = frames_dir / f"scroll_{position:03d}_{index:02d}_{int(moment * 1000):08d}.jpg"
                cv2.imwrite(str(image), frame)
                piece = dict(slide)
                piece.update({
                    "start": piece_start,
                    "end": piece_end,
                    "alignment_start": slide.get("alignment_start", start) if index == 0 else piece_start,
                    "capture_time": moment,
                    "image": str(image),
                    "canonical_index": next_canonical,
                    "segments": [],
                    "comments": [],
                    "scrolled": True,
                })
                next_canonical += 1
                _assign_page(piece, page, "supplied slide pack (document scrolling)", "medium")
                result.append(piece)
    finally:
        capture.release()
    # Join neighbouring scrolled pieces that show the same page.
    merged: list[dict[str, Any]] = []
    for slide in result:
        previous = merged[-1] if merged else None
        if (
            previous is not None
            and previous.get("scrolled")
            and slide.get("scrolled")
            and previous.get("deck_label") == slide.get("deck_label")
            and previous.get("deck_slide_number") == slide.get("deck_slide_number")
        ):
            previous["end"] = slide["end"]
            continue
        merged.append(slide)
    result = merged
    for number, slide in enumerate(result, 1):
        slide["index"] = number
    return result, split_count
