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
    assert plan.manual == {"action": "draw", "amount": 2, "player": 0}
    plan = say(g, rec, "the AI draws two")
    assert plan.manual == {"action": "draw", "amount": 2, "player": 1}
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


# ----------------------------------------------------------------------------- gear (CR 818 Equip, 435 Attach)
@pytest.fixture
def honor(db):
    """Same table, but costs are not enforced: the Lee Sin deck has no Order runes for B.F. Sword."""
    deck, _ = parse_deck_text(LEE, db, "lee")
    g = Game(db, [deck, preset("ember_legion", db)], ["human", "ai"], names=["Me", "AI"], seed=5, first_player=0,
             honor_mode=True)
    g.controllers = {1: AIController("normal", 5)}
    rec = Recognizer(db, list(deck.main) + [deck.champion_id, "SFD-161"])
    g.start()
    g.answer(g.pending.id, 0)
    while g.pending is not None and g.pending.kind != "main_action":
        g.answer(g.pending.id, None)
    return g, rec


def test_equip_is_a_real_action(honor):
    g, rec = honor
    apply_plan(g, 0, rec, say(g, rec, "make a ready recruit token"))
    apply_plan(g, 0, rec, say(g, rec, "make a b.f. sword token"))      # Equipment on the board
    sword = next(o for o in g.gear(0))
    assert sword.card.is_equipment
    opts = [o for o in g.main_options(g.players[0]) if o["type"] == "equip"]
    assert opts and opts[0]["object"] == sword.id and opts[0]["text"] == "Equip [order]"
    plan = say(g, rec, "equip the sword to recruit")
    assert plan.kind == "answer" and plan.answer == {"type": "equip", "object": sword.id, "unit": g.units(0)[0].id}
    res = apply_plan(g, 0, rec, plan)
    assert res["applied"] and res["errors"] == [], res
    assert sword.attached_to == g.units(0)[0].id
    assert g.events[-1]["kind"] == "equip"
    # the same words in the other order, and detaching again
    apply_plan(g, 0, rec, say(g, rec, "make a ready stalwart poro token"))
    poro = next(o for o in g.units(0) if "Poro" in o.name)
    plan = say(g, rec, "equip poro with the sword")
    assert plan.kind == "answer" and plan.answer["unit"] == poro.id
    apply_plan(g, 0, rec, plan)
    assert sword.attached_to == poro.id and sword.id in poro.attachments
    plan = say(g, rec, "take the sword off poro")
    assert plan.kind == "manual" and plan.manual == {"action": "detach", "object": sword.id}
    apply_plan(g, 0, rec, plan)
    assert sword.attached_to is None and poro.attachments == []


def test_equip_refused_when_it_cannot_be_paid(vg):
    g, rec = vg
    apply_plan(g, 0, rec, say(g, rec, "make a ready recruit token"))
    apply_plan(g, 0, rec, say(g, rec, "make a b.f. sword token"))
    plan = say(g, rec, "attach b f sword to recruit")
    assert plan.kind == "answer" and plan.answer["type"] == "equip"
    res = apply_plan(g, 0, rec, plan)
    assert not res["applied"] and "cannot pay" in res["say"]


def test_play_gear_on_unit_plays_then_equips(honor):
    g, rec = honor
    apply_plan(g, 0, rec, say(g, rec, "make a ready recruit token"))
    recruit = g.units(0)[0]
    plan = say(g, rec, "play b.f. sword on recruit")
    assert plan.kind == "answer" and plan.answer == {"type": "play", "card_id": "SFD-161"}
    assert plan.then == [{"action": "equip", "card_id": "SFD-161", "unit": recruit.id}]
    res = apply_plan(g, 0, rec, plan)
    assert res["applied"] and res["errors"] == [], res
    sword = next(o for o in g.gear(0) if o.card.id == "SFD-161")
    assert sword.attached_to == recruit.id
    assert "Equipping B.F. Sword to Recruit" in res["say"]
    # plain gear (no Equip keyword) is attached by hand, and says so
    plan = say(g, rec, "play mask of foresight on recruit")
    assert plan.then == [{"action": "attach", "card_id": "OGN-060", "unit": recruit.id}]
    res = apply_plan(g, 0, rec, plan)
    assert res["applied"], res
    assert len(recruit.attachments) == 2
    plan = say(g, rec, "equip the mask to recruit")
    assert plan.kind == "none" and "already attached" in plan.say


def test_rules_vocabulary(vg):
    g, rec = vg
    me, ai = g.players
    mon = next(b for b in g.battlefields if "Monastery" in b.name)
    apply_plan(g, 0, rec, say(g, rec, "make a ready recruit token"))
    apply_plan(g, 0, rec, say(g, rec, "make a ready stalwart poro token"))
    recruit = next(o for o in g.units(0) if "Recruit" in o.name)
    poro = next(o for o in g.units(0) if "Poro" in o.name)

    def do(text):
        plan = say(g, rec, text)
        assert plan.kind == "manual", (text, plan.kind, plan.say)
        res = apply_plan(g, 0, rec, plan)
        assert res["applied"] and res["errors"] == [], (text, res)
        return plan.manual

    assert do("recruit takes 2 damage") == {"action": "deal", "amount": 2, "object": recruit.id} and recruit.damage == 2
    assert do("recruit has 1 damage")["action"] == "set_damage" and recruit.damage == 1
    assert do("recruit gains tank this turn") == {"action": "keyword", "keyword": "tank", "duration": "turn", "object": recruit.id}
    assert g.has_keyword(recruit, "tank")
    do("stun recruit"); assert recruit.stunned
    do("recruit is no longer stunned"); assert not recruit.stunned
    do("buff poro"); assert poro.buffs == 1
    do("spend the buff on poro"); assert poro.buffs == 0
    assert do("I control the monastery") == {"action": "control", "battlefield": mon.id, "player": 0} and mon.controller == 0
    do("the AI takes monastery"); assert mon.controller == 1
    do("nobody holds the monastery"); assert mon.controller is None
    do("the monastery is mine"); assert mon.controller == 0
    hand_ai = len(ai.hand)
    do("the AI draws 2"); assert len(ai.hand) == hand_ai + 2
    do("the AI discards 1"); assert len(ai.hand) == hand_ai + 1
    trash = len(me.trash)
    do("mill 2"); assert len(me.trash) == trash + 2
    runes = len(me.runes)
    do("channel 2"); assert len(me.runes) == runes + 2
    do(f"exhaust {len(me.runes)} runes"); assert all(r.exhausted for r in me.runes)
    do("ready 1 rune"); assert sum(not r.exhausted for r in me.runes) == 1
    do("ready my runes"); assert all(not r.exhausted for r in me.runes)
    do("I gain 2 XP"); assert me.xp == 2
    do("return poro to my hand"); assert not poro.on_board and poro.zone.value == "hand"
    plan = say(g, rec, "banish recruit")
    assert plan.kind == "manual" and plan.manual["action"] == "banish" and plan.confirm
    apply_plan(g, 0, rec, plan)
    assert recruit.zone.value == "gone"            # tokens cease to exist
    assert say(g, rec, "I shuffle my deck").kind == "ui"
    assert say(g, rec, "put 2 damage on poro").kind == "none"  # poro is in hand now: not on the board
