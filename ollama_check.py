"""Find out whether Ollama is holding graphics memory, and free it on request.

Another app on the same PC (Codex Bridge) runs an AI model through Ollama,
which keeps roughly 10 of the 12 GB of graphics memory for some time after
its last question. When transcription cannot get the graphics card, this
names the model so the person can choose to unload it. Nothing is ever
unloaded without asking, because someone may be using it.
"""

from __future__ import annotations

import json
import urllib.request

OLLAMA = "http://127.0.0.1:11434"


def loaded_models(timeout: float = 1.5) -> list[dict]:
    """Models Ollama has loaded: [{'name': ..., 'vram_gb': ...}], or [] if none or no Ollama."""
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/ps", timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception:
        return []
    models = []
    for model in data.get("models") or []:
        name = str(model.get("name") or model.get("model") or "").strip()
        if name:
            models.append({"name": name, "vram_gb": round(float(model.get("size_vram") or 0) / 1e9, 1)})
    return models


def unload(name: str, timeout: float = 15.0) -> bool:
    """Ask Ollama to unload one model now (keep_alive 0). Returns True on success."""
    body = json.dumps({"model": name, "keep_alive": 0}).encode("utf-8")
    request = urllib.request.Request(
        f"{OLLAMA}/api/generate", data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read()
        return True
    except Exception:
        return False
