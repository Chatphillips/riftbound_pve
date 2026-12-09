"""Parse a pasted deck list (one card per line) into a DeckList.

Accepted line shapes::

    3 Cinder Brawler
    3x Cinder Brawler
    Cinder Brawler x3
    OGN-030 x2
    Legend: Pyra, the Ember Legend
    Champion: Pyra, Flamebrand
    Battlefield: Old Quarry
    Runes: 12 Fury            (or "Rune: Fury x8" lines)
"""
from __future__ import annotations

import re

from ..cards.database import CardDatabase
from ..cards.schema import CardType, Domain
from ..engine.decks import DeckList

LINE_RX = re.compile(r"^\s*(?:(?P<n1>\d+)\s*[xX]?\s+)?(?P<name>.+?)(?:\s+[xX]\s*(?P<n2>\d+))?\s*$")
RUNE_RX = re.compile(r"^\s*(?:(?P<n1>\d+)\s*[xX]?\s+)?(?P<dom>fury|calm|mind|body|chaos|order)(?:\s+runes?)?(?:\s+[xX]\s*(?P<n2>\d+))?\s*$", re.I)


def parse_deck_text(text: str, db: CardDatabase, name: str = "My deck") -> tuple[DeckList, list[str]]:
    deck = DeckList(name=name, legend_id="", champion_id="", main={}, runes={}, battlefield_ids=[])
    problems: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        section = None
        m = re.match(r"^(legend|champion|battlefields?|runes?|main|deck)\s*:\s*(.*)$", line, re.I)
        if m:
            section, line = m.group(1).lower(), m.group(2).strip()
            if not line:
                continue
        rm = RUNE_RX.match(line)
        if rm and (section in ("rune", "runes") or not db.find_by_name(line)):
            n = int(rm.group("n1") or rm.group("n2") or 12)
            dom = Domain(rm.group("dom").lower())
            rid = f"RUNE-{dom.name}"
            if db.get(rid):
                deck.runes[rid] = deck.runes.get(rid, 0) + n
            else:
                problems.append(f"no basic rune card for {dom.value}")
            continue
        lm = LINE_RX.match(line)
        if not lm:
            problems.append(f"could not read line: {raw}")
            continue
        n = int(lm.group("n1") or lm.group("n2") or 1)
        nm = lm.group("name").strip()
        card = db.get(nm.upper()) or db.find_by_name(nm)
        if card is None:
            hits = db.search(nm, limit=1, score_cutoff=80)
            if hits:
                card = hits[0][0]
        if card is None:
            problems.append(f"unknown card: {nm}")
            continue
        if section == "legend" or card.type == CardType.LEGEND:
            deck.legend_id = card.id
        elif section and section.startswith("battlefield") or card.type == CardType.BATTLEFIELD:
            deck.battlefield_ids.append(card.id)
        elif card.type == CardType.RUNE:
            deck.runes[card.id] = deck.runes.get(card.id, 0) + n
        else:
            if section == "champion" or (card.is_champion and not deck.champion_id):
                # The first copy goes to the champion zone; extra copies stay in the main deck.
                deck.champion_id = card.id
                n -= 1
            if n > 0:
                deck.main[card.id] = deck.main.get(card.id, 0) + n
    if not deck.runes and deck.legend_id:
        legend = db.get(deck.legend_id)
        if legend and legend.domains:
            per = 12 // len(legend.domains)
            for d in legend.domains:
                deck.runes[f"RUNE-{d.name}"] = per
            problems.append("no runes listed; assumed 12 basic runes split across the legend's domains")
    return deck, problems
