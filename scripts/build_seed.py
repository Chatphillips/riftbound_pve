"""Regenerate data/seed_cards.json.

Seed data has three parts:

1. Tokens defined verbatim by the Core Rules (CR 187).
2. The six Basic Runes (CR 164).
3. The fan-made ``TEST`` set: simple, clearly fictional cards used by the test
   suite and the built-in demo decks so the engine can be exercised without the
   real card database. They are NOT real Riftbound cards.

Run: ``python scripts/build_seed.py``
"""
from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "data" / "seed_cards.json"

RUNE_TEXT = "[Reaction][>] [E]: Add [1].\n[Reaction][>] Recycle this: Add [C]."

cards: list[dict] = []

# --- 1. tokens (CR 187) -------------------------------------------------------
def token(id_, name, might=None, tags=(), text="", type_="unit"):
    cards.append({"id": id_, "name": name, "type": type_, "token": True, "might": might,
                  "tags": list(tags), "text": text, "domains": [], "energy": 0, "power": [],
                  "set": "TOKEN", "number": id_.split("-", 1)[1], "rarity": "token"})

token("TOKEN-RECRUIT", "Recruit", 1, ["Recruit"])
token("TOKEN-SPRITE", "Sprite", 3, ["Fae"], "[Temporary]")
token("TOKEN-SAND-SOLDIER", "Sand Soldier", 2, ["Shurima"])
token("TOKEN-MECH", "Mech", 3, ["Mech"])
token("TOKEN-GOLD", "Gold", None, [], "[Reaction][>] Kill this, [E]: Add [A].", type_="gear")
token("TOKEN-REFLECTION", "Reflection", 0, [])
token("TOKEN-BIRD", "Bird", 1, ["Bird"], "[Deflect]")
token("TOKEN-TENTACLE", "Tentacle", 1, ["Bilgewater"])
token("TOKEN-SHADOW-CLONE", "Shadow Clone", 0, [],
      "When I attack, you may banish a unit from your trash. If you do, give me [Assault 4] this turn.")
token("TOKEN-BOMB", "Bomb", None, ["Bomb"],
      "[Deploy]\n[Deathknell][>] Deal 2 to an enemy unit here and kill all other Bombs you control here.", type_="gear")
token("TOKEN-BRUSH", "Brush", None, [],
      "Bird, Cat, Dog, Poro, and Ivern units here have +1 [M].\nWhen you score here, you may replace this with the battlefield it replaced.",
      type_="battlefield")
token("TOKEN-BARON-PIT", "Baron Pit", None, [], "Units can move here from anywhere.", type_="battlefield")

# --- 2. basic runes (CR 164) ---------------------------------------------------
for dom in ("fury", "calm", "mind", "body", "chaos", "order"):
    cards.append({"id": f"RUNE-{dom.upper()}", "name": f"{dom.title()} Rune", "type": "rune",
                  "domains": [dom], "text": RUNE_TEXT, "energy": 0, "power": [],
                  "set": "RUNE", "number": dom.upper(), "rarity": "rune"})

# --- 3. fan-made TEST set --------------------------------------------------------
def test(num, name, type_, domains, energy=0, power=(), might=None, text="", tags=(),
         supertypes=(), might_bonus=None, effect_text=""):
    cards.append({"id": f"TEST-{num:03d}", "name": name, "type": type_,
                  "domains": list(domains), "energy": energy, "power": list(power),
                  "might": might, "text": text, "tags": list(tags),
                  "supertypes": list(supertypes), "might_bonus": might_bonus,
                  "effect_text": effect_text, "set": "TEST", "number": f"{num:03d}",
                  "rarity": "test"})

# Fury deck: "Ember Legion" (fictional champion tag: Pyra)
test(1, "Pyra, the Ember Legend", "legend", ["fury"], tags=["Pyra"],
     text="[Action][>] [E]: Give a friendly unit +1 [M] this turn.")
test(2, "Pyra, Flamebrand", "unit", ["fury"], 3, ["fury"], 4, tags=["Pyra"], supertypes=["champion"],
     text="[Assault 2]\nWhen I conquer, draw 1.")
test(3, "Ember Recruit", "unit", ["fury"], 1, [], 1, text="[Accelerate]")
test(4, "Cinder Brawler", "unit", ["fury"], 2, [], 3)
test(5, "Ash Vanguard", "unit", ["fury"], 3, ["fury"], 3, text="[Tank]")
test(6, "Flame Dancer", "unit", ["fury"], 2, [], 2, text="[Ganking]")
test(7, "Pyre Giant", "unit", ["fury"], 5, ["fury"], 6, text="When I attack, deal 2 to an enemy unit here.")
test(8, "Blaze Rush", "spell", ["fury"], 1, ["fury"], text="[Action]\nGive a friendly unit +2 [M] this turn.")
test(9, "Scorch", "spell", ["fury"], 2, ["fury"], text="Deal 3 to a unit at a battlefield.")
test(10, "Kindle", "spell", ["fury"], 1, [], text="Draw 1. Channel 1 rune exhausted.")
test(11, "War Drum", "gear", ["fury"], 2, [], text="[E]: Give a friendly unit +1 [M] this turn.")
test(12, "Searing Bolt", "spell", ["fury"], 3, ["fury"], text="[Reaction]\nDeal 2 to a unit at a battlefield.")
test(13, "Fire Bomber", "unit", ["fury"], 3, [], 2, text="[Deathknell][>] Deal 2 to an enemy unit here.")
test(14, "Ember Hound", "unit", ["fury"], 2, ["fury"], 2, text="[Assault 1]\n[Ganking]")

# Calm deck: "Tidecaller" (fictional champion tag: Maren)
test(20, "Maren, the Tide Legend", "legend", ["calm"], tags=["Maren"],
     text="[Action][>] [E]: Give a friendly unit [Shield 2] this turn.")
test(21, "Maren, Tidecaller", "unit", ["calm"], 3, ["calm"], 3, tags=["Maren"], supertypes=["champion"],
     text="[Shield 2]\nWhen I hold, draw 1.")
test(22, "Reef Sprout", "unit", ["calm"], 1, [], 1, text="[Vision]")
test(23, "Kelp Guardian", "unit", ["calm"], 2, [], 2, text="[Shield 1]")
test(24, "Deep Warden", "unit", ["calm"], 3, ["calm"], 4, text="[Backline]")
test(25, "Tide Serpent", "unit", ["calm"], 4, ["calm"], 5, text="[Deflect]")
test(26, "Coral Shaman", "unit", ["calm"], 2, ["calm"], 2, text="When you play me, buff a friendly unit.")
test(27, "Undertow", "spell", ["calm"], 2, ["calm"], text="[Action]\nMove up to 2 friendly units to base.")
test(28, "Soothing Wave", "spell", ["calm"], 1, [], text="Heal a friendly unit. Draw 1.")
test(29, "Ebb", "spell", ["calm"], 2, ["calm"], text="[Reaction]\nStun a unit at a battlefield.")
test(30, "Tidal Barrier", "spell", ["calm"], 1, ["calm"], text="[Reaction]\nGive a friendly unit [Shield 3] and [Tank] this turn.")
test(31, "Pearl Compass", "gear", ["calm"], 1, [], text="[E]: Predict 1.")
test(32, "Tidewalker", "unit", ["calm"], 3, [], 3, text="[Ganking]")
test(33, "Sea Drake", "unit", ["calm"], 5, ["calm"], 6, text="When I defend, heal a friendly unit here.")

# Battlefields (shared)
test(50, "Training Grounds", "battlefield", [])
test(51, "Beacon Hill", "battlefield", [], text="When you conquer here, draw 1.")
test(52, "Old Quarry", "battlefield", [], text="Units here have +1 [M].")
test(53, "Watchtower", "battlefield", [], text="When you hold here, draw 1.")
test(54, "Quiet Shrine", "battlefield", [], text="When you conquer here, channel 1 rune exhausted.")

OUT.write_text(json.dumps({"schema_version": 1, "source": "seed: CR 187 tokens, CR 164 runes, fan-made TEST set",
                           "cards": cards}, indent=1), encoding="utf-8")
print(f"wrote {len(cards)} cards to {OUT}")
