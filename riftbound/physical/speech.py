"""Natural-sounding narration: text -> speech through OpenAI's TTS, plus the
text clean-up that makes any voice (OpenAI or the browser's) sound less robotic.

Enabled by the same ``OPENAI_API_KEY`` as transcription.  ``RIFTBOUND_TTS=0``
turns it off; ``RIFTBOUND_TTS_MODEL`` (default ``gpt-4o-mini-tts``) and
``RIFTBOUND_TTS_VOICE`` (default ``ash``) pick the model and voice.  Clips are
cached in memory, so repeated lines ("Your turn.") cost nothing.
"""
from __future__ import annotations

import os
import re
import threading
from collections import OrderedDict
from typing import Optional

import httpx

TTS_URL = os.environ.get("RIFTBOUND_TTS_URL", "https://api.openai.com/v1/audio/speech")
DEFAULT_MODEL = "gpt-4o-mini-tts"
DEFAULT_VOICE = "ash"
VOICES = ["alloy", "ash", "ballad", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer", "verse"]
INSTRUCTIONS = ("You are the announcer at a tabletop card game. Speak briskly and clearly, warm but matter-of-fact, "
                "like a friendly judge calling the game. Card names are proper nouns: say them plainly. "
                "Questions sound like real questions. No drama, no exclamations.")


class SpeechError(RuntimeError):
    pass


def api_key() -> Optional[str]:
    return os.environ.get("OPENAI_API_KEY") or None


def model_name() -> str:
    return os.environ.get("RIFTBOUND_TTS_MODEL", DEFAULT_MODEL)


def voice_name() -> str:
    v = os.environ.get("RIFTBOUND_TTS_VOICE", DEFAULT_VOICE).strip().lower()
    return v if v in VOICES else DEFAULT_VOICE


def available() -> bool:
    return bool(api_key()) and os.environ.get("RIFTBOUND_TTS", "1") not in ("0", "false", "no", "off")


# ----------------------------------------------------------------------------- text clean-up
_SYMBOLS = [
    (re.compile(r"\[E\]"), "exhaust"), (re.compile(r"\[M\]"), "might"), (re.compile(r"\[N\]"), "N"),
    (re.compile(r"\[R\]"), "fury power"), (re.compile(r"\[G\]"), "calm power"), (re.compile(r"\[B\]"), "mind power"),
    (re.compile(r"\[O\]"), "body power"), (re.compile(r"\[P\]"), "chaos power"), (re.compile(r"\[Y\]"), "order power"),
    (re.compile(r"\[A\]"), "any power"), (re.compile(r"\[(\d+)\]"), r"\1 energy"),
    (re.compile(r"\[(fury|calm|mind|body|chaos|order)\]", re.I), r"\1 power"), (re.compile(r"\[any\]", re.I), "any power"),
    (re.compile(r"\[([A-Za-z\- ]+)\]"), r"\1"),               # [Reaction], [Quick-Draw] ...
]
# "You draws" -> "You draw": the human is called "You" in the log lines
_VERBS = {"draws": "draw", "plays": "play", "moves": "move", "hides": "hide", "channels": "channel", "scores": "score",
          "gains": "gain", "holds": "hold", "takes": "take", "attacks": "attack", "conquers": "conquer", "wins": "win",
          "passes": "pass", "discards": "discard", "recycles": "recycle", "adjusts": "adjust", "has": "have",
          "is": "are", "loses": "lose", "puts": "put", "deals": "deal", "equips": "equip", "attaches": "attach",
          "controls": "control", "ends": "end", "declares": "declare", "reveals": "reveal", "pays": "pay",
          "exhausts": "exhaust", "readies": "ready", "chooses": "choose", "goes": "go", "keeps": "keep", "defends": "defend",
          "mulligans": "mulligan", "banishes": "banish", "kills": "kill", "buffs": "buff", "stuns": "stun", "mills": "mill",
          "returns": "return", "activates": "activate", "counters": "counter", "resolves": "resolve", "sets": "set"}
_VERB_RX = re.compile(r"\bYou (" + "|".join(sorted(_VERBS, key=len, reverse=True)) + r")\b")
_MANUAL_RX = re.compile(r"^(\w+) adjusts: (\w+) ?(\d*) ?(.*)$")


def humanize(text: str) -> str:
    """Make a log line or reply read like a sentence someone would say."""
    t = (text or "").strip()
    if not t:
        return ""
    t = re.sub(r"\s*\((?:AI|ai|CPU|manual|honor mode)\)", "", t)
    t = t.replace("…", "...").replace(" > ", ", then ")
    for rx, rep in _SYMBOLS:
        t = rx.sub(rep, t)
    t = _VERB_RX.sub(lambda m: "You " + _VERBS[m.group(1)], t)
    t = re.sub(r"\bYou's\b", "your", t)
    t = re.sub(r"\b(\w+)'s turn\b", lambda m: "your turn" if m.group(1).lower() == "you" else m.group(0), t)
    t = re.sub(r"\bbf\d+\b", "that battlefield", t)
    t = re.sub(r"\bHP\b", "health", t)
    t = re.sub(r"(\d+)/(\d+)", r"\1 of \2", t)
    t = re.sub(r"(\d+) (\w+)\(s\)", lambda m: f"{m.group(1)} {m.group(2)}{'' if m.group(1) == '1' else 's'}", t)
    t = re.sub(r"\s+", " ", t).strip()
    if t and t[-1] not in ".!?":
        t += "."
    return t


# ----------------------------------------------------------------------------- synthesis
_cache: "OrderedDict[tuple, bytes]" = OrderedDict()
_cache_lock = threading.Lock()
CACHE_SIZE = 300


def synthesize(text: str, client: httpx.Client | None = None, timeout: float = 30.0) -> bytes:
    """MP3 bytes for ``text``. Raises SpeechError when the service fails."""
    key = api_key()
    if not key:
        raise SpeechError("OPENAI_API_KEY is not set")
    spoken = humanize(text)[:1200]
    if not spoken:
        return b""
    model, voice = model_name(), voice_name()
    ck = (model, voice, spoken)
    with _cache_lock:
        hit = _cache.get(ck)
        if hit is not None:
            _cache.move_to_end(ck)
            return hit
    body: dict = {"model": model, "voice": voice, "input": spoken, "response_format": "mp3", "speed": 1.05}
    if model.startswith("gpt-4o"):
        body["instructions"] = INSTRUCTIONS
    own = client is None
    client = client or httpx.Client(timeout=timeout)
    try:
        r = client.post(TTS_URL, headers={"Authorization": f"Bearer {key}"}, json=body)
    except httpx.HTTPError as exc:
        raise SpeechError(f"speech service unreachable: {exc}") from exc
    finally:
        if own:
            client.close()
    if r.status_code != 200:
        detail = r.text[:200]
        try:
            detail = r.json().get("error", {}).get("message", detail)
        except ValueError:
            pass
        raise SpeechError(f"speech service error {r.status_code}: {detail}")
    audio = r.content
    with _cache_lock:
        _cache[ck] = audio
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)
    return audio
