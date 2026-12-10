"""Deck lists and deck validation (CR 101-103)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from ..cards.database import CardDatabase
from ..cards.schema import Card, CardType, Domain


@dataclass
class DeckList:
    name: str
    legend_id: str
    champion_id: str
    main: dict[str, int]              # card_id -> copies (champion included once here or not)
    runes: dict[str, int]             # rune card_id -> copies, total 12
    battlefield_ids: list[str]        # exactly 3 in 1v1
    notes: str = ""

    def to_json(self) -> dict:
        return {"name": self.name, "legend_id": self.legend_id, "champion_id": self.champion_id,
                "main": self.main, "runes": self.runes, "battlefield_ids": self.battlefield_ids,
                "notes": self.notes}

    @classmethod
    def from_json(cls, d: dict) -> "DeckList":
        return cls(name=d["name"], legend_id=d["legend_id"], champion_id=d["champion_id"],
                   main={k: int(v) for k, v in d.get("main", {}).items()},
                   runes={k: int(v) for k, v in d.get("runes", {}).items()},
                   battlefield_ids=list(d.get("battlefield_ids", [])), notes=d.get("notes", ""))

    def main_count(self) -> int:
        return sum(self.main.values())


def domain_identity(legend: Card) -> set[Domain]:
    return set(legend.domains)


def card_allowed(card: Card, identity: set[Domain]) -> bool:
    """CR 103.2.b – a card is legal if all of its domains are in the identity."""
    return all(d in identity for d in card.domains)


def validate_deck(deck: DeckList, db: CardDatabase, strict: bool = True) -> list[str]:
    """Return a list of problems (empty = legal). ``strict=False`` only checks
    that every card exists, for casual/physical play with house rules."""
    problems: list[str] = []
    legend = db.get(deck.legend_id)
    champ = db.get(deck.champion_id)
    if legend is None or legend.type != CardType.LEGEND:
        problems.append(f"legend {deck.legend_id} not found or not a legend")
    if champ is None or not champ.is_champion:
        problems.append(f"champion {deck.champion_id} not found or not a champion unit")
    for cid in list(deck.main) + list(deck.runes) + deck.battlefield_ids:
        if db.get(cid) is None:
            problems.append(f"unknown card {cid}")
    if problems or not strict:
        return problems
    identity = domain_identity(legend)
    if not (set(legend.tags) & set(champ.tags)):
        problems.append("chosen champion must share a champion tag with the legend (CR 103.3.a.2)")
    total = deck.main_count() + 1          # + the chosen champion, which CR 103.3 counts in the 40
    if total < 40:
        problems.append(f"main deck has {total} cards including the chosen champion, needs at least 40 (CR 103.3)")
    signatures = 0
    for cid, n in deck.main.items():
        c = db.get(cid)
        if cid == deck.champion_id:
            n += 1                          # the champion-zone copy counts toward the 3-copy limit (CR 103.3.b.1)
        if n > 3 or (c.has_keyword("unique") and n > 1):
            problems.append(f"too many copies of {c.name}")
        if not card_allowed(c, identity):
            problems.append(f"{c.name} is outside the deck's domain identity")
        if c.type not in (CardType.UNIT, CardType.SPELL, CardType.GEAR):
            problems.append(f"{c.name} cannot be in the main deck")
        if "signature" in c.supertypes:
            signatures += n
    if signatures > 3:
        problems.append("more than 3 Signature cards (CR 103.3.d)")
    if sum(deck.runes.values()) != 12:
        problems.append("rune deck must have exactly 12 runes (CR 103.4)")
    for cid in deck.runes:
        if not card_allowed(db.get(cid), identity):
            problems.append(f"rune {db.get(cid).name} outside domain identity")
    if len(deck.battlefield_ids) != 3:
        problems.append("provide exactly 3 battlefields for 1v1 (CR 487.4.a)")
    if len(set(deck.battlefield_ids)) != len(deck.battlefield_ids):
        problems.append("battlefields must have different names (CR 103.5.c)")
    return problems
