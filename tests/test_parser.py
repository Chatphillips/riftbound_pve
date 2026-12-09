from riftbound.cards.parser import parse_card_text, parse_resource_cost
from riftbound.cards.schema import AbilityKind, Card, CardType, Domain, Trigger


def mk(text, **kw):
    c = Card(id="X-1", name="X", type=kw.pop("type", CardType.UNIT), text=text, domains=[Domain.FURY], **kw)
    parse_card_text(c)
    return c


def test_resource_cost():
    assert parse_resource_cost("[2][R]", [Domain.FURY]) == (2, ["fury"], False)
    assert parse_resource_cost("[E]", [Domain.FURY]) == (0, [], True)
    assert parse_resource_cost("[1][A][A]", []) == (1, ["any", "any"], False)


def test_keywords_and_triggers():
    c = mk("[Assault 2]\n[Tank]\nWhen I conquer, draw 1.")
    assert c.keywords["assault"] == 2 and c.keywords["tank"] is True
    trig = [a for a in c.abilities if a.kind == AbilityKind.TRIGGERED]
    assert trig and trig[0].trigger == Trigger.CONQUER and trig[0].instructions[0].action == "draw"
    assert c.ai_playable


def test_spell_effect():
    c = mk("[Reaction]\nDeal 3 damage to an enemy unit.", type=CardType.SPELL)
    eff = [a for a in c.abilities if a.kind == AbilityKind.EFFECT]
    assert eff and eff[0].instructions[0].action == "deal"
    assert eff[0].instructions[0].amount == 3
    assert eff[0].instructions[0].target.owner == "enemy"
    assert c.has_keyword("reaction")


def test_unparseable_is_manual():
    c = mk("Whenever the moon is full, do something unusual to a battlefield.")
    assert not c.ai_playable
    assert any(a.manual for a in c.abilities)


def test_seed_cards_mostly_parse(db):
    bad = [c.id for c in db.cards.values() if c.set_code == "TEST" and not c.ai_playable]
    assert bad == [], f"demo cards must be AI playable: {bad}"


def test_api_symbol_format():
    """Text as the community card API writes it (emoji-style symbols, <br />)."""
    c = mk(":rb_exhaust:: [Action] &gt; Give a friendly unit +1 :rb_might: this turn.<br />"
           "[Reaction][&gt;] :rb_energy_1::rb_rune_fury:: [Add] :rb_energy_2:.")
    assert len(c.abilities) == 2
    a, b = c.abilities
    assert a.kind == AbilityKind.ACTIVATED and a.cost.exhaust_self and "action" in a.permissions
    assert a.instructions[0].action == "might"
    assert b.kind == AbilityKind.ACTIVATED and b.cost.energy == 1 and b.cost.power == ["fury"]
    assert b.instructions[0].action == "add" and "reaction" in b.permissions
    assert c.ai_playable


def test_card_view_handles_own_power():
    c = Card(id="X-2", name="Dual", type=CardType.SPELL, domains=[Domain.MIND, Domain.BODY])
    c.cost.energy, c.cost.power = 3, ["own"]
    assert str(c.cost) == "[3][C]"
