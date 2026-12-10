"""Preset decks the computer opponent can pilot.

Only cards whose text the parser fully understood (``Card.ai_playable``) are
allowed in an AI deck, so the AI never has to "resolve by hand".
"""
from __future__ import annotations

from ..cards.database import CardDatabase
from ..engine.decks import DeckList, validate_deck

PRESETS: dict[str, DeckList] = {
    "ember_legion": DeckList(
        name="Ember Legion (Fury)",
        legend_id="TEST-001", champion_id="TEST-002",
        main={"TEST-003": 3, "TEST-004": 3, "TEST-005": 3, "TEST-006": 3, "TEST-007": 3, "TEST-008": 3,
              "TEST-009": 3, "TEST-010": 3, "TEST-011": 2, "TEST-012": 3, "TEST-013": 3, "TEST-014": 3,
              "TEST-002": 2, "TEST-050": 0},
        runes={"RUNE-FURY": 12},
        battlefield_ids=["TEST-050", "TEST-051", "TEST-052"],
        notes="Aggressive: wide boards, Assault, direct damage.",
    ),
    "tidecaller": DeckList(
        name="Tidecaller (Calm)",
        legend_id="TEST-020", champion_id="TEST-021",
        main={"TEST-022": 3, "TEST-023": 3, "TEST-024": 3, "TEST-025": 3, "TEST-026": 3, "TEST-027": 3,
              "TEST-028": 3, "TEST-029": 3, "TEST-030": 3, "TEST-031": 2, "TEST-032": 3, "TEST-033": 3,
              "TEST-021": 2},
        runes={"RUNE-CALM": 12},
        battlefield_ids=["TEST-053", "TEST-054", "TEST-050"],
        notes="Defensive: Tank bodies, bounces, card advantage.",
    ),
}
for d in PRESETS.values():
    d.main = {k: v for k, v in d.main.items() if v}


_AUTO: dict[str, DeckList] | None = None


def all_presets(db: CardDatabase) -> dict[str, DeckList]:
    """Built-in demo decks plus decks auto-built from the imported real cards."""
    global _AUTO
    if _AUTO is None:
        from .autodeck import auto_presets
        try:
            _AUTO = auto_presets(db, limit=16)
        except Exception:   # never let deck building break the app
            _AUTO = {}
    return {**_AUTO, **PRESETS}


def reset_cache() -> None:
    global _AUTO
    _AUTO = None


def preset(name: str, db: CardDatabase) -> DeckList:
    deck = all_presets(db)[name]
    problems = validate_deck(deck, db, strict=False)
    bad = [c for c in deck.main if (card := db.get(c)) and not card.ai_playable]
    if bad:
        problems.append(f"AI cannot pilot: {bad}")
    if problems:
        raise ValueError(f"preset {name}: {problems}")
    return deck


def list_presets(db: CardDatabase) -> list[dict]:
    out = []
    for key, d in all_presets(db).items():
        ok = True
        try:
            preset(key, db)
        except ValueError:
            ok = False
        out.append({"id": key, "name": d.name, "notes": d.notes, "available": ok,
                    "cards": d.main_count(), "legend": d.legend_id, "champion": d.champion_id})
    return out
