import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from riftbound.ai.decks import preset
from riftbound.ai.opponent import AIController
from riftbound.cards.database import get_db
from riftbound.engine.game import Game


@pytest.fixture(scope="session")
def db():
    return get_db()


def make_game(db, seed=1, human_first=True, honor=False):
    """Human (physical, deck tracked as counts) vs AI, deterministic seed."""
    g = Game(db, [preset("ember_legion", db), preset("tidecaller", db)], ["human", "ai"],
             names=["Me", "AI"], seed=seed, first_player=0 if human_first else 1, honor_mode=honor)
    g.controllers = {1: AIController("normal", seed)}
    return g


@pytest.fixture
def game(db):
    return make_game(db)


def drive(g, answers, max_steps=200):
    """Feed scripted answers; AI prompts never surface. Returns the pending prompt."""
    pr = g.pending
    for a in answers:
        assert pr is not None, "game asked nothing but a scripted answer remains"
        pr = g.answer(pr.id, a)
    return pr


def skip_to_main(g):
    """Answer the mulligan (keep all) and whatever comes until the human's main phase."""
    pr = g.start()
    for _ in range(20):
        if pr is None or pr.kind == "main_action":
            return pr
        if pr.kind == "mulligan":
            pr = g.answer(pr.id, 0)
        elif pr.kind in ("reaction", "showdown"):
            pr = g.answer(pr.id, {"type": "pass"})
        elif pr.kind == "declare_runes":
            pr = g.answer(pr.id, None)
        elif pr.kind == "choose":
            pr = g.answer(pr.id, [pr.options[0]["id"]])
        else:
            pr = g.answer(pr.id, True)
    return pr
