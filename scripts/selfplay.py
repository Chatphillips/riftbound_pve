"""Run AI-vs-AI games to smoke test the engine: python scripts/selfplay.py [n] [seed]"""
from __future__ import annotations

import sys
import time

sys.path.insert(0, ".")
from riftbound.ai.decks import preset
from riftbound.ai.opponent import AIController
from riftbound.cards.database import get_db
from riftbound.engine.game import Game


def run(seed: int, verbose: bool = False) -> Game:
    db = get_db()
    g = Game(db, [preset("ember_legion", db), preset("tidecaller", db)], ["ai", "ai"],
             names=["Ember", "Tide"], seed=seed)
    g.controllers = {0: AIController("hard", seed), 1: AIController("normal", seed + 1)}
    t0 = time.time()
    pr = g.start()
    assert pr is None, "AI game should never yield a prompt"
    if verbose:
        for e in g.events:
            print(e["text"])
    return g


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    seed0 = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    wins = [0, 0]
    for s in range(seed0, seed0 + n):
        g = run(s, verbose=(n == 1))
        wins[g.winner] += 1
        print(f"seed {s}: winner={g.players[g.winner].name} turns={g.turn_number} "
              f"score={[p.points for p in g.players]} events={len(g.events)}")
    print("wins:", wins)
