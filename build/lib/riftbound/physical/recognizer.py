"""Turn whatever the human gives us about a physical card into a Card.

Inputs we accept (all end up as ``recognize(text)``):

* a collector number typed on the keypad: ``"30"``, ``"030"``, ``"OGN-030"``
* a (partial) name typed or spoken: ``"pyra flame"``
* raw OCR text from the phone camera: several noisy lines; we try each line
  and the whole blob against the deck list with fuzzy matching

Matching is restricted to the player's registered deck whenever we have one,
which makes even bad OCR / speech recognition land on the right card: a 40-card
deck has at most ~25 distinct names to choose from.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..cards.database import CardDatabase
from ..cards.schema import Card

NUMBER_RX = re.compile(r"^\s*(?:(?P<set>[A-Za-z]{2,4})[-\s]?)?(?P<num>\d{1,3})(?P<suffix>[a-z*]?)\s*$")
# OCR typically reads the little "012/298" style number at the bottom of a card
OCR_NUMBER_RX = re.compile(r"\b(\d{1,3})\s*/\s*\d{2,3}\b")


@dataclass
class Match:
    card: Card
    score: float               # 0-100
    how: str                   # "number" | "name" | "ocr" | "exact"
    alternatives: list[Card] = field(default_factory=list)

    def view(self) -> dict:
        return {"card": self.card.view(), "score": round(self.score, 1), "how": self.how,
                "alternatives": [c.view() for c in self.alternatives]}


class Recognizer:
    def __init__(self, db: CardDatabase, deck_card_ids: list[str] | None = None):
        self.db = db
        self.deck: list[Card] = []
        if deck_card_ids:
            for cid in deck_card_ids:
                c = db.get(cid)
                if c:
                    self.deck.append(c)

    # ------------------------------------------------------------------
    def pool(self) -> list[Card]:
        """Cards we match against: the deck if registered, else everything."""
        return self.deck if self.deck else list(self.db.cards.values())

    def recognize(self, text: str, limit: int = 5) -> list[Match]:
        text = (text or "").strip()
        if not text:
            return []
        # 1. exact id / exact name / "Lee Sin - Centered (OGN-151)" (the id wins)
        c = self.db.resolve(text)
        if c is not None:
            return [Match(c, 100, "exact")]
        # 2. collector number
        m = NUMBER_RX.match(text)
        if m:
            hits = self.db.find_by_number(m.group("num"), m.group("set"))
            hits = self._prefer_deck(hits)
            if hits:
                return [Match(hits[0], 95 if len(hits) == 1 else 70, "number", hits[1:limit])]
        # 3. OCR blob: numbers inside it, then fuzzy on each line
        if "\n" in text or OCR_NUMBER_RX.search(text):
            res = self.recognize_ocr(text, limit)
            if res:
                return res
        # 4. fuzzy name
        return self.fuzzy(text, limit, how="name")

    def fuzzy(self, text: str, limit: int = 5, how: str = "name", cutoff: int = 50) -> list[Match]:
        hits = self.db.search(text, limit=limit, candidates=self.pool(), score_cutoff=cutoff)
        if not hits and self.deck:
            # fall back to the whole database (maybe they played a card not in the list)
            hits = self.db.search(text, limit=limit, score_cutoff=cutoff + 15)
        if not hits:
            return []
        return [Match(c, s, how, [h for h, _ in hits[i + 1:limit]]) for i, (c, s) in enumerate(hits[:1])] + \
            [Match(c, s, how) for c, s in hits[1:limit]]

    def recognize_ocr(self, blob: str, limit: int = 5) -> list[Match]:
        lines = [ln.strip() for ln in blob.splitlines() if len(ln.strip()) >= 3]
        # collector number printed on the card beats everything
        for m in OCR_NUMBER_RX.finditer(blob):
            hits = self._prefer_deck(self.db.find_by_number(m.group(1)))
            if len(hits) == 1:
                return [Match(hits[0], 90, "ocr")]
        best: list[Match] = []
        for ln in lines + [" ".join(lines)]:
            cleaned = re.sub(r"[^A-Za-z' ,\-]", " ", ln)
            cleaned = re.sub(r"\s+", " ", cleaned).strip()
            if len(cleaned) < 3:
                continue
            for mt in self.fuzzy(cleaned, limit, how="ocr", cutoff=60):
                if not best or mt.score > best[0].score:
                    best.insert(0, mt)
                else:
                    best.append(mt)
        # dedupe by card id keeping best score
        seen: dict[str, Match] = {}
        for mt in best:
            if mt.card.id not in seen or seen[mt.card.id].score < mt.score:
                seen[mt.card.id] = mt
        out = sorted(seen.values(), key=lambda m: -m.score)[:limit]
        if out:
            out[0].alternatives = [m.card for m in out[1:]]
        return out

    def _prefer_deck(self, hits: list[Card]) -> list[Card]:
        if not self.deck or not hits:
            return hits
        ids = {c.id for c in self.deck}
        names = {c.name for c in self.deck}
        in_deck = [c for c in hits if c.id in ids or c.name in names]
        return in_deck or hits
