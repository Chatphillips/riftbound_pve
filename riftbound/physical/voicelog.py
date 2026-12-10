"""A log of everything the voice layer heard, and what it did with it.

Every spoken (or typed) command is appended as one JSON line to
``var/voice_log.jsonl`` (``RIFTBOUND_VAR_DIR`` moves it, e.g. onto a Railway
volume).  Reviewing it is how the vocabulary improves: the entries that ended in
"I didn't understand" or "Couldn't:" show which words people really use for
things like attaching gear.  The UI can add a note to an entry ("what I meant"),
stored as a separate ``note`` line that refers back to the entry.
"""
from __future__ import annotations

import json
import threading
import time
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .storage import VAR_DIR

LOG_PATH = VAR_DIR / "voice_log.jsonl"
_STOP = {"the", "a", "an", "to", "on", "my", "i", "it", "and", "of", "at", "in", "with", "that", "this", "is", "me"}


class VoiceLog:
    def __init__(self, path: Path | None = None, keep: int = 2000):
        self.path = Path(path) if path else LOG_PATH
        self._lock = threading.Lock()
        self._tail: deque[dict] = deque(maxlen=keep)
        self._loaded = False
        self._seq = 0

    # ------------------------------------------------------------------ writing
    def record(self, **entry: Any) -> dict:
        """Append one heard command. Returns the stored entry (with its id)."""
        with self._lock:
            self._load()
            now = time.time()
            self._seq += 1
            row = {"id": f"{int(now * 1000)}-{self._seq}", "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "kind": "heard", **entry}
            self._append(row)
            self._tail.append(row)
            return row

    def note(self, entry_id: str, meant: str = "", ok: Optional[bool] = None) -> dict:
        """Attach a human correction to an earlier entry."""
        with self._lock:
            self._load()
            row = {"id": f"{int(time.time() * 1000)}-n", "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "kind": "note", "ref": entry_id, "meant": (meant or "").strip()[:300], "ok": ok}
            self._append(row)
            self._tail.append(row)
            return row

    def clear(self) -> None:
        with self._lock:
            self._tail.clear()
            self._loaded = True
            if self.path.exists():
                self.path.unlink()

    def _append(self, row: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass    # a read-only filesystem must never break a game; the in-memory tail still works

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path.exists():
            return
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for line in lines[-self._tail.maxlen:]:
            try:
                self._tail.append(json.loads(line))
            except ValueError:
                continue

    # ------------------------------------------------------------------ reading
    def entries(self, limit: int = 200, game: Optional[str] = None, only_problems: bool = False) -> list[dict]:
        """Newest first, with notes folded into the entries they refer to."""
        with self._lock:
            self._load()
            rows = list(self._tail)
        notes: dict[str, dict] = {}
        for r in rows:
            if r.get("kind") == "note":
                notes[r.get("ref", "")] = r
        out = []
        for r in reversed(rows):
            if r.get("kind") != "heard":
                continue
            if game and r.get("game") != game:
                continue
            e = dict(r)
            e["result"] = _result_of(e)
            n = notes.get(e["id"])
            if n:
                e["meant"] = n.get("meant", "")
                e["ok"] = n.get("ok")
            if only_problems and e["result"] == "applied" and not e.get("meant"):
                continue
            out.append(e)
            if len(out) >= limit:
                break
        return out

    def summary(self, game: Optional[str] = None) -> dict:
        """Counts that point at what to improve: unknown commands, refused ones,
        the words that keep showing up in them, and how each ear performs."""
        rows = self.entries(limit=100000, game=game)
        by_result = Counter(e["result"] for e in rows)
        by_source = Counter(e.get("source", "?") for e in rows)
        bad_words: Counter[str] = Counter()
        bad_phrases: Counter[str] = Counter()
        for e in rows:
            if e["result"] in ("unknown", "refused"):
                text = (e.get("normalised") or e.get("heard") or "").strip()
                if text:
                    bad_phrases[text] += 1
                    for w in text.split():
                        if w not in _STOP and not w.isdigit():
                            bad_words[w] += 1
        corrected = [e for e in rows if e.get("meant")]
        return {
            "total": len(rows),
            "by_result": dict(by_result),
            "by_source": dict(by_source),
            "problem_words": bad_words.most_common(15),
            "problem_phrases": bad_phrases.most_common(10),
            "corrections": [{"heard": e.get("heard"), "meant": e["meant"]} for e in corrected[:20]],
            "path": str(self.path),
        }


def _result_of(e: dict) -> str:
    if e.get("applied"):
        return "applied"
    if e.get("errors"):
        return "refused"
    kind = e.get("plan")
    if kind == "ui":
        return "info"
    if e.get("choices"):
        return "ambiguous"
    if kind in ("answer", "manual"):
        return "confirm"
    return "unknown"


LOG = VoiceLog()
