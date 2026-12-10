from riftbound.engine.decks import validate_deck
from riftbound.engine.objects import BASE, Zone
from riftbound.engine.payment import plan_payment
from tests.conftest import drive, make_game, skip_to_main


def test_setup_and_first_turn(game):
    pr = skip_to_main(game)
    me, ai = game.players
    assert pr.kind == "main_action" and pr.player == 0
    assert len(game.battlefields) == 2
    assert me.hand_size if hasattr(me, "hand_size") else len(me.hand) == 5   # 4 + draw
    assert len(me.runes) == 2 and len(ai.runes) == 0


def test_second_player_channels_three(game):
    pr = skip_to_main(game)
    pr = drive(game, [{"type": "end_turn"}])
    # AI took its turn; now it's our turn 3 (or we're being asked to react)
    ai = game.players[1]
    assert any(e["kind"] == "channel" and e["player"] == 1 and "3 rune" in e["text"] for e in game.events)
    assert len(ai.runes) + len(ai.rune_deck) == 12 and len(ai.runes) <= 3   # some may have been recycled to pay
    assert game.turn_number >= 2


def test_declared_play_pays_runes(game):
    skip_to_main(game)
    me = game.players[0]
    # Ember Recruit costs [1]; with two Fury runes Accelerate ([1][R] more) is also affordable - decline it
    drive(game, [{"type": "play", "card_id": "TEST-003"}, False])
    units = [o for o in game.units(0)]
    assert [u.name for u in units] == ["Ember Recruit"]
    assert units[0].exhausted and units[0].location == BASE
    assert sorted(r.exhausted for r in me.runes) == [False, True]   # one rune exhausted for the energy
    assert len(me.rune_deck) == 10                                   # nothing recycled
    assert len(me.hand) == 4                                         # a placeholder was consumed


def test_one_rune_pays_energy_and_power(game):
    """CR 164.2: exhaust a rune for [1], then recycle that same rune for its power."""
    skip_to_main(game)
    me = game.players[0]
    assert len(me.runes) == 2
    plan = plan_payment(me, 2, ["fury"])                 # a 2-cost Fury card on turn one
    assert plan is not None and len(plan.exhaust) == 2 and len(plan.recycle) == 1
    assert plan.recycle[0] in plan.exhaust
    assert plan_payment(me, 2, ["fury", "fury"]) is not None    # both runes double up
    assert plan_payment(me, 3, ["fury"]) is None                # but energy still needs a ready rune each
    assert plan_payment(me, 1, ["calm"]) is None                # and power needs the right domain


def test_cannot_afford(game):
    skip_to_main(game)
    drive(game, [{"type": "play", "card_id": "TEST-007"}])   # Pyre Giant costs 5
    assert game.units(0) == []
    assert any(e["kind"] == "error" for e in game.events)


def test_payment_planner(db, game):
    skip_to_main(game)
    me = game.players[0]
    plan = plan_payment(me, 1, ["fury"])
    # one rune exhausted for the energy, one rune recycled for the Fury power
    assert plan is not None and len(plan.exhaust) == 1 and len(plan.recycle) == 1
    assert plan_payment(me, 3, []) is None


def test_move_and_conquer_empty_battlefield(db):
    g = make_game(db, seed=3)
    skip_to_main(g)
    drive(g, [{"type": "play", "card_id": "TEST-003"}, {"type": "end_turn"}])
    # back on our turn 3, the recruit is ready: move it to a battlefield the AI does not hold
    pr = g.pending
    while pr and pr.kind != "main_action":
        pr = g.answer(pr.id, {"type": "pass"} if pr.kind in ("reaction", "showdown") else True)
    unit = next(u for u in g.units(0) if u.name == "Ember Recruit")
    target = next(b for b in g.battlefields if not g.units(1, b.id) and b.controller != 0)
    pts = g.players[0].points
    pr = g.answer(pr.id, {"type": "move", "units": [unit.id], "to": target.id})
    while pr and pr.kind in ("reaction", "showdown", "yes_no"):
        pr = g.answer(pr.id, {"type": "pass"} if pr.kind != "yes_no" else True)
    assert target.controller == 0
    assert g.players[0].points == pts + 1
    assert unit.exhausted


def test_combat_damage_and_tank(db):
    g = make_game(db, seed=4)
    skip_to_main(g)
    me, ai = g.players
    bf = g.battlefields[0]
    # Hand-place units to script a fight: AI has a 2M and a 3M Tank at bf, we attack with 6M total.
    tank = g._new_obj(db.get("TEST-005"), 1, Zone.BOARD); tank.location = bf.id            # Ash Vanguard, Tank
    small = g._new_obj(db.get("TEST-003"), 1, Zone.BOARD); small.location = bf.id          # 1M recruit
    bf.controller = 1
    a1 = g._new_obj(db.get("TEST-007"), 0, Zone.BOARD); a1.location = BASE                 # Pyre Giant
    pr = g.pending
    pr = g.answer(pr.id, {"type": "move", "units": [a1.id], "to": bf.id})
    while pr and pr.kind in ("reaction", "showdown", "choose"):
        if pr.kind == "choose":   # Pyre Giant's attack trigger: "deal 2 to an enemy unit here"
            pr = g.answer(pr.id, [small.id])
        else:
            pr = g.answer(pr.id, {"type": "pass"})
    if pr and pr.kind == "assign_damage":
        # Tank must come first: assign everything following the suggested order
        pr = g.answer(pr.id, {})
    assert tank.zone == Zone.TRASH, "Tank must absorb damage first and die"
    texts = " ".join(e["text"] for e in g.events)
    assert "Combat at" in texts


def test_burn_out_gives_point(game):
    skip_to_main(game)
    me, ai = game.players
    me.deck.clear()
    pts = ai.points
    list(game.draw(me, 1))
    assert ai.points == pts + 1


def test_final_point_rule(db):
    g = make_game(db, seed=7)
    skip_to_main(g)
    me = g.players[0]
    me.points = g.victory - 1
    bf = g.battlefields[0]
    hand = len(me.hand)
    list(g.score(me, bf, "conquer"))          # only one battlefield scored this turn
    assert me.points == g.victory - 1 and len(me.hand) == hand + 1
    list(g.score(me, g.battlefields[1], "conquer"))  # now every battlefield scored -> point
    assert me.points == g.victory


def test_deck_validation(db):
    from riftbound.ai.decks import PRESETS
    assert validate_deck(PRESETS["ember_legion"], db, strict=False) == []
    bad = PRESETS["ember_legion"]
    bad2 = type(bad)(**{**bad.__dict__, "runes": {"RUNE-FURY": 11}})
    assert any("rune" in p for p in validate_deck(bad2, db, strict=True))


def test_ai_selfplay_finishes(db):
    from riftbound.ai.decks import preset
    from riftbound.ai.opponent import AIController
    from riftbound.engine.game import Game
    for seed in range(3):
        g = Game(db, [preset("ember_legion", db), preset("tidecaller", db)], ["ai", "ai"], seed=seed)
        g.controllers = {0: AIController("hard", seed), 1: AIController("easy", seed)}
        assert g.start() is None
        assert g.winner in (0, 1) and g.turn_number < 60


def test_failed_declared_play_keeps_hand_count(game):
    skip_to_main(game)
    me = game.players[0]
    n = len(me.hand)
    for _ in range(3):
        drive(game, [{"type": "play", "card_id": "TEST-007"}])   # unaffordable Pyre Giant
    assert len(me.hand) == n
    assert all(not o.known for o in me.hand)
