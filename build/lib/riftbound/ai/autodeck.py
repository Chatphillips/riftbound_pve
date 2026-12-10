"""Build AI decks automatically from the imported card database.

The AI may only pilot cards whose rules text the parser fully understood
(``Card.ai_playable``). For each legend that qualifies (legend + a champion
unit sharing its tag, both AI playable) we fill a 40-card main deck from
playable cards inside the legend's domain identity, favouring a sane energy
curve, and pick 12 basic runes and 3 playable battlefields.
"""
from __future__ import annotations

from collections import Counter

from ..cards.database import CardDatabase
from ..cards.schema import Card, CardType, Domain
from ..engine.decks import DeckList, card_allowed, domain_identity, validate_deck

CURVE = {0: 0, 1: 4, 2: 8, 3: 8, 4: 7, 5: 5, 6: 4, 7: 2, 8: 2}   # target cards per energy cost
MIN_MAIN = 40


def _base_id(c: Card) -> str:
    """Showcase / promo reprints share a name; keep one printing per name."""
    import re
    return re.sub(r"\s*\([^)]*\)\s*$", "", c.name)


def playable_legends(db: CardDatabase) -> list[tuple[Card, Card]]:
    """(legend, champion) pairs the AI can play. Legends whose own ability the
    engine cannot run come last: the AI simply never uses that ability."""
    seen: set[str] = set()
    out = []
    legends = sorted((c for c in db.cards.values() if c.type == CardType.LEGEND and c.set_code != "TEST"
                      and "(" not in c.name),
                     key=lambda c: (not c.ai_playable, len(c.id), c.id))
    for lg in legends:
        if _base_id(lg) in seen:
            continue
        champs = [c for c in db.cards.values() if c.is_unit and c.is_champion and c.ai_playable
                  and c.set_code != "TEST" and set(c.tags) & set(lg.tags)
                  and card_allowed(c, domain_identity(lg))]
        champs.sort(key=lambda c: (-(c.might or 0), len(c.id)))
        if champs:
            seen.add(_base_id(lg))
            out.append((lg, champs[0]))
    return out


def build_deck(db: CardDatabase, legend: Card, champion: Card) -> DeckList | None:
    identity = domain_identity(legend)
    pool: dict[str, Card] = {}
    for c in db.cards.values():
        if c.set_code == "TEST" or not c.ai_playable or c.is_token:
            continue
        if c.type not in (CardType.UNIT, CardType.SPELL, CardType.GEAR):
            continue
        if not card_allowed(c, identity) or not c.domains:
            continue
        if c.is_champion and not (set(c.tags) & set(legend.tags)):
            continue  # other people's champions are legal but rarely useful
        key = _base_id(c)
        if key not in pool or len(c.id) < len(pool[key].id):
            pool[key] = c
    cards = list(pool.values())
    if len(cards) * 3 < MIN_MAIN:
        return None

    def score(c: Card) -> float:
        s = 0.0
        if c.is_unit:
            s += (c.might or 0) / max(1, c.cost.energy) * 2 + len(c.keywords)
        elif c.is_spell:
            s += 1.5 + len(c.abilities)
        else:
            s += 1.0 + (c.might_bonus or 0)
        if c.is_champion:
            s += 1
        if len(c.domains) > 1:
            s -= 0.5
        return s

    main: dict[str, int] = {champion.id: 2}
    per_cost: Counter = Counter({champion.cost.energy: 2})
    units = 1
    for c in sorted(cards, key=score, reverse=True):
        if c.id in main:
            continue
        cost = min(c.cost.energy, 8)
        if per_cost[cost] >= CURVE.get(cost, 1) + 1:
            continue
        if c.is_unit and units >= 26 and not c.is_spell:
            continue
        copies = 3 if c.is_unit else 2
        main[c.id] = copies
        per_cost[cost] += copies
        if c.is_unit:
            units += copies
        if sum(main.values()) >= MIN_MAIN:
            break
    if sum(main.values()) < MIN_MAIN:  # relax the curve
        for c in sorted(cards, key=score, reverse=True):
            if c.id not in main:
                main[c.id] = 3
            if sum(main.values()) >= MIN_MAIN:
                break
    runes = rune_set(db, legend)
    bfs = [b.id for b in sorted((c for c in db.cards.values() if c.type == CardType.BATTLEFIELD
                                 and c.ai_playable and c.set_code != "TEST"), key=lambda c: (len(c.id), c.id))]
    names: set[str] = set()
    picked = []
    for bid in bfs:
        n = db.get(bid).name
        if n not in names:
            names.add(n)
            picked.append(bid)
        if len(picked) == 3:
            break
    if len(picked) < 3:
        for bid in ("TEST-050", "TEST-051", "TEST-052"):
            if len(picked) < 3 and db.get(bid):
                picked.append(bid)
    note = f"Auto-built from {len(cards)} AI-playable {'/'.join(d.value for d in identity)} cards."
    if not legend.ai_playable:
        note += " The AI will not use its legend's ability."
    deck = DeckList(name=f"{legend.name} ({champion.name})", legend_id=legend.id, champion_id=champion.id,
                    main=main, runes=runes, battlefield_ids=picked, notes=note)
    return deck


def rune_set(db: CardDatabase, legend: Card) -> dict[str, int]:
    doms = legend.domains or [Domain.FURY]
    out: dict[str, int] = {}
    per = 12 // len(doms)
    for i, d in enumerate(doms):
        n = per + (12 - per * len(doms) if i == 0 else 0)
        rid = f"RUNE-{d.name}"
        if db.get(rid) is None:
            real = db.find_by_name(f"{d.value.title()} Rune")
            rid = real.id if real else rid
        out[rid] = n
    return out


def auto_presets(db: CardDatabase, limit: int = 12) -> dict[str, DeckList]:
    out: dict[str, DeckList] = {}
    for lg, ch in playable_legends(db):
        deck = build_deck(db, lg, ch)
        if deck and not validate_deck(deck, db, strict=False):
            out[f"auto:{lg.id}"] = deck
        if len(out) >= limit:
            break
    return out
