"""Read a 'names to listen for' list and work out how many fit Whisper's hotwords.

Whisper takes names as "hotwords", but only a small, fixed number of tokens
(word pieces). The order in the file is the priority: the first names that
fit are used, the rest are not. The same function decides this for the
window's preview and for the transcription itself, so the count shown is the
count used.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Callable

STANDARD_TOKENS = 96
LARGER_TOKENS = 150

_DASH_DESCRIPTION = re.compile(r"\s+[–—-]\s+.*$")
_BRACKETS = re.compile(r"\s*[\(\[\{][^\)\]\}]*[\)\]\}]")
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")


def parse_names(text: str, markdown: bool) -> list[str]:
    """Names in priority order, without duplicates.

    Plain text: one name per line; blank lines and '#' comments are ignored.
    Markdown: only bullet lines count. Headings, descriptions after ' – ' and
    anything in brackets are dropped, so "- Ada Vale (also Ada) – a sailor"
    gives "Ada Vale".
    """
    names: list[str] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if markdown:
            if not _BULLET.match(line):
                continue
            line = _BULLET.sub("", line)
            line = re.sub(r"[*_`]+", "", line)
            line = _DASH_DESCRIPTION.sub("", line)
            line = _BRACKETS.sub("", line)
        else:
            line = line.split("#", 1)[0]
        name = re.sub(r"\s+", " ", line).strip(" ,;:.\u201c\u201d\"'")
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            names.append(name)
    return names


def load_names(path: Path | str | None) -> list[str]:
    if not path:
        return []
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    return parse_names(text, markdown=path.suffix.lower() in {".md", ".markdown"})


def fit_names(
    names: list[str], count_tokens: Callable[[str], int], budget: int = STANDARD_TOKENS
) -> list[str]:
    """The longest leading run of whole names whose hotword text fits the budget."""
    used: list[str] = []
    for name in names:
        candidate = ", ".join(used + [name])
        if count_tokens(" " + candidate) > budget:
            break
        used.append(name)
    return used


def hotword_text(names: list[str]) -> str:
    return ", ".join(names)


def whisper_token_counter(model_dir: Path | None) -> tuple[Callable[[str], int], bool]:
    """A token counter from the Whisper model's own tokenizer, if downloaded.

    Returns (counter, exact). Without the model files the count is estimated
    (about 3.2 characters per token for names), and exact is False.
    """
    if model_dir is not None:
        tokenizer_file = Path(model_dir) / "tokenizer.json"
        if tokenizer_file.is_file():
            try:
                from tokenizers import Tokenizer

                tokenizer = Tokenizer.from_file(str(tokenizer_file))
                return (lambda text: len(tokenizer.encode(text, add_special_tokens=False).ids)), True
            except Exception:
                pass
    return (lambda text: max(1, round(len(text) / 3.2))), False
