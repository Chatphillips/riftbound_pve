"""Parse a pasted deck list into a DeckList.

The riftbound.gg export format needs no labels at all; every line is
``<count> <name> (<card id>)`` and the legend, champion, battlefields and
runes are mixed in with the main deck::

    1 Lee Sin - Blind Monk (OGN-257)
    3 First Mate (OGN-132)
    1 Targon's Peak (OGN-289)
    6 Calm Rune (OGN-042)
    ...

We classify each card by its type. The chosen champion is the champion unit
that shares the legend's tag; when several qualify we take the one listed
once (how riftbound.gg shows it), else the first. CR 103.3 counts the chosen
champion inside the 40-card main deck, so one copy moves to the champion
zone and ``main`` holds the other 39+.

Labelled lines are also accepted, for hand-typed lists::

    Legend: Pyra, the Ember Legend
    Champion: Pyra, Flamebrand x3        (first copy = chosen champion)
    3 Cinder Brawler  /  3x Cinder Brawler  /  Cinder Brawler x3  /  OGN-030 x2
    Runes: 12 Fury                       (or "6 Calm Rune (OGN-042)" lines)
    Battlefield: Old Quarry
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..cards.database import CardDatabase
from ..cards.schema import Card, CardType, Domain
from ..engine.decks import DeckList

LINE_RX = re.compile(r"^\s*(?:(?P<n1>\d+)\s*[xX]?\s+)?(?P<name>.+?)(?:\s+[xX]\s*(?P<n2>\d+))?\s*$")
ID_RX = re.compile(r"\(\s*(?P<id>[A-Za-z]{2,4}-[A-Za-z0-9]{1,6})\s*\)\s*$")
RUNE_RX = re.compile(r"^\s*(?:(?P<n1>\d+)\s*[xX]?\s+)?(?P<dom>fury|calm|mind|body|chaos|order)(?:\s+runes?)?(?:\s+[xX]\s*(?P<n2>\d+))?\s*$", re.I)
SECTION_RX = re.compile(r"^(legend|champion|battlefields?|runes?|main|deck)\s*:\s*(.*)$", re.I)


@dataclass
class Entry:
    card: Card
    count: int
    section: str | None


def _lookup(db: CardDatabase, name: str) -> Card | None:
    m = ID_RX.search(name)
    if m:
        c = db.get(m.group("id").upper())
        if c is not None:
            return c
        name = name[: m.start()].strip()
    return (db.get(name.upper()) or db.find_by_name(name)
            or next((c for c, _ in db.search(name, limit=1, score_cutoff=85)), None))


def parse_deck_text(text: str, db: CardDatabase, name: str = "My deck") -> tuple[DeckList, list[str]]:
    deck = DeckList(name=name, legend_id="", champion_id="", main={}, runes={}, battlefield_ids=[])
    problems: list[str] = []
    entries: list[Entry] = []

    # ---- pass 1: read every line into (card, count, section) ---------------
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        section = None
        m = SECTION_RX.match(line)
        if m:
            section, line = m.group(1).lower().rstrip("s"), m.group(2).strip()
            if not line:
                continue
        rm = RUNE_RX.match(line)
        if rm and (section == "rune" or _lookup(db, line) is None):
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
        card = _lookup(db, lm.group("name").strip())
        if card is None:
            problems.append(f"unknown card: {lm.group('name').strip()}")
            continue
        entries.append(Entry(card, n, section))

    # ---- pass 2: legend, battlefields, runes -------------------------------
    for e in entries:
        if e.section == "legend" or e.card.type == CardType.LEGEND:
            if deck.legend_id and deck.legend_id != e.card.id:
                problems.append(f"more than one legend listed ({e.card.name})")
            deck.legend_id = e.card.id
        elif e.section == "battlefield" or e.card.type == CardType.BATTLEFIELD:
            deck.battlefield_ids.append(e.card.id)
        elif e.card.type == CardType.RUNE:
            deck.runes[e.card.id] = deck.runes.get(e.card.id, 0) + e.count
    legend = db.get(deck.legend_id) if deck.legend_id else None
    main_entries = [e for e in entries if e.card.type in (CardType.UNIT, CardType.SPELL, CardType.GEAR)
                    and e.section not in ("legend", "battlefield")]

    # ---- pass 3: chosen champion -------------------------------------------
    labelled = [e for e in main_entries if e.section == "champion"]
    if labelled:
        champ = labelled[0]
    else:
        tags = set(legend.tags) if legend else set()
        cands = [e for e in main_entries if e.card.is_unit and e.card.is_champion and (not tags or set(e.card.tags) & tags)]
        cands.sort(key=lambda e: (e.count != 1,))          # riftbound.gg lists the chosen one as "1 ..."
        champ = cands[0] if cands else None
    if champ is not None:
        deck.champion_id = champ.card.id
        champ.count -= 1                                   # one copy sits in the champion zone (CR 103.3)
    for e in main_entries:
        if e.count > 0:
            deck.main[e.card.id] = deck.main.get(e.card.id, 0) + e.count

    if not deck.runes and legend and legend.domains:
        per = 12 // len(legend.domains)
        for d in legend.domains:
            deck.runes[f"RUNE-{d.name}"] = per
        problems.append("no runes listed; assumed 12 basic runes split across the legend's domains")
    if not deck.legend_id:
        problems.append("no legend found in the list")
    if not deck.champion_id:
        problems.append("no champion unit matching the legend's tag found")
    return deck, problems
