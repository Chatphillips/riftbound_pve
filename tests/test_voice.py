"""Voice commands -> game actions, on a real game with the user's Lee Sin deck."""
from pathlib import Path

import pytest

from riftbound.ai.decks import preset
from riftbound.ai.opponent import AIController
from riftbound.engine.game import Game
from riftbound.physical.decktext import parse_deck_text
from riftbound.physical.recognizer import Recognizer
from riftbound.physical.voice import VoiceInterpreter, apply_plan, normalise

LEE = (Path(__file__).parent / "leesin_riftboundgg.txt").read_text()


@pytest.fixture
def vg(db):
    deck, problems = parse_deck_text(LEE, db, "lee")
    assert problems == []
    g = Game(db, [deck, preset("ember_legion", db)], ["human", "ai"], names=["Me", "AI"], seed=5, first_player=0)
    g.controllers = {1: AIController("normal", 5)}
    rec = Recognizer(db, list(deck.main) + [deck.champion_id])
    g.start()
    # mulligan: keep
    g.answer(g.pending.id, 0)
    while g.pending is not None and g.pending.kind != "main_action":
        g.answer(g.pending.id, None)
    return g, rec


def say(g, rec, text):
    return VoiceInterpreter(g, 0, rec).interpret(text)


def test_normalise():
    assert normalise("Please play Stalwart Poro, to the Peak!") == "play stalwart poro to the peak"
    assert normalise("deal two to poro") == "deal 2 to poro"
    assert normalise("I draw a card") == "i draw 1 card"
    assert normalise("plus one might poro") == "+1 might poro"


def test_end_turn_needs_confirmation(vg):
    g, rec = vg
    plan = say(g, rec, "end my turn")
    assert plan.kind == "answer" and plan.answer == {"type": "end_turn"} and plan.confirm


def test_play_card_with_location_and_options(vg):
    g, rec = vg
    mon = next(b for b in g.battlefields if "Monastery" in b.name)
    plan = say(g, rec, "play stalwart poro at the monastery with accelerate")
    assert plan.kind == "answer"
    assert plan.answer["card_id"] == "OGN-052"
    assert plan.answer["location"] == mon.id
    assert plan.answer["accelerate"] is True
    assert plan.followups == []
    # a unit sent to a battlefield that is not in play is refused with the list
    plan = say(g, rec, "play stalwart poro at the peak")
    assert plan.kind == "none" and "Monastery" in plan.say


def test_play_spell_keeps_target_as_followup(vg):
    g, rec = vg
    plan = say(g, rec, "cast charm on the enemy jinx")
    assert plan.kind == "answer" and plan.answer["card_id"] == "OGN-043"
    assert plan.followups == ["enemy jinx"]


def test_unknown_card_is_rejected(vg):
    g, rec = vg
    plan = say(g, rec, "play flibbertigibbet")
    assert plan.kind == "none"


def test_show_card_is_ui(vg):
    g, rec = vg
    plan = say(g, rec, "what does mountain drake do")
    assert plan.kind == "ui" and plan.ui["show"] == "OGN-142"


def test_manual_commands_apply(vg):
    g, rec = vg
    me = g.players[0]
    # put a known unit on the board by hand, then poke it by voice
    mon = next(b for b in g.battlefields if "Monastery" in b.name)
    plan = say(g, rec, "make a recruit token at the monastery")
    assert plan.kind == "manual"
    apply_plan(g, 0, rec, plan)
    tok = next(o for o in g.units(0) if "Recruit" in o.name)
    assert tok.location == mon.id
    plan = say(g, rec, "deal two to recruit")
    assert plan.kind == "manual" and plan.manual == {"action": "deal", "amount": 2, "object": tok.id}
    plan = say(g, rec, "stun the recruit")
    assert plan.manual["action"] == "stun"
    plan = say(g, rec, "kill recruit")
    assert plan.manual["action"] == "kill" and plan.confirm
    plan = say(g, rec, "I draw two cards")
    assert plan.manual == {"action": "draw", "amount": 2}
    plan = say(g, rec, "the AI gains a point")
    assert plan.manual == {"action": "points", "amount": 1, "player": 1}
    plan = say(g, rec, "hand size 5")
    assert plan.manual == {"action": "hand_size", "amount": 5}
    assert me.name == "Me"


def test_move_by_voice(vg):
    g, rec = vg
    apply_plan(g, 0, rec, say(g, rec, "make a ready recruit token"))
    tok = next(o for o in g.units(0) if "Recruit" in o.name)
    assert not tok.exhausted
    mon = next(b for b in g.battlefields if "Monastery" in b.name)
    plan = say(g, rec, "move recruit to monastery")
    assert plan.kind == "answer"
    assert plan.answer == {"type": "move", "units": [tok.id], "to": mon.id}
    res = apply_plan(g, 0, rec, plan)
    assert res["applied"] and res["errors"] == []
    assert tok.location == mon.id
    # the conquest opened a chain; pass through it, end the turn, then come back
    def to_main():
        while g.pending is not None and g.pending.kind != "main_action":
            g.answer(g.pending.id, {"type": "pass"} if g.pending.kind in ("reaction", "showdown") else None)
    to_main()
    g.answer(g.pending.id, {"type": "end_turn"})
    to_main()
    assert g.turn == 0 and g.turn_number == 3
    # and back home, by a different verb
    plan = say(g, rec, "recall everyone")
    assert plan.kind == "answer" and plan.answer["to"] == "base"


def test_help_and_status(vg):
    g, rec = vg
    assert say(g, rec, "help").kind == "ui"
    assert "Turn 1" in say(g, rec, "score").say


def test_spell_target_followup_answers_the_target_prompt(vg):
    g, rec = vg
    # give ourselves mana and an enemy unit to aim at
    apply_plan(g, 0, rec, say(g, rec, "channel 3"))
    # two enemy units, so the engine has to ask which one Charm moves
    g.apply_manual(g.players[1], {"action": "token", "name": "Recruit", "to": "base"})
    g.apply_manual(g.players[1], {"action": "token", "name": "Stalwart Poro", "to": "base"})
    enemy = next(o for o in g.units(1) if "Recruit" in o.name)
    plan = say(g, rec, "cast charm on the enemy recruit")
    assert plan.kind == "answer" and plan.followups == ["enemy recruit"]
    res = apply_plan(g, 0, rec, plan)
    assert res["applied"] and res["errors"] == [], res
    # Charm = "Move an enemy unit": the target was chosen by the follow-up phrase
    assert "Choosing Recruit (enemy)" in res["say"]
    play = [e for e in g.events if e.get("kind") == "play" and e.get("card_id") == "OGN-043"]
    assert play and play[-1]["targets"] == [enemy.name]
