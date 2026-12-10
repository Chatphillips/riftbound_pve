"""Load card data from ``data/*.json`` and offer lookups.

Two files are merged:

* ``data/seed_cards.json`` – always present: tokens and basic runes (fully
  specified by the Core Rules) plus the fan-made ``TEST`` set used by the
  tests and the demo decks.
* ``data/cards.json`` – the real card database, produced by
  ``scripts/fetch_cards.py``. Optional; the app works without it.

JSON card shape (see ``scripts/fetch_cards.py`` for the importer that writes it)::

    {"id": "OGN-030", "name": "Jinx, Demolitionist", "type": "unit",
     "supertypes": ["champion"], "tags": ["Jinx", "Zaun"], "domains": ["chaos"],
     "energy": 3, "power": ["chaos"], "might": 4, "text": "...",
     "effect_text": "", "might_bonus": null, "rarity": "rare", "set": "OGN",
     "number": "030", "image": "https://..."}
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Iterable, Optional

from rapidfuzz import fuzz, process

from .parser import parse_card_text
from .schema import ANY_POWER, Card, CardType, Cost, Domain

DATA_DIR = Path(os.environ.get("RIFTBOUND_DATA_DIR", Path(__file__).resolve().parents[2] / "data"))


_TRAILING_ID_RX = re.compile(r"\(?\b([A-Za-z]{2,4}-[A-Za-z0-9]{1,6})\b\)?\s*$")


_PHON_RULES = [
    (r"ph", "f"), (r"ck", "k"), (r"wr", "r"), (r"^kn", "n"), (r"gh", ""), (r"wh", "w"),
    (r"c(?=[eiy])", "s"), (r"c", "k"), (r"q", "k"), (r"x", "ks"), (r"z", "s"), (r"th", "t"),
    (r"sh", "x"), (r"ch", "x"), (r"dg", "j"), (r"tion", "xn"), (r"y", "i"),
]


def phonetic(text: str) -> str:
    """A cheap "sounds like" key: consonant skeleton per word (first vowel kept).

    Not a real metaphone, but enough that what speech-to-text mishears
    ("stall wart pour oh") scores close to the card it meant ("stalwart poro").
    """
    out = []
    for word in re.findall(r"[a-z]+", (text or "").lower()):
        w = word
        for rx, rep in _PHON_RULES:
            w = re.sub(rx, rep, w)
        w = re.sub(r"(.)\1+", r"\1", w)              # collapse doubles
        head, tail = w[:1], w[1:]
        tail = re.sub(r"[aeiouh]", "", tail)           # drop later vowels
        out.append(head + tail)
    return "".join(out)


def _norm_name(name: str) -> str:
    """Names are matched loosely: 'Jinx - Demolitionist' == 'Jinx, Demolitionist'."""
    name = name.lower().replace("’", "'")
    name = re.sub(r"\s*[-–—,:]\s*", " ", name)
    name = re.sub(r"[^a-z0-9' ]+", " ", name)
    return re.sub(r"\s+", " ", name).strip()


def _int_or_none(v):
    try:
        return int(v) if v not in (None, "", "-") else None
    except (TypeError, ValueError):
        return None


def card_from_json(d: dict) -> Card:
    doms = []
    for x in d.get("domains", []) or []:
        dom = Domain.from_symbol(str(x)) or (Domain(x.lower()) if str(x).lower() in Domain._value2member_map_ else None)
        if dom and dom not in doms:
            doms.append(dom)
    power = []
    for p in d.get("power", []) or []:
        p = str(p).lower()
        if p in ("any", "a"):
            power.append(ANY_POWER)
        elif p == "own":                      # any one of the card's own domains
            power.append("own")
        else:
            dom = Domain.from_symbol(p) or (Domain(p) if p in Domain._value2member_map_ else None)
            if dom:
                power.append(dom.value)
    t = str(d.get("type", "unit")).lower()
    if t not in CardType._value2member_map_:
        t = "unit"
    card = Card(
        id=str(d["id"]),
        name=d["name"],
        type=CardType(t),
        text=d.get("text", "") or "",
        effect_text=d.get("effect_text", "") or "",
        domains=doms,
        cost=Cost(energy=int(d.get("energy", 0) or 0), power=power),
        might=d.get("might"),
        might_bonus=_int_or_none(d.get("might_bonus")),
        supertypes=[s.lower() for s in d.get("supertypes", []) or []],
        tags=list(d.get("tags", []) or []),
        rarity=str(d.get("rarity", "") or ""),
        set_code=str(d.get("set", "") or str(d["id"]).split("-")[0]),
        collector_number=str(d.get("number", "") or "-".join(str(d["id"]).split("-")[1:])),
        image=d.get("image", "") or "",
        is_token=bool(d.get("token", False)),
    )
    parse_card_text(card)
    return card


class CardDatabase:
    def __init__(self, cards: Iterable[Card]):
        self.cards: dict[str, Card] = {}
        self.by_name: dict[str, list[Card]] = {}
        for c in cards:
            self.add(c)

    def add(self, c: Card) -> None:
        self.cards[c.id] = c
        self.by_name.setdefault(_norm_name(c.name), []).append(c)

    # ----- loading -------------------------------------------------------
    @classmethod
    def load(cls, data_dir: Path | None = None) -> "CardDatabase":
        data_dir = Path(data_dir or DATA_DIR)
        cards: list[Card] = []
        for fname in ("seed_cards.json", "cards.json"):
            path = data_dir / fname
            if path.exists():
                with open(path, encoding="utf-8") as f:
                    payload = json.load(f)
                for d in payload.get("cards", payload if isinstance(payload, list) else []):
                    try:
                        cards.append(card_from_json(d))
                    except Exception as exc:  # noqa: BLE001 - keep loading the rest
                        print(f"[cards] skipping {d.get('id')}: {exc}")
        return cls(cards)

    # ----- lookups -------------------------------------------------------
    def __len__(self) -> int:
        return len(self.cards)

    def __iter__(self):
        return iter(self.cards.values())

    def get(self, card_id: str) -> Optional[Card]:
        return self.cards.get(card_id) or self.cards.get(card_id.upper())

    def find_by_name(self, name: str) -> Optional[Card]:
        """Exact (normalised) name match. Prefers the non-promo printing."""
        hits = self.by_name.get(_norm_name(name))
        if not hits:
            return None
        return sorted(hits, key=lambda c: (len(c.id), c.id))[0]

    def resolve(self, text: str) -> Optional[Card]:
        """Exact lookup by id, by name, or by a riftbound.gg style ``Name (OGN-151)``.

        A trailing card id, with or without parentheses, wins over the name in
        front of it. No fuzzy matching here; the recognizer does that.
        """
        text = (text or "").strip()
        if not text:
            return None
        m = _TRAILING_ID_RX.search(text)
        if m:
            c = self.get(m.group(1).upper())
            if c is not None:
                return c
        return self.get(text.upper()) or self.find_by_name(text)

    def find_by_number(self, number: str, set_code: str | None = None) -> list[Card]:
        """``'30'`` or ``'030'`` or ``'OGN-030'`` -> matching cards."""
        number = number.strip().upper()
        if "-" in number:
            c = self.get(number)
            return [c] if c else []
        num = number.lstrip("0") or "0"
        out = []
        for c in self.cards.values():
            if set_code and c.set_code.upper() != set_code.upper():
                continue
            cn = c.collector_number.split("-")[0].lstrip("0") or "0"
            if cn == num and len(c.collector_number.split("-")) == 1:
                out.append(c)
        return out

    def search(self, query: str, limit: int = 8, candidates: Iterable[Card] | None = None,
               score_cutoff: int = 55) -> list[tuple[Card, float]]:
        """Fuzzy name search (used by the scanner / voice / typed input).

        ``candidates`` restricts matching to e.g. the registered physical deck,
        which makes even poor OCR output land on the right card. Spelling and
        a rough "sounds like" form are both scored, so speech-to-text slips
        such as "wielder of water" -> "wheeled her of water" still land.
        """
        pool = list(candidates) if candidates is not None else list(self.cards.values())
        if not pool:
            return []
        # Deduplicate names (promo reprints share a name).
        names: dict[str, Card] = {}
        for c in pool:
            key = _norm_name(c.name)
            if key not in names or len(c.id) < len(names[key].id):
                names[key] = c
        q = _norm_name(query)
        qp = phonetic(q)
        scored: dict[str, float] = {}
        for name, score, _ in process.extract(q, list(names.keys()), scorer=fuzz.WRatio, limit=None,
                                              score_cutoff=max(0, score_cutoff - 25)):
            scored[name] = score
        if qp:
            for name in names:
                sp = fuzz.ratio(qp, phonetic(name))
                # a phonetic hit counts a little less than the same spelled score
                if sp - 4 > scored.get(name, 0):
                    scored[name] = sp - 4
        results = sorted(((n, s) for n, s in scored.items() if s >= score_cutoff), key=lambda x: -x[1])
        return [(names[name], score) for name, score in results[:limit]]

    def units(self) -> list[Card]:
        return [c for c in self.cards.values() if c.type == CardType.UNIT and not c.is_token]

    def playable_set(self, set_code: str | None = None) -> list[Card]:
        return [c for c in self.cards.values()
                if not c.is_token and (set_code is None or c.set_code == set_code)]


_DB: Optional[CardDatabase] = None


def get_db() -> CardDatabase:
    global _DB
    if _DB is None:
        _DB = CardDatabase.load()
    return _DB


def reload_db() -> CardDatabase:
    global _DB
    _DB = CardDatabase.load()
    return _DB
