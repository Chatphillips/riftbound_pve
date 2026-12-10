"""Optional speech-to-text through OpenAI's transcription API.

The browser's built-in recogniser knows nothing about Riftbound, so card
names come out mangled. OpenAI's models accept a *prompt* that biases what
they hear; we give them the names in the player's deck, the battlefields in
play and the game's own vocabulary, which makes "Wielder of Water" land as
written instead of "wheeled her of water".

Enabled by setting ``OPENAI_API_KEY`` (and optionally ``RIFTBOUND_STT_MODEL``,
default ``gpt-4o-mini-transcribe``; ``whisper-1`` also works). Nothing here
runs unless the key is present; the browser falls back to its own recogniser.
"""
from __future__ import annotations

import os
from typing import Iterable, Optional

import httpx

API_URL = os.environ.get("RIFTBOUND_STT_URL", "https://api.openai.com/v1/audio/transcriptions")
DEFAULT_MODEL = "gpt-4o-mini-transcribe"

GAME_WORDS = [
    "Riftbound", "play", "cast", "move", "attack", "recall", "activate", "hide", "facedown", "end turn", "pass",
    "yes", "no", "keep", "mulligan", "accelerate", "buff", "stun", "exhaust", "ready", "might", "rune", "runes",
    "channel", "energy", "power", "base", "battlefield", "legend", "champion", "showdown", "conquer", "hold",
    "score", "help", "repeat", "cancel", "token", "recruit", "Fury", "Calm", "Mind", "Body", "Chaos", "Order",
]


def api_key() -> Optional[str]:
    return os.environ.get("OPENAI_API_KEY") or None


def model_name() -> str:
    return os.environ.get("RIFTBOUND_STT_MODEL", DEFAULT_MODEL)


def available() -> bool:
    return api_key() is not None


def build_prompt(names: Iterable[str], extra: Iterable[str] = (), max_chars: int | None = None) -> str:
    """The vocabulary hint sent with every clip. whisper-1 only reads the last
    ~224 tokens of it, so for that model the card names go last and the list
    is kept short."""
    seen: list[str] = []
    for n in list(extra) + list(names):
        n = (n or "").strip()
        if n and n not in seen:
            seen.append(n)
    if max_chars is None:
        max_chars = 800 if model_name().startswith("whisper") else 6000
    text = "Riftbound card game commands. Card names: " + ", ".join(seen) + "."
    if len(text) > max_chars:
        # keep the tail (card names) and cut the front
        text = text[-max_chars:]
    return text


class TranscriptionError(RuntimeError):
    pass


def transcribe(audio: bytes, filename: str, prompt: str = "", language: str = "en",
               timeout: float = 30.0, client: httpx.Client | None = None) -> str:
    """Send one audio clip (webm/ogg/mp4/wav, a few seconds) and get its text."""
    key = api_key()
    if not key:
        raise TranscriptionError("OPENAI_API_KEY is not set")
    if not audio or len(audio) < 100:
        return ""
    ctype = {
        "webm": "audio/webm", "ogg": "audio/ogg", "mp4": "audio/mp4", "m4a": "audio/mp4",
        "wav": "audio/wav", "mp3": "audio/mpeg",
    }.get(filename.rsplit(".", 1)[-1].lower(), "application/octet-stream")
    data = {"model": model_name(), "language": language, "response_format": "json", "temperature": "0"}
    if prompt:
        data["prompt"] = prompt
    own = client is None
    client = client or httpx.Client(timeout=timeout)
    try:
        r = client.post(API_URL, headers={"Authorization": f"Bearer {key}"},
                        data=data, files={"file": (filename, audio, ctype)})
    except httpx.HTTPError as exc:
        raise TranscriptionError(f"speech service unreachable: {exc}") from exc
    finally:
        if own:
            client.close()
    if r.status_code != 200:
        detail = r.text[:300]
        try:
            detail = r.json().get("error", {}).get("message", detail)
        except Exception:
            pass
        raise TranscriptionError(f"speech service error {r.status_code}: {detail}")
    return (r.json().get("text") or "").strip()
