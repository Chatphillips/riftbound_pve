"""Tiny JSON persistence for registered physical decks (var/decks/*.json).

Railway's filesystem is ephemeral unless you attach a volume; set
``RIFTBOUND_VAR_DIR`` to the volume mount path to keep decks between deploys.
The web UI also keeps a copy in the browser's localStorage so nothing is lost
if the server forgets.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from ..engine.decks import DeckList

VAR_DIR = Path(os.environ.get("RIFTBOUND_VAR_DIR", "var"))
DECK_DIR = VAR_DIR / "decks"


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or "deck"


def save_deck(deck: DeckList) -> str:
    DECK_DIR.mkdir(parents=True, exist_ok=True)
    slug = _slug(deck.name)
    (DECK_DIR / f"{slug}.json").write_text(json.dumps(deck.to_json(), indent=1))
    return slug


def load_deck(slug: str) -> DeckList | None:
    p = DECK_DIR / f"{_slug(slug)}.json"
    if not p.exists():
        return None
    return DeckList.from_json(json.loads(p.read_text()))


def list_decks() -> list[dict]:
    if not DECK_DIR.exists():
        return []
    out = []
    for p in sorted(DECK_DIR.glob("*.json")):
        try:
            d = DeckList.from_json(json.loads(p.read_text()))
            out.append({"slug": p.stem, "name": d.name, "legend": d.legend_id, "champion": d.champion_id,
                        "cards": d.main_count()})
        except Exception:
            continue
    return out


def delete_deck(slug: str) -> bool:
    p = DECK_DIR / f"{_slug(slug)}.json"
    if p.exists():
        p.unlink()
        return True
    return False
