"""The Riftbound rules engine.

The whole game is one Python generator (:meth:`Game._run`). Whenever a human
has to decide something the generator yields a :class:`Prompt`; the web layer
shows it and later calls :meth:`Game.answer`. AI players answer synchronously
inside the generator through their controller, so the generator never yields
for them.

This is a faithful-but-pragmatic implementation of the Core Rules for the
1v1 Duel mode: turn structure (CR 314-317), cleanups (CR 318), the chain with
reaction windows (CR 327-340), showdowns (CR 341-348), playing cards
(CR 349-359), standard moves (CR 144), combat (CR 461-468), scoring
(CR 469-474) and the common keywords (CR 800). Edge-case layering and
replacement-effect ordering are simplified.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any, Generator, Optional

from ..cards.database import CardDatabase
from ..cards.schema import (ANY_POWER, Ability, AbilityKind, Card, CardType, Domain,
                            Instruction, TargetSpec, Trigger)
from .decks import DeckList
from .objects import BASE, Battlefield, GameObject, Player, Prompt, Zone
from .payment import PaymentPlan, apply_payment, plan_payment, recycle_rune

VICTORY_SCORE = 8  # CR 194.3

UNKNOWN_CARD = Card(id="UNKNOWN", name="Unknown card", type=CardType.SPELL)


@dataclass
class ChainItem:
    """A spell, activated ability or triggered ability on the chain (CR 329)."""
    kind: str                          # "spell" | "ability" | "trigger"
    controller: int
    source: Optional[GameObject]       # the card/permanent it came from
    instructions: list[Instruction]
    ability: Optional[Ability] = None
    chosen: dict[int, list[int]] = field(default_factory=dict)   # instruction idx -> object ids
    context: dict[str, Any] = field(default_factory=dict)        # here, repeat, played_from...
    permissions: set[str] = field(default_factory=set)
    label: str = ""
    id: int = 0

    def view(self) -> dict:
        return {"id": self.id, "kind": self.kind, "controller": self.controller,
                "label": self.label, "source": self.source.view() if self.source else None}


@dataclass
class Showdown:
    bf: Battlefield
    focus: int
    is_combat: bool
    attacker: Optional[int] = None
    defender: Optional[int] = None
    consecutive_passes: int = 0
    attack_triggered: set[int] = field(default_factory=set)


class GameOver(Exception):
    pass


class IllegalAction(Exception):
    pass


Gen = Generator[Prompt, Any, Any]


class Game:
    def __init__(self, db: CardDatabase, decks: list[DeckList], kinds: list[str],
                 names: list[str] | None = None, seed: int | None = None,
                 first_player: int | None = None, victory_score: int = VICTORY_SCORE,
                 honor_mode: bool = False):
        self.db = db
        self.rng = random.Random(seed)
        self.victory = victory_score
        self.players: list[Player] = []
        self.objects: dict[int, GameObject] = {}
        self.battlefields: list[Battlefield] = []
        self.chain: list[ChainItem] = []
        self.showdown: Optional[Showdown] = None
        self.turn_number = 0
        self.turn = 0
        self.phase = "setup"
        self.winner: Optional[int] = None
        self.events: list[dict] = []
        self.pending: Optional[Prompt] = None
        self.controllers: dict[int, Any] = {}
        self._gen: Optional[Gen] = None
        self._first_player = first_player
        self._decks = decks
        self._chain_ids = 0
        self.needs_cleanup = False
        names = names or [f"Player {i + 1}" for i in range(len(decks))]
        for i, (deck, kind) in enumerate(zip(decks, kinds)):
            p = Player(idx=i, name=names[i], kind=kind, honor_mode=honor_mode and kind == "human")
            p.hand_known = kind == "ai"
            self.players.append(p)
            self._build_player(p, deck)

    # ------------------------------------------------------------------ setup
    def _new_obj(self, card: Card, owner: int, zone: Zone, known: bool = True) -> GameObject:
        o = GameObject(card=card, owner=owner, controller=owner, zone=zone, known=known)
        self.objects[o.id] = o
        return o

    def _build_player(self, p: Player, deck: DeckList) -> None:
        legend = self.db.get(deck.legend_id)
        champ = self.db.get(deck.champion_id)
        p.legend = self._new_obj(legend, p.idx, Zone.LEGEND)
        p.legend.zone = Zone.LEGEND
        p.champion_zone = self._new_obj(champ, p.idx, Zone.CHAMPION)
        p.deck_list = dict(deck.main)
        for cid, n in deck.main.items():
            card = self.db.get(cid)
            for _ in range(n):
                if p.kind == "ai":
                    p.deck.append(self._new_obj(card, p.idx, Zone.DECK))
                else:
                    # Physical player: we only track the deck as a count.
                    p.deck.append(self._new_obj(UNKNOWN_CARD, p.idx, Zone.DECK, known=False))
        for cid, n in deck.runes.items():
            card = self.db.get(cid)
            for _ in range(n):
                p.rune_deck.append(self._new_obj(card, p.idx, Zone.RUNE_DECK))
        self.rng.shuffle(p.deck)
        self.rng.shuffle(p.rune_deck)
        p._battlefield_cards = [self.db.get(b) for b in deck.battlefield_ids]  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ driving
    def start(self) -> Optional[Prompt]:
        self._gen = self._run()
        return self._advance(None)

    def answer(self, prompt_id: int, answer: Any) -> Optional[Prompt]:
        if self.pending is None or self.pending.id != prompt_id:
            raise IllegalAction("no such pending prompt")
        return self._advance(answer)

    def _advance(self, answer: Any) -> Optional[Prompt]:
        assert self._gen is not None
        try:
            self.pending = self._gen.send(answer) if answer is not None or self.pending else next(self._gen)
        except StopIteration:
            self.pending = None
        except GameOver:
            self.pending = None
        return self.pending

    def ask(self, player: int, prompt: Prompt) -> Gen:
        """Ask ``player`` to decide. AI answers at once; humans make us yield."""
        p = self.players[player]
        if p.is_ai:
            ctrl = self.controllers.get(player)
            if ctrl is None:
                raise RuntimeError("AI player has no controller")
            return ctrl.decide(self, prompt)
        ans = yield prompt
        return ans

    # ------------------------------------------------------------------ logging
    def log(self, text: str, **data: Any) -> None:
        if data.get("card_id") and "card_text" not in data:
            # so the UI can show the card (image + what it does) next to "X plays Y"
            card = self.db.get(data["card_id"])
            if card is not None:
                data["card_text"] = card.text
                data["card_image"] = card.image
        self.events.append({"n": len(self.events), "turn": self.turn_number,
                            "player": self.turn, "text": text, **data})

    def other(self, idx: int) -> int:
        return 1 - idx

    # ------------------------------------------------------------------ queries
    def board(self) -> list[GameObject]:
        """Units, gear and runes on the board (battlefield cards are tracked separately)."""
        return [o for o in self.objects.values()
                if o.zone == Zone.BOARD and o.card.type != CardType.BATTLEFIELD]

    def units(self, controller: int | None = None, location: str | None = None) -> list[GameObject]:
        return [o for o in self.board() if o.is_unit
                and (controller is None or o.controller == controller)
                and (location is None or o.location == location)]

    def gear(self, controller: int | None = None) -> list[GameObject]:
        return [o for o in self.board() if o.is_gear and (controller is None or o.controller == controller)]

    def bf_by_id(self, bf_id: str) -> Optional[Battlefield]:
        for b in self.battlefields:
            if b.id == bf_id:
                return b
        return None

    def bf_of(self, obj: GameObject) -> Optional[Battlefield]:
        return self.bf_by_id(obj.location) if obj.at_battlefield else None

    def obj(self, oid: int) -> GameObject:
        o = self.objects.get(int(oid))
        if o is None:
            raise IllegalAction(f"unknown object {oid}")
        return o

    # --- continuous effects -------------------------------------------------
    def keyword(self, o: GameObject, kw: str) -> Any:
        """Effective keyword value (printed + granted + static from others)."""
        val = o.card.keywords.get(kw)
        total = val if isinstance(val, int) and not isinstance(val, bool) else (1 if val else 0)
        has = bool(val)
        for m in o.mods:
            if m.kind == "keyword" and m.keyword == kw:
                has = True
                total += m.value if isinstance(m.value, int) and not isinstance(m.value, bool) else 1
        for src, ins in self._static_instructions("static_keyword"):
            if ins.value["keyword"] == kw and self._static_applies(src, ins, o):
                has = True
                v = ins.value.get("value")
                total += v if isinstance(v, int) and not isinstance(v, bool) else 1
        for att in o.attachments:
            a = self.objects.get(att)
            if a:
                for ab in a.card.effect_abilities:
                    if ab.kind == AbilityKind.KEYWORD and ab.keyword == kw:
                        has = True
                        total += ab.keyword_value if isinstance(ab.keyword_value, int) else 1
        if not has:
            return 0
        return total if total else True

    def has_keyword(self, o: GameObject, kw: str) -> bool:
        return bool(self.keyword(o, kw))

    def flag(self, o: GameObject, name: str) -> bool:
        """Static text flags such as no_combat_damage (from the card or granted by others)."""
        for src, ins in self._static_instructions("static_flag"):
            if ins.value.get("flag") == name and self._static_applies(src, ins, o):
                return True
        return False

    def combat_might(self, o: GameObject) -> int:
        """What a unit contributes to combat damage (CR 467.2.a): 0 if stunned or flagged."""
        if o.stunned or self.flag(o, "no_combat_damage"):
            return 0
        return max(0, self.might(o))

    def might(self, o: GameObject) -> int:
        if not o.is_unit or o.card.might is None:
            return 0
        m = o.card.might + o.buffs
        for mod in o.mods:
            if mod.kind == "might":
                m += mod.value
        for att in o.attachments:
            a = self.objects.get(att)
            if a and a.card.might_bonus:
                m += a.card.might_bonus
        for src, ins in self._static_instructions("static_might"):
            if self._static_applies(src, ins, o):
                m += ins.amount
        if o.designation == "attacker":
            v = self.keyword(o, "assault")
            m += v if isinstance(v, int) else 0
        if o.designation == "defender":
            v = self.keyword(o, "shield")
            m += v if isinstance(v, int) else 0
        return m

    def _static_instructions(self, action: str):
        for src in list(self.board()) + [b.obj for b in self.battlefields] + \
                [p.legend for p in self.players if p.legend]:
            for ab in self._abilities_of(src):
                if ab.manual:
                    continue
                for ins in ab.instructions:
                    if ins.action == action:
                        yield src, ins

    def _abilities_of(self, src: GameObject) -> list[Ability]:
        abs_ = list(src.card.abilities)
        for att in src.attachments:
            a = self.objects.get(att)
            if a:
                abs_ += a.card.effect_abilities
        return [a for a in abs_ if self._dependent_active(src, a)]

    def _dependent_active(self, src: GameObject, ab: Ability) -> bool:
        if not ab.dependent_on:
            return True
        p = self.players[src.controller]
        if ab.dependent_on == "legion":
            return p.cards_finalized_this_turn >= 1
        if ab.dependent_on.startswith("level:"):
            return p.xp >= int(ab.dependent_on.split(":")[1])
        if ab.dependent_on == "empowered":
            return src.empowered
        return True

    def _static_applies(self, src: GameObject, ins: Instruction, target: GameObject) -> bool:
        who = ins.value["who"]
        if ins.condition and not self._condition(src, ins.condition):
            return False
        if src.card.type == CardType.BATTLEFIELD:
            bf = next((b for b in self.battlefields if b.obj is src), None)
            if who.startswith("units here") or who.startswith("unit here"):
                return bf is not None and target.is_unit and target.location == bf.id
            return False
        if who == "i":
            return target is src
        if not target.is_unit:
            return False
        if "friendly" in who and target.controller != src.controller:
            return False
        if "other" in who and target is src:
            return False
        if "here" in who or "at my battlefield" in who:
            return src.at_battlefield and target.location == src.location
        if "at battlefields" in who:
            return target.at_battlefield
        return "friendly" in who or who.startswith("units")

    def _condition(self, src: GameObject, cond: str) -> bool:
        c = cond.lower().strip().rstrip(".").replace("i'm", "i am").replace("i’m", "i am")
        if "at a battlefield" in c:
            return src.at_battlefield
        if "alone" in c:
            return src.at_battlefield and len(self.units(src.controller, src.location)) == 1
        if "attacking or defending" in c or "in combat" in c:
            return src.designation is not None
        if "attacking" in c:
            return src.designation == "attacker"
        if "defending" in c:
            return src.designation == "defender"
        if "mighty" in c:
            return self.might(src) >= 5
        if "exhausted" in c:
            return src.exhausted
        if "ready" in c:
            return not src.exhausted
        if "buffed" in c:
            return src.buffs > 0
        import re
        m = re.search(r"(\d+) or more cards in", c)
        if m:
            return len(self.players[src.controller].hand) >= int(m.group(1))
        return True  # unsupported conditions were flagged manual by the parser

    def lethal(self, o: GameObject) -> bool:
        """CR 142.4.b – non-zero damage >= might (treat negative might as 0)."""
        return o.damage > 0 and o.damage >= max(0, self.might(o))

    # ------------------------------------------------------------------ views
    def _pending_view(self) -> Optional[dict]:
        if self.pending is None:
            return None
        if self.pending.kind == "main_action":
            # Manual corrections (a token, a gear card placed by hand) change what is
            # possible without opening a new prompt: show the options as they are now.
            p = self.players[self.pending.player]
            if not p.is_ai:
                self.pending.options = self.main_options(p)
        return self.pending.view()

    def state_view(self, for_player: int | None = None) -> dict:
        return {
            "turn_number": self.turn_number, "turn_player": self.turn, "phase": self.phase,
            "winner": self.winner, "victory_score": self.victory,
            "players": [p.view(reveal_hand=(for_player == p.idx and p.hand_known)) for p in self.players],
            "battlefields": [b.view() for b in self.battlefields],
            "board": [o.view() | {"might": self.might(o), "keywords": self._keywords_view(o)}
                      for o in self.board()],
            "chain": [c.view() for c in self.chain],
            "showdown": None if not self.showdown else {
                "battlefield": self.showdown.bf.id, "focus": self.showdown.focus,
                "is_combat": self.showdown.is_combat, "attacker": self.showdown.attacker,
                "defender": self.showdown.defender},
            "pending": self._pending_view(),
            "events": self.events[-60:],
        }

    def _keywords_view(self, o: GameObject) -> dict:
        out = {}
        for kw in ("assault", "shield", "tank", "backline", "deflect", "ganking", "hidden",
                   "accelerate", "temporary", "vision", "deathknell", "legion", "ambush",
                   "deploy", "disarm", "hunt"):
            v = self.keyword(o, kw)
            if v:
                out[kw] = v
        return out

    # ================================================================== flow
    def _run(self) -> Gen:
        yield from self._setup()
        while self.winner is None:
            yield from self._take_turn()
        raise GameOver()

    def _setup(self) -> Gen:
        # Battlefields (CR 487.5): each player randomly provides one of three.
        for p in self.players:
            cards = getattr(p, "_battlefield_cards")
            card = self.rng.choice(cards)
            bf = Battlefield(obj=self._new_obj(card, p.idx, Zone.BOARD))
            bf.obj.location = "battlefield_zone"
            self.battlefields.append(bf)
        self.turn = self._first_player if self._first_player is not None else self.rng.randrange(2)
        self.log(f"{self.players[self.turn].name} goes first.", kind="setup")
        for p in self.players:
            yield from self.draw(p, 4, setup=True)
        for i in range(2):
            p = self.players[(self.turn + i) % 2]
            yield from self._mulligan(p)
        self.turn_number = 0

    def _mulligan(self, p: Player) -> Gen:
        if p.is_ai:
            ans = yield from self.ask(p.idx, Prompt("mulligan", p.idx, "Choose up to 2 cards to set aside",
                                                     options=[o.view() for o in p.hand], max=2))
            ids = ans if isinstance(ans, list) else []
        else:
            ans = yield from self.ask(p.idx, Prompt(
                "mulligan", p.idx,
                "Mulligan: set aside up to 2 cards, draw that many, then put the set-aside cards on the "
                "bottom of your deck. How many did you set aside?", options=[], max=2))
            n = int(ans or 0) if not isinstance(ans, list) else len(ans)
            ids = [o.id for o in p.hand[:n]]
        set_aside = [self.obj(i) for i in ids if self.obj(i) in p.hand]
        for o in set_aside:
            p.hand.remove(o)
        yield from self.draw(p, len(set_aside), setup=True)
        self.rng.shuffle(set_aside)
        for o in set_aside:        # CR 117.3 recycle = bottom of the deck
            o.zone = Zone.DECK
            p.deck.append(o)
        p.mulligan_done = True
        if set_aside:
            self.log(f"{p.name} mulligans {len(set_aside)} card(s).", kind="setup")

    # ------------------------------------------------------------------ turn
    def _take_turn(self) -> Gen:
        p = self.players[self.turn]
        self.turn_number += 1
        p.scored_this_turn.clear()
        p.conquered_this_turn.clear()
        p.cards_finalized_this_turn = 0
        self.log(f"--- Turn {self.turn_number}: {p.name} ---", kind="turn")

        # Awaken (CR 315.1)
        self.phase = "awaken"
        for o in self.board():
            if o.controller == p.idx:
                o.exhausted = False
                o.moves_this_turn = 0
                o.once_per_turn_used.clear()
        for r in p.runes:
            r.exhausted = False
        if p.legend:
            p.legend.exhausted = False

        # Beginning (CR 315.2): Temporary kills first (CR 816), then start-of-beginning
        # triggers, then the scoring step (hold).
        self.phase = "beginning"
        temp = [o for o in self.board() if o.controller == p.idx and self.has_keyword(o, "temporary")]
        for o in temp:
            yield from self.kill(o, cause="Temporary")
        yield from self.fire_triggers(Trigger.BEGINNING, player=p.idx)
        yield from self.cleanup()
        for bf in list(self.battlefields):
            if bf.controller == p.idx and self.winner is None:
                yield from self.score(p, bf, "hold")
        yield from self.cleanup()
        if self.winner is not None:
            return

        # Channel (CR 315.3) – second player channels 3 on their first turn (CR 487.7)
        self.phase = "channel"
        n = 2
        if not p.first_turn_done and self.turn_number == 2:
            n = 3
        yield from self.channel(p, n)

        # Draw (CR 315.4)
        self.phase = "draw"
        yield from self.draw(p, 1)

        # Main (CR 316)
        self.phase = "main"
        for pl in self.players:
            pl.pool.empty()
        yield from self.fire_triggers(Trigger.MAIN_START, player=p.idx)
        yield from self.cleanup()
        self._illegal_count = 0
        while self.winner is None:
            yield from self.cleanup()
            if self.winner is not None:
                break
            ans = yield from self.ask(p.idx, Prompt("main_action", p.idx, "Your main phase",
                                                     options=self.main_options(p),
                                                     context={"turn": self.turn_number}))
            done = yield from self._main_action(p, ans)
            if done:
                break

        # Ending (CR 317)
        self.phase = "ending"
        yield from self.fire_triggers(Trigger.END_TURN, player=p.idx)
        yield from self.cleanup()
        for o in self.board():
            o.damage = 0
            o.expire("turn")
            o.stunned = False
            o.prevent = 0
        for pl in self.players:
            pl.pool.empty()
        p.first_turn_done = True
        self.turn = self.other(self.turn)

    # ------------------------------------------------------------------ main phase actions
    def main_options(self, p: Player) -> list[dict]:
        """What the turn player may do right now (for the UI / AI)."""
        opts: list[dict] = []
        ready_units = [o for o in self.units(p.idx) if not o.exhausted]
        if ready_units:
            opts.append({"type": "move", "units": [o.view() for o in ready_units],
                         "destinations": self._destinations(p)})
        for o in self.board():
            if o.controller == p.idx and not o.is_rune:
                for i, ab in enumerate(self._abilities_of(o)):
                    if ab.kind == AbilityKind.ACTIVATED and self._can_activate(p, o, ab):
                        opts.append({"type": "ability", "object": o.id, "index": i, "text": ab.text,
                                     "name": o.name})
        if p.legend:
            for i, ab in enumerate(self._abilities_of(p.legend)):
                if ab.kind == AbilityKind.ACTIVATED and self._can_activate(p, p.legend, ab):
                    opts.append({"type": "ability", "object": p.legend.id, "index": i, "text": ab.text,
                                 "name": p.legend.name})
        for eq in self.gear(p.idx):
            if self.can_equip(p, eq):
                opts.append({"type": "equip", "object": eq.id, "name": eq.name, "text": self.equip_text(eq),
                             "units": [u.id for u in self.units(p.idx) if eq.attached_to != u.id]})
        if p.hand_known:
            for o in p.hand + ([p.champion_zone] if p.champion_zone else []):
                if o.card.is_permanent or o.card.is_spell:
                    opts.append({"type": "play", "object": o.id, "card_id": o.card.id, "name": o.name,
                                 "affordable": self.can_pay_card(p, o.card) and
                                 (not o.card.is_spell or self.spell_playable(p, o.card))})
        else:
            opts.append({"type": "play", "declare": True})
            if p.champion_zone:
                opts.append({"type": "play", "object": p.champion_zone.id, "card_id": p.champion_zone.card.id,
                             "name": p.champion_zone.name, "from": "champion_zone"})
        for bf in self.battlefields:
            if bf.facedown and bf.facedown.controller == p.idx and bf.facedown.hidden_turn < self.turn_number:
                opts.append({"type": "play_facedown", "battlefield": bf.id})
        if any(bf.controller == p.idx and bf.facedown is None for bf in self.battlefields):
            opts.append({"type": "hide"})
        opts.append({"type": "end_turn"})
        return opts

    def _destinations(self, p: Player) -> list[dict]:
        return [{"id": BASE, "name": "Base"}] + [{"id": b.id, "name": b.name} for b in self.battlefields]

    def _main_action(self, p: Player, ans: Any) -> Gen:
        """Returns True when the turn should end."""
        if not isinstance(ans, dict):
            return True
        t = ans.get("type")
        try:
            if t == "end_turn":
                return True
            if t == "move":
                yield from self.standard_move(p, [self.obj(i) for i in ans["units"]], ans["to"])
            elif t == "play":
                obj = self._resolve_play_object(p, ans)
                try:
                    yield from self.play_card(p, obj, ans)
                except IllegalAction:
                    self.undeclare(p, obj)
                    raise
            elif t == "play_facedown":
                bf = self.bf_by_id(ans["battlefield"])
                if not bf or not bf.facedown or bf.facedown.controller != p.idx:
                    raise IllegalAction("no facedown card there")
                yield from self.play_card(p, bf.facedown, ans | {"from_facedown": bf.id})
            elif t == "ability":
                yield from self.activate(p, self.obj(ans["object"]), int(ans["index"]), ans)
            elif t == "equip":
                yield from self.equip(p, self.obj(ans["object"]), ans)
            elif t == "hide":
                yield from self.hide(p, ans)
            elif t == "manual":
                self.apply_manual(p, ans)
            else:
                self.log(f"Unknown action {t}", kind="error")
        except IllegalAction as exc:
            self.log(f"Illegal: {exc}", kind="error", player=p.idx)
            self._illegal_count += 1
            if p.is_ai or self._illegal_count > 50:
                return True   # a confused controller must not loop forever
        return False

    def _resolve_play_object(self, p: Player, ans: dict) -> GameObject:
        if ans.get("object") is not None:
            o = self.obj(ans["object"])
            if o in p.hand or o is p.champion_zone:
                return o
            raise IllegalAction("that card is not in your hand")
        card_id = ans.get("card_id")
        if not card_id:
            raise IllegalAction("no card given")
        card = self.db.resolve(card_id)
        if card is None:
            raise IllegalAction(f"unknown card {card_id}")
        if p.hand_known:
            for o in p.hand:
                if o.card.id == card.id:
                    return o
            raise IllegalAction(f"{card.name} is not in your hand")
        # Physical player: declare a card. Consume an unknown placeholder from the hand.
        if p.champion_zone and p.champion_zone.card.id == card.id and ans.get("from") == "champion_zone":
            return p.champion_zone
        if p.deck_list and card.id not in p.deck_list and not p.honor_mode:
            self.log(f"Note: {card.name} is not in the registered deck list.", kind="warning", player=p.idx)
        # Re-use an earlier declaration of the same card that never got played.
        for o in p.hand:
            if o.known and o.card.id == card.id and getattr(o, "_declared", False):
                return o
        placeholder = next((o for o in p.hand if not o.known), None)
        if placeholder is not None:
            p.hand.remove(placeholder)
            placeholder.zone = Zone.GONE
        o = self._new_obj(card, p.idx, Zone.HAND)
        o._declared = True                      # type: ignore[attr-defined]
        o._took_placeholder = placeholder is not None   # type: ignore[attr-defined]
        p.hand.append(o)
        p.played_from_list[card.id] = p.played_from_list.get(card.id, 0) + 1
        return o

    def undeclare(self, p: Player, o: GameObject) -> None:
        """A declared physical card whose play failed goes back to being an unknown card in hand."""
        if o in p.hand and getattr(o, "_declared", False):
            p.hand.remove(o)
            o.zone = Zone.GONE
            if getattr(o, "_took_placeholder", False):
                p.hand.append(self._new_obj(UNKNOWN_CARD, p.idx, Zone.HAND, known=False))
            p.played_from_list[o.card.id] = max(0, p.played_from_list.get(o.card.id, 1) - 1)

    # ------------------------------------------------------------------ drawing / channeling
    def draw(self, p: Player, n: int, setup: bool = False) -> Gen:
        for _ in range(n):
            if not p.deck:
                yield from self.burn_out(p)
                if not p.deck:
                    continue
            o = p.deck.pop(0)
            o.zone = Zone.HAND
            p.hand.append(o)
        if n and not setup:
            self.log(f"{p.name} draws {n}.", kind="draw", player=p.idx, n=n)

    def burn_out(self, p: Player) -> Gen:
        """CR 432 – recycle trash into deck, an opponent gains 1 point."""
        self.log(f"{p.name} burns out!", kind="burnout", player=p.idx)
        for o in p.trash:
            o.zone = Zone.DECK
            if not p.hand_known and o.known:
                # Physical player's trash goes back as unknown cards.
                o.card = UNKNOWN_CARD
                o.known = False
            p.deck.append(o)
        p.trash.clear()
        self.rng.shuffle(p.deck)
        opp = self.players[self.other(p.idx)]
        opp.points += 1
        self.log(f"{opp.name} gains 1 point (burn out). {opp.points} points.", kind="points", player=opp.idx)
        if opp.points >= self.victory and opp.points > p.points:
            self.winner = opp.idx
            self.log(f"{opp.name} wins!", kind="win")
            raise GameOver()
        yield from ()

    def channel(self, p: Player, n: int, exhausted: bool = False) -> Gen:
        got = []
        for _ in range(n):
            if not p.rune_deck:
                break
            r = p.rune_deck.pop(0)
            r.zone = Zone.BOARD
            r.location = BASE
            r.exhausted = exhausted
            p.runes.append(r)
            got.append(r)
        if got:
            doms = ", ".join(r.card.domains[0].value if r.card.domains else "?" for r in got)
            self.log(f"{p.name} channels {len(got)} rune(s): {doms}.", kind="channel", player=p.idx)
        if got and not p.is_ai and len(set(d for r in p.runes + p.rune_deck for d in r.card.domains)) > 1:
            # Physical player with a multi-domain rune deck: let them correct which domains came up.
            ans = yield from self.ask(p.idx, Prompt(
                "declare_runes", p.idx,
                f"You channel {len(got)} rune(s). The app assumed: {doms}. Tap to correct if your real runes differ.",
                options=[{"id": r.id, "domain": r.card.domains[0].value} for r in got],
                context={"domains": [d.value for d in p.rune_domains()]}))
            if isinstance(ans, list) and len(ans) == len(got):
                for r, dom in zip(got, ans):
                    swap = next((x for x in p.rune_deck if x.card.domains and x.card.domains[0].value == dom), None)
                    if swap is not None and (not r.card.domains or r.card.domains[0].value != dom):
                        p.rune_deck.remove(swap)
                        p.rune_deck.append(r)
                        r.zone, swap.zone = Zone.RUNE_DECK, Zone.BOARD
                        swap.location, swap.exhausted = BASE, exhausted
                        p.runes[p.runes.index(r)] = swap

    # ------------------------------------------------------------------ costs
    def card_cost(self, p: Player, card: Card, obj: GameObject | None = None, opts: dict | None = None,
                  targets: list[GameObject] | None = None) -> tuple[int, list[str]]:
        """Total cost (CR 356) for playing ``card`` with the given options."""
        opts = opts or {}
        energy, power = card.cost.energy, list(card.cost.power)
        if opts.get("from_facedown"):
            energy, power = 0, []
        # [C] placeholders for multi-domain cards: any of the card's domains.
        power = self.power_for(p, card, power)
        if opts.get("accelerate") and card.has_keyword("accelerate"):
            energy += 1
            power.append(card.domains[0].value if len(card.domains) == 1 else ANY_POWER)
        if opts.get("repeat") and card.has_keyword("repeat"):
            rc = card.keywords["repeat"]
            energy += rc.get("energy", 0)
            power += rc.get("power", [])
        # Discounts: "I cost [N] less" passives (Legion etc.)
        for ab in card.abilities:
            if ab.kind == AbilityKind.PASSIVE and not ab.manual:
                for ins in ab.instructions:
                    if ins.action == "cost_less":
                        if obj is not None and not self._dependent_active_card(p, ab):
                            continue
                        if obj is None and not self._dependent_active_card(p, ab):
                            continue
                        energy = max(0, energy - int(ins.amount))
        # Deflect (CR 809): +X power of any domain per targeted deflecting enemy object
        for t in targets or []:
            if t.controller != p.idx:
                d = self.keyword(t, "deflect")
                if d:
                    power += [ANY_POWER] * (d if isinstance(d, int) else 1)
        return energy, power

    def _dependent_active_card(self, p: Player, ab: Ability) -> bool:
        if ab.dependent_on == "legion":
            return p.cards_finalized_this_turn >= 1
        if ab.dependent_on and ab.dependent_on.startswith("level:"):
            return p.xp >= int(ab.dependent_on.split(":")[1])
        return not ab.dependent_on or ab.dependent_on == "empowered" and False

    def power_for(self, p: Player, card: Card, power: list[str]) -> list[str]:
        """Resolve [C] ("own": any of the card's domains) against the player's runes."""
        out = []
        have = {d.value for d in p.rune_domains()}
        for x in power:
            if x == "own":
                doms = [d.value for d in card.domains]
                match = [d for d in doms if d in have]
                out.append(ANY_POWER if len(match) != 1 else match[0])
            else:
                out.append(x)
        return out

    def can_pay_card(self, p: Player, card: Card, opts: dict | None = None) -> bool:
        e, pw = self.card_cost(p, card, None, opts)
        return p.honor_mode or plan_payment(p, e, pw) is not None

    def pay(self, p: Player, energy: int, power: list[str], what: str) -> Gen:
        if energy == 0 and not power:
            return True
        if p.honor_mode:
            self.log(f"{p.name} pays {energy} energy + {len(power)} power for {what} (honor mode).",
                     kind="pay", player=p.idx)
            return True
        plan = plan_payment(p, energy, power)
        if plan is None:
            raise IllegalAction(f"cannot pay {energy} energy + {len(power)} power for {what}")
        apply_payment(p, plan)
        self.log(f"{p.name} pays for {what}: {plan.describe()}.", kind="pay", player=p.idx, plan=plan.view())
        yield from ()
        return True

    # ------------------------------------------------------------------ playing cards (CR 349-359)
    def timing_ok(self, p: Player, card: Card, opts: dict) -> tuple[bool, str]:
        """CR 307-310 state checks. Returns (ok, reason)."""
        has_reaction = card.has_keyword("reaction") or card.has_keyword("quick-draw") or bool(opts.get("from_facedown"))
        if opts.get("ambush") and card.has_keyword("ambush"):
            has_reaction = True
        has_action = card.has_keyword("action") or has_reaction
        if self.chain:                       # Closed state: Reaction only
            return (has_reaction, "needs [Reaction] while the chain is open")
        if self.showdown:                    # Showdown open: Action or Reaction
            if self.showdown.focus != p.idx:
                return (False, "you do not have Focus")
            return (has_action, "needs [Action] or [Reaction] during a showdown")
        if self.turn != p.idx or self.phase != "main":
            return (has_reaction, "not your main phase")
        return (True, "")

    def play_card(self, p: Player, obj: GameObject, opts: dict | None = None) -> Gen:
        opts = dict(opts or {})
        card = obj.card
        ok, why = self.timing_ok(p, card, opts)
        if not ok and not p.honor_mode:
            raise IllegalAction(f"{card.name}: {why}")
        from_facedown = opts.get("from_facedown")
        here_bf = self.bf_by_id(from_facedown) if from_facedown else None

        # --- 2. choices --------------------------------------------------
        location = None
        if card.is_unit:
            location = yield from self._choose_unit_location(p, card, opts, here_bf)
        elif card.is_gear:
            location = here_bf.id if here_bf else BASE
        # optional additional costs
        if card.has_keyword("accelerate") and "accelerate" not in opts:
            if card.is_unit:
                e, pw = self.card_cost(p, card, obj, opts | {"accelerate": True})
                if p.honor_mode or plan_payment(p, e, pw) is not None:
                    ans = yield from self.ask(p.idx, Prompt("yes_no", p.idx,
                                                             f"Pay Accelerate [1][C] so {card.name} enters ready?",
                                                             context={"card_id": card.id, "optional_cost": "accelerate"}))
                    opts["accelerate"] = bool(ans)
        if card.has_keyword("repeat") and "repeat" not in opts:
            e, pw = self.card_cost(p, card, obj, opts | {"repeat": True})
            if p.honor_mode or plan_payment(p, e, pw) is not None:
                ans = yield from self.ask(p.idx, Prompt("yes_no", p.idx, f"Pay Repeat cost for {card.name}?",
                                                         context={"card_id": card.id, "optional_cost": "repeat"}))
                opts["repeat"] = bool(ans)

        # Spell / play-effect targets are chosen now (CR 355.5). Permanent play
        # triggers choose when the trigger is finalized, after the unit enters.
        item = ChainItem(kind="spell" if card.is_spell else "permanent", controller=p.idx, source=obj,
                         instructions=[], label=card.name)
        item.id = self._next_chain_id()
        item.context["here"] = here_bf.id if here_bf else (location if location and location != BASE else None)
        item.context["from_facedown"] = from_facedown
        item.context["repeat"] = 2 if opts.get("repeat") else 1
        all_targets: list[GameObject] = []
        if card.is_spell:
            for ab in card.abilities:
                if ab.kind == AbilityKind.EFFECT:
                    item.instructions += ab.instructions
            if not item.instructions and any(a.manual for a in card.abilities):
                item.context["manual"] = True
            chosen_ok = yield from self._choose_targets_for(item, restrict_bf=here_bf)
            if not chosen_ok:
                raise IllegalAction(f"{card.name} has no legal targets")
            all_targets = self._object_targets(item)

        # --- 3/4. cost ---------------------------------------------------
        energy, power = self.card_cost(p, card, obj, opts, all_targets)
        yield from self.pay(p, energy, power, card.name)

        # --- 6. finalize -----------------------------------------------
        self._leave_hand(p, obj, here_bf)
        p.cards_finalized_this_turn += 1
        obj.played_turn = self.turn_number
        if card.is_permanent:
            yield from self._enter_board(p, obj, location or BASE, opts)
        else:
            obj.zone = Zone.CHAIN
            self.chain.append(item)
            self.log(f"{p.name} plays {card.name}.", kind="play", player=p.idx, card_id=card.id,
                     targets=[t.name for t in all_targets])
            yield from self.resolve_chain()
        self.needs_cleanup = True

    def _next_chain_id(self) -> int:
        self._chain_ids += 1
        return self._chain_ids

    def _leave_hand(self, p: Player, obj: GameObject, here_bf: Optional[Battlefield]) -> None:
        if obj in p.hand:
            p.hand.remove(obj)
        elif obj is p.champion_zone:
            p.champion_zone = None
        elif here_bf is not None and here_bf.facedown is obj:
            here_bf.facedown = None
            obj.known = True

    def _choose_unit_location(self, p: Player, card: Card, opts: dict, here_bf: Optional[Battlefield]) -> Gen:
        if here_bf is not None:
            return here_bf.id
        valid = [{"id": BASE, "name": "Base"}]
        for bf in self.battlefields:
            if bf.controller == p.idx:
                valid.append({"id": bf.id, "name": bf.name})
            elif card.has_keyword("ambush") and self.units(p.idx, bf.id):
                valid.append({"id": bf.id, "name": f"{bf.name} (Ambush)"})
        want = opts.get("location")
        if want is not None:
            if any(v["id"] == want for v in valid) or p.honor_mode:
                if want != BASE and card.has_keyword("ambush") and self.bf_by_id(want) and \
                        self.bf_by_id(want).controller != p.idx:
                    opts["ambush"] = True
                return want
            raise IllegalAction("illegal location for that unit")
        if len(valid) == 1:
            return BASE
        ans = yield from self.ask(p.idx, Prompt("choose", p.idx, f"Where does {card.name} enter?",
                                                 options=valid, min=1, max=1,
                                                 context={"choice": "location", "card_id": card.id}))
        loc = ans[0] if isinstance(ans, list) else ans
        if not any(v["id"] == loc for v in valid):
            loc = BASE
        bf = self.bf_by_id(loc)
        if bf and bf.controller != p.idx:
            opts["ambush"] = True
        return loc

    def _enter_board(self, p: Player, obj: GameObject, location: str, opts: dict) -> Gen:
        card = obj.card
        obj.zone = Zone.BOARD
        obj.controller = p.idx
        obj.location = location
        enters_ready = bool(opts.get("accelerate")) or card.is_gear
        for ab in card.abilities:
            if any(i.action == "enter_ready" for i in ab.instructions):
                enters_ready = True
            if any(i.action == "enter_exhausted" for i in ab.instructions):
                enters_ready = False
        obj.exhausted = not enters_ready
        if card.is_gear and card.has_keyword("deploy") and location == BASE:
            # Deploy gear must be played to a battlefield: default to the first BF we control, else first BF.
            bf = next((b for b in self.battlefields if b.controller == p.idx), self.battlefields[0])
            obj.location = bf.id
        self.log(f"{p.name} plays {card.name} to {self._loc_name(obj.location)}"
                 f"{' (ready)' if enters_ready and card.is_unit else ''}.",
                 kind="play", player=p.idx, card_id=card.id, object=obj.id)
        if obj.at_battlefield:
            self._apply_contested(self.bf_by_id(obj.location), p.idx)
        # Keyworded play triggers
        if card.has_keyword("vision"):
            yield from self.predict(p, 1)
        # Play triggers (CR 383.4.a)
        yield from self.fire_triggers(Trigger.PLAY, source=obj)
        if card.has_keyword("quick-draw") and card.is_equipment:
            yield from self._attach_prompt(p, obj)
        for ab in card.abilities:
            if ab.kind == AbilityKind.KEYWORD and ab.keyword == "weaponmaster":
                yield from self._attach_prompt(p, None, weaponmaster_unit=obj)
        yield from self.cleanup()

    def _loc_name(self, loc: str) -> str:
        if loc == BASE:
            return "base"
        bf = self.bf_by_id(loc)
        return bf.name if bf else loc

    def _apply_contested(self, bf: Battlefield, player: int) -> None:
        """CR 190.3 – a unit arriving at a battlefield you don't control contests it."""
        if bf.controller != player and bf.contested_by is None:
            bf.contested_by = player

    # ------------------------------------------------------------------ hide (CR 811)
    def hide(self, p: Player, ans: dict) -> Gen:
        bf = self.bf_by_id(ans.get("battlefield", ""))
        if bf is None or bf.controller != p.idx or bf.facedown is not None:
            raise IllegalAction("you can only hide at a battlefield you control with no facedown card")
        if p.hand_known:
            obj = self.obj(ans["object"])
            if obj not in p.hand or not obj.card.has_keyword("hidden"):
                raise IllegalAction("that card cannot be hidden")
        else:
            card = self.db.resolve(ans.get("card_id", ""))
            if card is None:
                raise IllegalAction("unknown card")
            if not card.has_keyword("hidden") and not p.honor_mode:
                raise IllegalAction(f"{card.name} does not have Hidden")
            placeholder = next((o for o in p.hand if not o.known), None)
            if placeholder:
                p.hand.remove(placeholder)
                placeholder.zone = Zone.GONE
            obj = self._new_obj(card, p.idx, Zone.HAND)
            p.hand.append(obj)
        yield from self.pay(p, 0, [ANY_POWER], f"hiding a card")
        p.hand.remove(obj)
        obj.zone = Zone.FACEDOWN
        obj.hidden_turn = self.turn_number
        obj.location = bf.id
        bf.facedown = obj
        self.log(f"{p.name} hides a card facedown at {bf.name}.", kind="hide", player=p.idx)

    # ------------------------------------------------------------------ activated abilities (CR 376)
    def _can_activate(self, p: Player, o: GameObject, ab: Ability) -> bool:
        if ab.manual and p.is_ai:
            return False
        if ab.cost and ab.cost.exhaust_self and o.exhausted:
            return False
        if ab.cost and not p.honor_mode and plan_payment(p, ab.cost.energy, self.power_for(p, o.card, ab.cost.power)) is None:
            return False
        if ab.trigger_condition and "battlefield" in ab.trigger_condition.lower() and not o.at_battlefield:
            return False
        if ab.keyword == "empower" and o.empowered:
            return False
        if not self.targets_available(p.idx, o, ab.instructions, o.location if o.at_battlefield else None):
            return False
        return True

    # ------------------------------------------------------------------ Equip (CR 818)
    # "Equip [Cost]" is an activated ability on Equipment gear: "[Cost]: Attach this
    # gear to a unit you control." Choosing the unit is a target. The parser stores the
    # cost under card.keywords["equip"]; here it becomes a real main-phase action.
    def equip_cost(self, eq: GameObject) -> tuple[int, list[str], bool]:
        kw = eq.card.keywords.get("equip")
        if not isinstance(kw, dict):
            return 0, [], False
        return int(kw.get("energy", 0) or 0), list(kw.get("power") or []), bool(kw.get("exhaust"))

    def equip_text(self, eq: GameObject) -> str:
        e, pw, ex = self.equip_cost(eq)
        bits = ([str(e)] if e else []) + [f"[{d}]" for d in pw] + (["exhaust"] if ex else [])
        return "Equip " + (" ".join(bits) or "free")

    def can_equip(self, p: Player, eq: GameObject) -> bool:
        if not eq.is_gear or not eq.card.is_equipment or eq.controller != p.idx or not eq.on_board:
            return False
        if self.turn != p.idx or self.phase != "main" or self.chain or self.showdown:
            return False
        if not any(u.id != eq.attached_to for u in self.units(p.idx)):
            return False
        e, pw, ex = self.equip_cost(eq)
        if ex and eq.exhausted:
            return False
        return p.honor_mode or plan_payment(p, e, self.power_for(p, eq.card, pw)) is not None

    def equip(self, p: Player, eq: GameObject, opts: dict | None = None) -> Gen:
        opts = opts or {}
        if not eq.is_gear or eq.controller != p.idx or not eq.on_board:
            raise IllegalAction("you can only equip gear you control on the board")
        if not eq.card.is_equipment:
            raise IllegalAction(f"{eq.name} is not Equipment (no Equip keyword); use the manual attach instead")
        if (self.turn != p.idx or self.phase != "main" or self.chain or self.showdown) and not p.honor_mode:
            raise IllegalAction("Equip is a main-phase action")
        cands = [u for u in self.units(p.idx) if u.id != eq.attached_to]
        if not cands:
            raise IllegalAction("you have no unit to attach it to")
        e, pw, ex = self.equip_cost(eq)
        if ex and eq.exhausted:
            raise IllegalAction(f"{eq.name} is exhausted")
        if opts.get("unit") is not None:
            unit = self.obj(int(opts["unit"]))
            if unit not in cands:
                raise IllegalAction(f"{unit.name} is not a unit you control" if unit.controller != p.idx or not unit.is_unit
                                    else f"{eq.name} is already on {unit.name}")
        else:
            ids = yield from self._pick(p.idx, cands, 1, 1, f"Attach {eq.name} to which unit?")
            unit = self.obj(ids[0])
        yield from self.pay(p, e, self.power_for(p, eq.card, pw), f"Equip {eq.name}")
        if ex:
            eq.exhausted = True
        self.attach(eq, unit)
        self.log(f"{p.name} equips {eq.name} to {unit.name}.", kind="equip", player=p.idx, object=eq.id,
                 unit=unit.id)
        self.needs_cleanup = True

    def activate(self, p: Player, o: GameObject, index: int, opts: dict | None = None) -> Gen:
        opts = opts or {}
        abs_ = self._abilities_of(o)
        if index >= len(abs_):
            raise IllegalAction("no such ability")
        ab = abs_[index]
        if ab.kind != AbilityKind.ACTIVATED:
            raise IllegalAction("not an activated ability")
        if o.controller != p.idx:
            raise IllegalAction("you do not control that")
        if not self._can_activate(p, o, ab) and not p.honor_mode:
            raise IllegalAction(f"cannot activate {ab.text}")
        perms = ab.permissions
        if self.chain and "reaction" not in perms and not p.honor_mode:
            raise IllegalAction("needs [Reaction] while the chain is open")
        if self.showdown and not (perms & {"action", "reaction"}) and not p.honor_mode:
            raise IllegalAction("needs [Action] during a showdown")
        if not self.showdown and not self.chain and (self.turn != p.idx or self.phase != "main") and not p.honor_mode:
            raise IllegalAction("not your main phase")
        item = ChainItem(kind="ability", controller=p.idx, source=o, instructions=list(ab.instructions),
                         ability=ab, label=f"{o.name}: {ab.text}", permissions=set(perms))
        item.id = self._next_chain_id()
        item.context["here"] = o.location if o.at_battlefield else None
        if ab.manual:
            item.context["manual"] = True
        ok = yield from self._choose_targets_for(item)
        if not ok:
            raise IllegalAction("no legal targets")
        # costs
        if ab.cost:
            if ab.cost.exhaust_self:
                o.exhausted = True
            for other in ab.cost.other:
                low = other.lower()
                if low.startswith("kill"):
                    yield from self.kill(o, cause="cost")
                elif low.startswith("recycle"):
                    self._recycle_obj(o)
                elif low.startswith("banish"):
                    self._banish(o)
            targets = self._object_targets(item)
            extra = sum((self.keyword(t, "deflect") or 0) if t.controller != p.idx else 0 for t in targets)
            yield from self.pay(p, ab.cost.energy, self.power_for(p, o.card, ab.cost.power) + [ANY_POWER] * int(extra), ab.text)
        self.log(f"{p.name} activates {o.name}: {ab.text}", kind="ability", player=p.idx, object=o.id)
        # Add abilities resolve immediately (CR 430.2); others use the chain.
        if all(i.action == "add" for i in item.instructions) and item.instructions:
            yield from self.execute_item(item)
        else:
            self.chain.append(item)
            yield from self.resolve_chain()
        self.needs_cleanup = True

    # ------------------------------------------------------------------ standard move (CR 144)
    def standard_move(self, p: Player, units: list[GameObject], dest: str) -> Gen:
        if self.showdown or self.chain:
            raise IllegalAction("cannot move during a showdown or while the chain is open")
        if self.turn != p.idx or self.phase != "main":
            raise IllegalAction("you can only move during your main phase")
        if not units:
            raise IllegalAction("no units")
        for u in units:
            if u.controller != p.idx or not u.is_unit or not u.on_board:
                raise IllegalAction(f"{u.name} is not your unit on the board")
            if u.exhausted:
                raise IllegalAction(f"{u.name} is exhausted")
            if u.location == dest:
                raise IllegalAction(f"{u.name} is already there")
            if dest != BASE and u.location != BASE and not self.has_keyword(u, "ganking"):
                raise IllegalAction(f"{u.name} needs Ganking to move between battlefields")
        if dest != BASE and self.bf_by_id(dest) is None:
            raise IllegalAction("unknown destination")
        for u in units:
            u.exhausted = True
        yield from self.move_units(units, dest, reason="move")

    def move_units(self, units: list[GameObject], dest: str, reason: str = "move") -> Gen:
        """A Move (CR 447-455): relocate, apply Contested, fire move triggers, cleanup."""
        moved = []
        for u in units:
            if not u.on_board:
                continue
            origin = u.location
            u.location = dest
            u.moves_this_turn += 1
            for att in u.attachments:
                a = self.objects.get(att)
                if a:
                    a.location = dest
            moved.append((u, origin))
        if not moved:
            return
        names = ", ".join(u.name for u, _ in moved)
        self.log(f"{self.players[moved[0][0].controller].name} moves {names} to {self._loc_name(dest)}.",
                 kind="move", player=moved[0][0].controller, units=[u.id for u, _ in moved], to=dest)
        if dest != BASE:
            bf = self.bf_by_id(dest)
            for u, _ in moved:
                self._apply_contested(bf, u.controller)
        for u, origin in moved:
            yield from self.fire_triggers(Trigger.MOVE, source=u, origin=origin)
        yield from self.cleanup()

    def recall(self, u: GameObject) -> None:
        """CR 456 – relocate to base without it being a Move."""
        if u.on_board and u.location != BASE:
            u.location = BASE
            for att in u.attachments:
                a = self.objects.get(att)
                if a:
                    a.location = BASE
            self.log(f"{u.name} is recalled to base.", kind="recall", object=u.id)

    # ------------------------------------------------------------------ chain (CR 327-340)
    def resolve_chain(self) -> Gen:
        """Give reaction windows, then resolve the top item; repeat until empty."""
        while self.chain:
            top = self.chain[-1]
            # Reaction window: non-controller first, then alternate until two passes.
            cur = self.other(top.controller)
            passes = 0
            while passes < 2:
                reacted = yield from self._reaction_window(cur, top)
                if reacted:
                    top = self.chain[-1]
                    cur = self.other(top.controller)
                    passes = 0
                else:
                    passes += 1
                    cur = self.other(cur)
            if not self.chain:
                break
            item = self.chain.pop()
            yield from self.execute_item(item)
            yield from self.cleanup(no_open=True)

    def _reaction_window(self, player: int, top: ChainItem) -> Gen:
        p = self.players[player]
        opts = self._reaction_options(p)
        if p.is_ai and not opts:
            return False
        if p.is_ai and all(o["type"] == "pass" for o in opts):
            return False
        ans = yield from self.ask(player, Prompt("reaction", player,
                                                 f"{self.players[top.controller].name} played {top.label}. React?",
                                                 options=opts, context={"chain": [c.view() for c in self.chain]}))
        if not isinstance(ans, dict) or ans.get("type") in (None, "pass"):
            return False
        try:
            if ans["type"] == "play":
                obj = self._resolve_play_object(p, ans)
                if not (obj.card.has_keyword("reaction") or obj.card.has_keyword("quick-draw")) and not p.honor_mode:
                    self.log(f"{obj.card.name} has no [Reaction]; treated as pass.", kind="error", player=player)
                    self.undeclare(p, obj)
                    return False
                try:
                    yield from self._play_onto_chain(p, obj, ans)
                except IllegalAction:
                    self.undeclare(p, obj)
                    raise
                return True
            if ans["type"] == "play_facedown":
                bf = self.bf_by_id(ans["battlefield"])
                if bf and bf.facedown and bf.facedown.controller == player and bf.facedown.hidden_turn < self.turn_number:
                    yield from self._play_onto_chain(p, bf.facedown, ans | {"from_facedown": bf.id})
                    return True
                return False
            if ans["type"] == "ability":
                yield from self._activate_onto_chain(p, self.obj(ans["object"]), int(ans["index"]))
                return True
            if ans["type"] == "manual":
                self.apply_manual(p, ans)
                return False
        except IllegalAction as exc:
            self.log(f"Illegal reaction: {exc}", kind="error", player=player, answer=ans)
        return False

    def _reaction_options(self, p: Player, action_ok: bool = False) -> list[dict]:
        opts: list[dict] = [{"type": "pass"}]
        if p.hand_known:
            for o in p.hand:
                c = o.card
                if c.has_keyword("reaction") or c.has_keyword("quick-draw") or (action_ok and c.has_keyword("action")):
                    opts.append({"type": "play", "object": o.id, "card_id": c.id, "name": c.name,
                                 "affordable": self.can_pay_card(p, c) and
                                 (not c.is_spell or self.spell_playable(p, c))})
        else:
            opts.append({"type": "play", "declare": True})
        for bf in self.battlefields:
            if bf.facedown and bf.facedown.controller == p.idx and bf.facedown.hidden_turn < self.turn_number:
                opts.append({"type": "play_facedown", "battlefield": bf.id})
        sources = [o for o in self.board() if o.controller == p.idx and not o.is_rune] + ([p.legend] if p.legend else [])
        for o in sources:
            for i, ab in enumerate(self._abilities_of(o)):
                if ab.kind == AbilityKind.ACTIVATED and ("reaction" in ab.permissions or
                                                         (action_ok and "action" in ab.permissions)):
                    if self._can_activate(p, o, ab) and not all(x.action == "add" for x in ab.instructions):
                        opts.append({"type": "ability", "object": o.id, "index": i, "text": ab.text, "name": o.name})
        return opts

    def _play_onto_chain(self, p: Player, obj: GameObject, opts: dict) -> Gen:
        """Play a card as a reaction/action: like play_card but without resolving
        the chain (the caller's loop does that)."""
        card = obj.card
        here_bf = self.bf_by_id(opts["from_facedown"]) if opts.get("from_facedown") else None
        location = None
        if card.is_unit:
            location = yield from self._choose_unit_location(p, card, opts, here_bf)
        elif card.is_gear:
            location = here_bf.id if here_bf else BASE
        item = ChainItem(kind="spell" if card.is_spell else "permanent", controller=p.idx, source=obj,
                         instructions=[], label=card.name)
        item.id = self._next_chain_id()
        item.context["here"] = here_bf.id if here_bf else None
        item.context["from_facedown"] = opts.get("from_facedown")
        item.context["repeat"] = 1
        targets: list[GameObject] = []
        if card.is_spell:
            for ab in card.abilities:
                if ab.kind == AbilityKind.EFFECT:
                    item.instructions += ab.instructions
            if not item.instructions and any(a.manual for a in card.abilities):
                item.context["manual"] = True
            ok = yield from self._choose_targets_for(item, restrict_bf=here_bf)
            if not ok:
                raise IllegalAction(f"{card.name} has no legal targets")
            targets = self._object_targets(item)
        energy, power = self.card_cost(p, card, obj, opts, targets)
        yield from self.pay(p, energy, power, card.name)
        self._leave_hand(p, obj, here_bf)
        p.cards_finalized_this_turn += 1
        obj.played_turn = self.turn_number
        if card.is_permanent:
            yield from self._enter_board(p, obj, location or BASE, opts)
        else:
            obj.zone = Zone.CHAIN
            self.chain.append(item)
            self.log(f"{p.name} plays {card.name} ({'reaction' if self.chain[:-1] else 'action'}).",
                     kind="play", player=p.idx, card_id=card.id, targets=[t.name for t in targets])

    def _activate_onto_chain(self, p: Player, o: GameObject, index: int) -> Gen:
        abs_ = self._abilities_of(o)
        ab = abs_[index]
        item = ChainItem(kind="ability", controller=p.idx, source=o, instructions=list(ab.instructions),
                         ability=ab, label=f"{o.name}: {ab.text}", permissions=set(ab.permissions))
        item.id = self._next_chain_id()
        item.context["here"] = o.location if o.at_battlefield else None
        ok = yield from self._choose_targets_for(item)
        if not ok:
            raise IllegalAction("no legal targets")
        if ab.cost:
            if ab.cost.exhaust_self:
                o.exhausted = True
            for other in ab.cost.other:
                if other.lower().startswith("kill"):
                    yield from self.kill(o, cause="cost")
                elif other.lower().startswith("recycle"):
                    self._recycle_obj(o)
            yield from self.pay(p, ab.cost.energy, self.power_for(p, o.card, ab.cost.power), ab.text)
        self.log(f"{p.name} activates {o.name}: {ab.text}", kind="ability", player=p.idx, object=o.id)
        if all(i.action == "add" for i in item.instructions) and item.instructions:
            yield from self.execute_item(item)
        else:
            self.chain.append(item)

    # ------------------------------------------------------------------ triggers (CR 382)
    def fire_triggers(self, trig: Trigger, source: GameObject | None = None, player: int | None = None,
                      bf: Battlefield | None = None, **ctx: Any) -> Gen:
        """Find triggered abilities matching ``trig``, put them on the chain (turn
        player's first, CR 383.3.d.1) and resolve the chain."""
        items: list[ChainItem] = []
        candidates: list[GameObject] = list(self.board()) + [b.obj for b in self.battlefields] + \
            [p.legend for p in self.players if p.legend]
        for o in candidates:
            for ab in self._abilities_of(o):
                if ab.kind != AbilityKind.TRIGGERED or ab.trigger != trig:
                    continue
                ctrl = o.controller
                is_bf = o.card.type == CardType.BATTLEFIELD
                if is_bf:
                    b = next(bb for bb in self.battlefields if bb.obj is o)
                    if bf is not None and b is not bf:
                        continue
                    if b.controller is None:
                        continue
                    ctrl = b.controller
                    if player is not None and ctrl != player:
                        continue
                if trig in (Trigger.PLAY, Trigger.ATTACK, Trigger.DEFEND, Trigger.MOVE, Trigger.DIE):
                    if source is not None and o is not source:
                        continue
                if trig in (Trigger.CONQUER, Trigger.HOLD):
                    # Units at the scored battlefield controlled by the scorer, the battlefield itself,
                    # and the scorer's legend (CR 383.4.c/d).
                    if o.is_unit or o.is_gear:
                        if bf is None or o.location != bf.id or o.controller != player:
                            continue
                    elif o.card.type == CardType.LEGEND and o.controller != player:
                        continue
                if trig in (Trigger.BEGINNING, Trigger.MAIN_START, Trigger.END_TURN):
                    if player is not None and ctrl != player:
                        continue
                if trig == Trigger.FRIENDLY_UNIT_DIES:
                    if source is None or source.controller != ctrl or source is o:
                        continue
                if trig == Trigger.ENEMY_UNIT_DIES:
                    if source is None or source.controller == ctrl:
                        continue
                if trig in (Trigger.YOU_PLAY_SPELL, Trigger.YOU_PLAY_UNIT):
                    if player is not None and ctrl != player:
                        continue
                    if source is not None and source is o:
                        continue
                if trig == Trigger.PLAYER_PLAYS_SPELL and player is not None:
                    ctrl = player
                if ab.once_per_turn:
                    key = f"{id(ab)}"
                    if key in o.once_per_turn_used:
                        continue
                    o.once_per_turn_used.add(key)
                if ab.trigger_condition and not self._condition(o, ab.trigger_condition):
                    continue
                item = ChainItem(kind="trigger", controller=ctrl, source=o,
                                 instructions=list(ab.instructions), ability=ab, label=f"{o.name}: {ab.text}")
                item.id = self._next_chain_id()
                here = None
                if o.at_battlefield:
                    here = o.location
                elif is_bf:
                    here = next(bb for bb in self.battlefields if bb.obj is o).id
                elif bf is not None:
                    here = bf.id
                item.context["here"] = here or ctx.get("here")
                item.context.update(ctx)
                if ab.manual:
                    item.context["manual"] = True
                if trig == Trigger.DIE:
                    item.context["died_at"] = ctx.get("died_at")
                    item.context["here"] = ctx.get("died_at")
                items.append(item)
        if not items:
            return
        # Order: turn player's items go on first (so they resolve last); each player orders their own.
        items.sort(key=lambda it: (it.controller != self.turn, it.id))
        for item in items:
            if item.instructions and item.instructions[0].optional and not item.context.get("manual"):
                ans = yield from self.ask(item.controller, Prompt(
                    "yes_no", item.controller, f"{item.label} — use this ability?",
                    context={"trigger": True, "source": item.source.view() if item.source else None}))
                if not ans:
                    continue
            ok = yield from self._choose_targets_for(item)
            if not ok:
                self.log(f"{item.label}: no legal targets, removed.", kind="trigger", player=item.controller)
                continue
            self.chain.append(item)
            self.log(f"Trigger: {item.label}", kind="trigger", player=item.controller)
        yield from self.resolve_chain()

    # ------------------------------------------------------------------ targeting (CR 355)
    def candidates(self, spec: TargetSpec, controller: int, source: GameObject | None,
                   here: str | None, restrict_bf: Battlefield | None = None) -> list[GameObject]:
        out: list[GameObject] = []
        if spec.kind in ("unit", "gear", "permanent", "rune", "card"):
            pool = self.board()
            for o in pool:
                if spec.kind == "unit" and not o.is_unit:
                    continue
                if spec.kind == "gear" and not o.is_gear:
                    continue
                if spec.kind == "rune" and not o.is_rune:
                    continue
                if spec.kind == "permanent" and not (o.is_unit or o.is_gear):
                    continue
                if spec.kind == "card" and not (o.is_unit or o.is_gear):
                    continue
                if o.is_rune and spec.kind != "rune":
                    continue
                if spec.owner == "friendly" and o.controller != controller:
                    continue
                if spec.owner == "enemy" and o.controller == controller:
                    continue
                if spec.extra.get("another") and o is source:
                    continue
                if spec.location == "here":
                    if here is None or o.location != here:
                        continue
                elif spec.location == "battlefield" and not o.at_battlefield:
                    continue
                elif spec.location == "base" and o.location != BASE:
                    continue
                elif spec.location == "another" and source is not None and o.location == source.location:
                    continue
                if spec.min_might is not None and self.might(o) < spec.min_might:
                    continue
                if spec.max_might is not None and self.might(o) > spec.max_might:
                    continue
                if spec.extra.get("exhausted") and not o.exhausted:
                    continue
                if spec.extra.get("ready") and o.exhausted:
                    continue
                if restrict_bf is not None and o.location != restrict_bf.id:
                    continue
                out.append(o)
        elif spec.kind == "legend":
            for p in self.players:
                if p.legend and ((spec.owner == "friendly" and p.idx == controller) or
                                 (spec.owner == "enemy" and p.idx != controller) or spec.owner == "any"):
                    out.append(p.legend)
        elif spec.kind == "battlefield":
            out = [b.obj for b in self.battlefields]
        return out

    def _choose_targets_for(self, item: ChainItem, restrict_bf: Battlefield | None = None) -> Gen:
        """Choose targets for every targeted instruction of ``item``. Returns
        False if a required target has no candidates (CR 355.8)."""
        p = self.players[item.controller]
        n_exec = item.context.get("repeat", 1)
        for idx, ins in enumerate(item.instructions):
            spec = ins.target
            if spec is None or spec.kind in ("self", "it", "chain_item", "player"):
                if spec is not None and spec.kind == "chain_item":
                    # counter: choose a chain item (other than self) now
                    cands = [c for c in self.chain if c is not item and
                             (spec.owner != "enemy" or c.controller != item.controller)
                             and self._counterable(c, ins.value or {})]
                    if not cands:
                        return False
                    if len(cands) == 1:
                        item.chosen[idx] = [cands[0].id]
                    else:
                        ans = yield from self.ask(item.controller, Prompt(
                            "choose", item.controller, "Counter which spell/ability?",
                            options=[c.view() for c in cands], min=1, max=1, context={"choice": "chain_item"}))
                        item.chosen[idx] = [int(ans[0] if isinstance(ans, list) else ans)]
                if ins.action == "fight":
                    # two targets: friendly then enemy
                    c1 = self.candidates(spec, item.controller, item.source, item.context.get("here"), restrict_bf)
                    c2 = self.candidates(ins.value["second"], item.controller, item.source, item.context.get("here"), restrict_bf)
                    if not c1 or not c2:
                        return False
                    a = yield from self._pick(item.controller, c1, 1, 1, f"{item.label}: choose your unit")
                    b = yield from self._pick(item.controller, c2, 1, 1, f"{item.label}: choose the enemy unit")
                    item.chosen[idx] = a + b
                continue
            if spec.count == "all":
                continue  # programmatic, chosen at resolution
            cands = self.candidates(spec, item.controller, item.source, item.context.get("here"), restrict_bf)
            if ins.action == "deal_split":
                cands = cands
            lo, hi = 1, 1
            if spec.count.startswith("up_to_"):
                lo, hi = 0, int(spec.count[6:])
            elif spec.count == "any":
                lo, hi = 0, len(cands)
            elif spec.count.isdigit():
                lo = hi = int(spec.count)
            if ins.optional:
                lo = 0
            if ins.action == "deal_split":
                lo, hi = 1, max(1, min(len(cands), int(ins.amount) if isinstance(ins.amount, int) else len(cands)))
            if not cands:
                if lo == 0:
                    item.chosen[idx] = []
                    continue
                return False
            chosen: list[int] = []
            for rep in range(n_exec):
                picked = yield from self._pick(item.controller, cands, min(lo, len(cands)), min(hi, len(cands)),
                                               f"{item.label}: {ins.raw}" + (f" (repeat {rep + 1})" if n_exec > 1 else ""),
                                               allow_repeat=True)
                chosen.append(picked)
            item.chosen[idx] = chosen if n_exec > 1 else chosen[0]
            # Targeting effects
        return True

    def targets_available(self, controller: int, source: GameObject | None, instructions: list[Instruction],
                          here: str | None = None) -> bool:
        """True if every *required* target of these instructions has a candidate (CR 355.8)."""
        for ins in instructions:
            spec = ins.target
            if spec is None or ins.optional:
                continue
            if spec.kind in ("self", "it", "player"):
                continue
            if spec.kind == "chain_item":
                cands = [c for c in self.chain if (spec.owner != "enemy" or c.controller != controller)
                         and self._counterable(c, ins.value or {})]
                if not cands:
                    return False
                continue
            if spec.count == "all" or spec.count == "any" or spec.count.startswith("up_to"):
                continue
            if ins.action == "fight":
                if not self.candidates(ins.value["second"], controller, source, here):
                    return False
            if not self.candidates(spec, controller, source, here):
                return False
        return True

    def spell_playable(self, p: Player, card: Card) -> bool:
        ins = [i for ab in card.abilities if ab.kind == AbilityKind.EFFECT for i in ab.instructions]
        return self.targets_available(p.idx, None, ins)

    def _object_targets(self, item: ChainItem) -> list[GameObject]:
        """Chosen targets that are board objects (not chain items)."""
        out = []
        for idx, ids in item.chosen.items():
            ins = item.instructions[idx] if idx < len(item.instructions) else None
            if ins is not None and ins.target is not None and ins.target.kind == "chain_item":
                continue
            flat = [i for sub in ids for i in (sub if isinstance(sub, list) else [sub])]
            out += [self.objects[int(i)] for i in flat if int(i) in self.objects]
        return out

    def _counterable(self, c: ChainItem, limits: dict) -> bool:
        raw = (limits or {}).get("raw", "")
        wants_spell = "spell" in raw and "ability" not in raw
        wants_ability = "ability" in raw and "spell" not in raw
        if wants_spell and c.kind != "spell":
            return False
        if wants_ability and c.kind == "spell":
            return False
        if c.kind != "spell" or c.source is None:
            return limits.get("max_energy") is None
        if limits.get("max_energy") is not None and c.source.card.cost.energy > limits["max_energy"]:
            return False
        if limits.get("max_power") is not None and len(c.source.card.cost.power) > limits["max_power"]:
            return False
        return True

    def _pick(self, player: int, cands: list[GameObject], lo: int, hi: int, text: str,
              allow_repeat: bool = False) -> Gen:
        if hi <= 0:
            return []
        if lo == hi == len(cands) and lo == 1:
            return [cands[0].id]
        opts = [c.view() | {"might": self.might(c)} for c in cands]
        ans = yield from self.ask(player, Prompt("choose", player, text, options=opts, min=lo, max=hi,
                                                 context={"choice": "target"}))
        ids = ans if isinstance(ans, list) else [ans]
        valid = [int(i) for i in ids if any(c.id == int(i) for c in cands)]
        if len(valid) < lo:
            valid = [c.id for c in cands[:lo]]
        return valid[:hi]

    # ------------------------------------------------------------------ executing chain items
    def execute_item(self, item: ChainItem) -> Gen:
        from . import effects
        p = self.players[item.controller]
        if item.context.get("counter"):
            self.log(f"{item.label} was countered.", kind="counter")
            self._finish_spell(item)
            return
        if item.context.get("manual") or any(i.action == "raw" for i in item.instructions):
            # A card text the engine cannot execute: a human resolves it by hand.
            text = item.source.card.text if item.source else item.label
            if p.is_ai:
                self.log(f"AI cannot resolve '{item.label}' automatically; skipped.", kind="warning")
            else:
                yield from self.ask(p.idx, Prompt("manual_effect", p.idx,
                                                   f"Resolve {item.label} by hand, then continue.",
                                                   context={"text": text, "card_id": item.source.card.id if item.source else None}))
        for rep in range(item.context.get("repeat", 1)):
            prev_targets: list[GameObject] = []
            for idx, ins in enumerate(item.instructions):
                if ins.action == "raw":
                    continue
                chosen = item.chosen.get(idx)
                if isinstance(chosen, list) and chosen and isinstance(chosen[0], list):
                    chosen = chosen[rep] if rep < len(chosen) else chosen[-1]
                res = yield from effects.execute(self, item, ins, chosen or [], prev_targets)
                if res:
                    prev_targets = res
        self._finish_spell(item)

    def _finish_spell(self, item: ChainItem) -> None:
        if item.kind == "spell" and item.source is not None:
            self._to_trash(item.source)
            p = self.players[item.source.owner]
            if not p.hand_known:
                pass  # physical: card is in their real trash; we keep it known for burn-out counting

    def _to_trash(self, o: GameObject) -> None:
        p = self.players[o.owner]
        if o.card.is_token:
            o.zone = Zone.GONE
            return
        o.zone = Zone.TRASH
        o.clear_temporary()
        if o not in p.trash:
            p.trash.append(o)

    def _recycle_obj(self, o: GameObject) -> None:
        p = self.players[o.owner]
        if o.is_rune:
            recycle_rune(p, o)
            return
        if o.card.is_token:
            o.zone = Zone.GONE
            return
        o.zone = Zone.DECK
        o.clear_temporary()
        p.deck.append(o)

    def _banish(self, o: GameObject) -> None:
        p = self.players[o.owner]
        if o.card.is_token:
            o.zone = Zone.GONE
            return
        o.zone = Zone.BANISH
        o.clear_temporary()
        p.banishment.append(o)

    # ------------------------------------------------------------------ kill (CR 429)
    def kill(self, o: GameObject, cause: str = "") -> Gen:
        if not o.on_board:
            return
        died_at = o.location
        self.log(f"{o.name} dies{(' (' + cause + ')') if cause else ''}.", kind="kill", object=o.id,
                 player=o.controller)
        # Deathknell / "When I die" triggers go on the chain before the card hits the trash (CR 429.1.a.1.b)
        self._unlink(o)   # gear left at a battlefield is recalled in cleanup
        has_die = any(ab.trigger == Trigger.DIE for ab in self._abilities_of(o))
        self._to_trash(o)
        if has_die:
            o.zone = Zone.TRASH  # trigger reads from the dying object
            yield from self.fire_triggers(Trigger.DIE, source=o, died_at=died_at if died_at != BASE else None)
        if o.is_unit:
            yield from self.fire_triggers(Trigger.FRIENDLY_UNIT_DIES, source=o)
            yield from self.fire_triggers(Trigger.ENEMY_UNIT_DIES, source=o)

    # ------------------------------------------------------------------ cleanup (CR 318-323)
    def cleanup(self, no_open: bool = False) -> Gen:
        self.needs_cleanup = False
        for _ in range(10):
            changed = False
            # 1. win check
            for p in self.players:
                opp = self.players[self.other(p.idx)]
                if p.points >= self.victory and p.points > opp.points:
                    self.winner = p.idx
                    self.log(f"{p.name} wins with {p.points} points!", kind="win", player=p.idx)
                    raise GameOver()
            # 2. designations
            if self.showdown and self.showdown.is_combat:
                sd = self.showdown
                for u in self.units(location=sd.bf.id):
                    want = "attacker" if u.controller == sd.attacker else "defender"
                    if u.designation != want:
                        u.designation = want
                        changed = True
                        if u.id not in sd.attack_triggered:
                            sd.attack_triggered.add(u.id)
                            yield from self.fire_triggers(Trigger.ATTACK if want == "attacker" else Trigger.DEFEND,
                                                          source=u)
                for u in self.units():
                    if u.location != sd.bf.id and u.designation:
                        u.designation = None
            # 3a. lethal damage
            dead = [u for u in self.units() if self.lethal(u)]
            for u in dead:
                changed = True
                yield from self.kill(u, cause="lethal damage")
            # 4. lose control of empty battlefields (open state, no showdown)
            if not self.showdown and not self.chain:
                for bf in self.battlefields:
                    if bf.controller is not None and not self.units(bf.controller, bf.id):
                        self.log(f"{self.players[bf.controller].name} loses control of {bf.name}.",
                                 kind="control", battlefield=bf.id)
                        bf.controller = None
                        changed = True
                        if bf.facedown is not None:
                            self._to_trash(bf.facedown)
                            bf.facedown = None
            # 5. recall stray gear
            for g in self.gear():
                if g.at_battlefield and g.attached_to is None and not self.has_keyword(g, "deploy"):
                    self.recall(g)
                    changed = True
            # 8. remove contested where the contester has no units
            for bf in self.battlefields:
                if bf.contested_by is not None and not self.units(bf.contested_by, bf.id):
                    if not (self.showdown and self.showdown.bf is bf):
                        bf.contested_by = None
                        changed = True
                        # another player's units there without control re-contest (CR 323.10.a)
                        for u in self.units(location=bf.id):
                            if bf.controller != u.controller:
                                bf.contested_by = u.controller
                                break
            # 6/7/9/10. staged showdowns / combats
            if not no_open and not self.showdown and not self.chain and self.winner is None:
                staged = [bf for bf in self.battlefields if bf.contested_by is not None]
                if staged:
                    bf = staged[0]
                    if len(staged) > 1:
                        ans = yield from self.ask(self.turn, Prompt(
                            "choose_battlefield", self.turn, "Which showdown happens first?",
                            options=[b.view() for b in staged], min=1, max=1))
                        pick = ans[0] if isinstance(ans, list) else ans
                        bf = next((b for b in staged if b.id == pick), staged[0])
                    yield from self.run_showdown(bf)
                    changed = True
            if not changed:
                break

    # ------------------------------------------------------------------ showdowns & combat (CR 341-348, 461-468)
    def run_showdown(self, bf: Battlefield) -> Gen:
        contester = bf.contested_by
        if contester is None:
            return
        opp_units = [u for u in self.units(location=bf.id) if u.controller != contester]
        is_combat = bool(opp_units)
        sd = Showdown(bf=bf, focus=contester, is_combat=is_combat)
        self.showdown = sd
        if is_combat:
            yield from self._open_combat(sd)
        else:
            self.log(f"Showdown at {bf.name} ({self.players[contester].name} moves in).", kind="showdown",
                     battlefield=bf.id)
        # Focus loop (CR 347)
        passes = 0
        while passes < 2 and self.winner is None:
            if sd.is_combat and not (self.units(sd.attacker, bf.id) and self.units(sd.defender, bf.id)):
                break
            acted = yield from self._focus_window(sd)
            if acted:
                passes = 0
            else:
                passes += 1
            sd.focus = self.other(sd.focus)
            # A non-combat showdown becomes a combat if enemy units arrived (CR 316.8.b.1.a)
            if not sd.is_combat and any(u.controller != contester for u in self.units(location=bf.id)):
                yield from self._open_combat(sd)
                passes = 0
        if sd.is_combat:
            yield from self._combat_damage_and_resolution(sd)
        else:
            self._establish_control(bf)
            self.showdown = None
            if bf.controller is not None:
                yield from self.score(self.players[bf.controller], bf, "conquer")
        self.showdown = None
        bf.contested_by = None
        for u in self.units():
            u.designation = None
            u.expire("combat")

    def _open_combat(self, sd: Showdown) -> Gen:
        bf = sd.bf
        sd.is_combat = True
        sd.attacker = bf.contested_by
        sd.defender = self.other(sd.attacker)
        self.log(f"Combat at {bf.name}: {self.players[sd.attacker].name} attacks "
                 f"{self.players[sd.defender].name}.", kind="combat", battlefield=bf.id,
                 attacker=sd.attacker, defender=sd.defender)
        for u in self.units(location=bf.id):
            u.designation = "attacker" if u.controller == sd.attacker else "defender"
        # Attack triggers (attacker first), then defend triggers (CR 466.2.d.1)
        for u in self.units(sd.attacker, bf.id):
            sd.attack_triggered.add(u.id)
            d = self.keyword(u, "disarm")
            if d:
                enemies = self.units(sd.defender, bf.id)
                if enemies:
                    picked = yield from self._pick(sd.attacker, enemies, 1, 1, f"{u.name} Disarm: choose an enemy unit")
                    t = self.obj(picked[0])
                    t.mods.append(__import__("riftbound.engine.objects", fromlist=["TempMod"]).TempMod(
                        "might", -(d if isinstance(d, int) else 1), "turn"))
                    self.log(f"{u.name} disarms {t.name}.", kind="effect")
            yield from self.fire_triggers(Trigger.ATTACK, source=u)
        for u in self.units(sd.defender, bf.id):
            sd.attack_triggered.add(u.id)
            yield from self.fire_triggers(Trigger.DEFEND, source=u)
        # Hunt / XP (CR 823) is a conquer/hold effect, handled in score().

    def _focus_window(self, sd: Showdown) -> Gen:
        player = sd.focus
        p = self.players[player]
        opts = self._reaction_options(p, action_ok=True)
        if p.is_ai and all(o["type"] == "pass" for o in opts):
            return False
        text = (f"Showdown at {sd.bf.name}" + (f" (combat: {self._combat_summary(sd)})" if sd.is_combat else "")
                + ". You have Focus: play an [Action]/[Reaction] or pass.")
        ans = yield from self.ask(player, Prompt("showdown", player, text, options=opts,
                                                 context={"battlefield": sd.bf.id, "is_combat": sd.is_combat,
                                                          "attacker": sd.attacker, "defender": sd.defender}))
        if not isinstance(ans, dict) or ans.get("type") in (None, "pass"):
            return False
        try:
            if ans["type"] == "play":
                obj = self._resolve_play_object(p, ans)
                c = obj.card
                if not (c.has_keyword("action") or c.has_keyword("reaction") or c.has_keyword("quick-draw")
                        or (c.has_keyword("ambush") and ans.get("location") not in (None, BASE))) and not p.honor_mode:
                    self.log(f"{c.name} has no [Action]; treated as pass.", kind="error", player=player)
                    self.undeclare(p, obj)
                    return False
                try:
                    yield from self._play_onto_chain(p, obj, ans)
                except IllegalAction:
                    self.undeclare(p, obj)
                    raise
            elif ans["type"] == "play_facedown":
                bf = self.bf_by_id(ans["battlefield"])
                if not (bf and bf.facedown and bf.facedown.controller == player and bf.facedown.hidden_turn < self.turn_number):
                    return False
                yield from self._play_onto_chain(p, bf.facedown, ans | {"from_facedown": bf.id})
            elif ans["type"] == "ability":
                yield from self._activate_onto_chain(p, self.obj(ans["object"]), int(ans["index"]))
            elif ans["type"] == "manual":
                self.apply_manual(p, ans)
                return False
            else:
                return False
        except IllegalAction as exc:
            self.log(f"Illegal: {exc}", kind="error", player=player)
            return False
        yield from self.resolve_chain()
        yield from self.cleanup(no_open=True)
        return True

    def _combat_summary(self, sd: Showdown) -> str:
        a = sum(self.combat_might(u) for u in self.units(sd.attacker, sd.bf.id))
        d = sum(self.combat_might(u) for u in self.units(sd.defender, sd.bf.id))
        return f"attackers {a} might vs defenders {d} might"

    def _combat_damage_and_resolution(self, sd: Showdown) -> Gen:
        bf = sd.bf
        attackers = self.units(sd.attacker, bf.id)
        defenders = self.units(sd.defender, bf.id)
        if attackers and defenders:
            a_total = sum(self.combat_might(u) for u in attackers)
            d_total = sum(self.combat_might(u) for u in defenders)
            self.log(f"Combat damage: attackers {a_total} vs defenders {d_total}.", kind="combat_damage")
            a_assign = yield from self._assign_damage(sd.attacker, a_total, defenders)
            d_assign = yield from self._assign_damage(sd.defender, d_total, attackers)
            for oid, dmg in list(a_assign.items()) + list(d_assign.items()):
                self.deal(self.obj(oid), dmg, source="combat")
        # Combat cleanup (CR 468.1): kill, heal, recall attackers if defenders remain
        dead = [u for u in self.units(location=bf.id) if self.lethal(u)]
        for u in dead:
            yield from self.kill(u, cause="combat damage")
        for u in self.units():
            u.damage = 0
        yield from self.cleanup(no_open=True)
        if self.units(sd.defender, bf.id):
            for u in self.units(sd.attacker, bf.id):
                self.recall(u)
        # Result (CR 468.3)
        remaining_a = self.units(sd.attacker, bf.id)
        remaining_d = self.units(sd.defender, bf.id)
        self.showdown = None
        for u in self.units():
            u.designation = None
            u.expire("combat")
        if remaining_a and not remaining_d:
            self.log(f"{self.players[sd.attacker].name} wins the combat at {bf.name}.", kind="combat_result")
        elif remaining_d and not remaining_a:
            self.log(f"{self.players[sd.defender].name} holds {bf.name}.", kind="combat_result")
        else:
            self.log(f"Combat at {bf.name} ends with no result.", kind="combat_result")
        prev = bf.controller
        self._establish_control(bf)
        if bf.controller is not None and bf.controller != prev:
            yield from self.score(self.players[bf.controller], bf, "conquer")

    def _establish_control(self, bf: Battlefield) -> None:
        present = {u.controller for u in self.units(location=bf.id)}
        if len(present) == 1:
            ctrl = present.pop()
            if bf.controller != ctrl:
                if bf.facedown is not None and bf.facedown.controller != ctrl:
                    self._to_trash(bf.facedown)
                    bf.facedown = None
                bf.controller = ctrl
                self.log(f"{self.players[ctrl].name} takes control of {bf.name}.", kind="control",
                         battlefield=bf.id, player=ctrl)
        elif not present:
            bf.controller = None
        bf.contested_by = None

    def _assign_damage(self, assigner: int, total: int, targets: list[GameObject]) -> Gen:
        """CR 467.2.c – lethal in full before the next unit, Tank first, Backline last."""
        if total <= 0 or not targets:
            return {}

        def needed(u: GameObject) -> int:
            if self.has_keyword(u, "untargetable_damage"):
                return 10 ** 6
            return max(1, max(0, self.might(u)) - u.damage) + u.prevent

        tanks = [u for u in targets if self.has_keyword(u, "tank")]
        backs = [u for u in targets if self.has_keyword(u, "backline") and u not in tanks]
        mids = [u for u in targets if u not in tanks and u not in backs]
        groups = [g for g in (tanks, mids, backs) if g]
        p = self.players[assigner]
        order: list[GameObject] = []
        if p.is_ai or len(targets) == 1:
            for g in groups:
                # kill the biggest threat you can afford first
                order += sorted(g, key=lambda u: (-self.might(u), needed(u)))
        else:
            ans = yield from self.ask(assigner, Prompt(
                "assign_damage", assigner,
                f"Assign {total} combat damage. Tank units first, Backline last; each unit must get lethal "
                f"before the next.",
                options=[u.view() | {"might": self.might(u), "needed": needed(u),
                                     "tank": bool(self.has_keyword(u, "tank")),
                                     "backline": bool(self.has_keyword(u, "backline"))} for u in targets],
                amount=total))
            if isinstance(ans, dict) and ans:
                order = [self.obj(int(k)) for k in ans.keys() if any(u.id == int(k) for u in targets)]
                for g in groups:
                    for u in g:
                        if u not in order:
                            order.append(u)
                # enforce group order
                order = [u for g in groups for u in order if u in g]
            else:
                for g in groups:
                    order += sorted(g, key=lambda u: (-self.might(u), needed(u)))
        assign: dict[int, int] = {}
        left = total
        for i, u in enumerate(order):
            if left <= 0:
                break
            n = needed(u)
            if i == len(order) - 1:
                assign[u.id] = left
                left = 0
            else:
                give = min(n, left)
                assign[u.id] = give
                left -= give
        return assign

    def deal(self, u: GameObject, dmg: int, source: str = "") -> None:
        if dmg <= 0 or not u.on_board or not u.is_unit:
            return
        if u.prevent:
            prevented = min(u.prevent, dmg)
            u.prevent -= prevented
            dmg -= prevented
            if dmg <= 0:
                self.log(f"All damage to {u.name} is prevented.", kind="prevent")
                return
        u.damage += dmg
        self.log(f"{u.name} takes {dmg} damage ({u.damage}/{self.might(u)}).", kind="damage", object=u.id)

    # ------------------------------------------------------------------ scoring (CR 469-473)
    def score(self, p: Player, bf: Battlefield, how: str) -> Gen:
        if bf.id in p.scored_this_turn:
            return
        p.scored_this_turn.add(bf.id)
        if how == "conquer":
            p.conquered_this_turn.add(bf.id)
        if how == "conquer" and p.points >= self.victory - 1:
            # Final point rule (CR 473.1.b)
            if all(b.id in p.scored_this_turn for b in self.battlefields):
                p.points += 1
                self.log(f"{p.name} conquers {bf.name} for the final point! ({p.points})", kind="points", player=p.idx)
            else:
                self.log(f"{p.name} conquers {bf.name} but needs every battlefield for the final point; "
                         f"draws a card instead.", kind="points", player=p.idx)
                yield from self.draw(p, 1)
        else:
            p.points += 1
            self.log(f"{p.name} {'conquers' if how == 'conquer' else 'holds'} {bf.name}: {p.points} point(s).",
                     kind="points", player=p.idx, how=how, battlefield=bf.id)
        # Hunt (CR 823)
        for u in self.units(p.idx, bf.id):
            h = self.keyword(u, "hunt")
            if h:
                p.xp += h if isinstance(h, int) else 1
                self.log(f"{u.name} hunts: {p.name} has {p.xp} XP.", kind="xp", player=p.idx)
        trig = Trigger.CONQUER if how == "conquer" else Trigger.HOLD
        yield from self.fire_triggers(trig, player=p.idx, bf=bf)
        yield from self.fire_triggers(Trigger.SCORE_HERE, player=p.idx, bf=bf)
        # Deploy gear dies when an opponent holds here (CR 830.1.b)
        if how == "hold":
            for g in self.gear():
                if g.location == bf.id and g.controller != p.idx and self.has_keyword(g, "deploy"):
                    yield from self.kill(g, cause="Deploy")

    # ------------------------------------------------------------------ misc helpers used by effects
    def predict(self, p: Player, n: int = 1) -> Gen:
        """CR 437 – look at the top card(s); recycle any of them."""
        if not p.deck:
            return
        top = p.deck[:n]
        if p.is_ai:
            ans = yield from self.ask(p.idx, Prompt("choose", p.idx, "Predict: recycle which cards?",
                                                     options=[o.view() for o in top], min=0, max=len(top),
                                                     context={"choice": "predict"}))
            ids = [int(i) for i in (ans or [])]
        else:
            ans = yield from self.ask(p.idx, Prompt(
                "choose", p.idx, f"Predict {n}: look at the top {n} card(s) of your deck. How many did you "
                                 f"put on the bottom?", options=[{"id": i, "name": str(i)} for i in range(n + 1)],
                min=1, max=1, context={"choice": "predict_count"}))
            k = int(ans[0] if isinstance(ans, list) else ans or 0)
            ids = [o.id for o in top[:k]]
        for o in top:
            if o.id in ids:
                p.deck.remove(o)
                p.deck.append(o)
        if ids:
            self.log(f"{p.name} predicts and recycles {len(ids)}.", kind="predict", player=p.idx)

    def _attach_prompt(self, p: Player, equipment: GameObject | None, weaponmaster_unit: GameObject | None = None) -> Gen:
        if equipment is not None:
            units = self.units(p.idx)
            if not units:
                return
            picked = yield from self._pick(p.idx, units, 1, 1, f"Attach {equipment.name} to which unit?")
            self.attach(equipment, self.obj(picked[0]))
        elif weaponmaster_unit is not None:
            eqs = [g for g in self.gear(p.idx) if g.card.is_equipment]
            if not eqs:
                return
            picked = yield from self._pick(p.idx, eqs, 0, 1, f"Weaponmaster: attach which Equipment to {weaponmaster_unit.name}?")
            if picked:
                eq = self.obj(picked[0])
                cost = eq.card.keywords.get("equip") or {}
                e, pw = cost.get("energy", 0), list(cost.get("power", []))
                if pw and ANY_POWER in pw:
                    pw.remove(ANY_POWER)
                elif e:
                    e -= 0
                if p.honor_mode or plan_payment(p, e, pw) is not None:
                    yield from self.pay(p, e, pw, "Weaponmaster equip")
                    self.attach(eq, weaponmaster_unit)

    def attach(self, eq: GameObject, unit: GameObject) -> None:
        if eq.attached_to:
            old = self.objects.get(eq.attached_to)
            if old and eq.id in old.attachments:
                old.attachments.remove(eq.id)
        eq.attached_to = unit.id
        unit.attachments.append(eq.id)
        eq.location = unit.location
        self.log(f"{eq.name} is attached to {unit.name}.", kind="attach")

    def detach(self, eq: GameObject) -> None:
        """CR 436 Detach: the gear stays on the board, on its own, where it was."""
        if eq.attached_to:
            top = self.objects.get(eq.attached_to)
            if top and eq.id in top.attachments:
                top.attachments.remove(eq.id)
            eq.attached_to = None
            self.log(f"{eq.name} is detached.", kind="detach")

    def _unlink(self, o: GameObject) -> None:
        """Before an object leaves the board: drop everything attached to it, and
        take it off whatever it was attached to (gear stays where the unit was)."""
        for att in list(o.attachments):
            a = self.objects.get(att)
            if a:
                a.attached_to = None
                a.location = o.location
        o.attachments.clear()
        if o.attached_to:
            top = self.objects.get(o.attached_to)
            if top and o.id in top.attachments:
                top.attachments.remove(o.id)
            o.attached_to = None

    # ------------------------------------------------------------------ manual adjustments (physical play)
    def apply_manual(self, p: Player, ans: dict) -> None:
        """Hand-resolved effects for the physical player's unparsed cards and
        for correcting the board. Logged like any other event."""
        a = ans.get("action")
        tgt = self.objects.get(int(ans["object"])) if ans.get("object") is not None else None
        n = int(ans.get("amount", 1) or 1)
        # "the AI draws 2": zone actions can name the other player
        who = self.players[int(ans["player"])] if ans.get("player") is not None else p
        if a == "deal" and tgt:
            self.deal(tgt, n, source="manual")
        elif a == "kill" and tgt:
            self._manual_kill(tgt)
        elif a == "buff" and tgt:
            if tgt.buffs == 0:
                tgt.buffs = 1
        elif a == "might" and tgt:
            from .objects import TempMod
            tgt.mods.append(TempMod("might", n, ans.get("duration", "turn")))
        elif a == "stun" and tgt:
            tgt.stunned = True
        elif a == "ready" and tgt:
            tgt.exhausted = False
        elif a == "exhaust" and tgt:
            tgt.exhausted = True
        elif a == "heal" and tgt:
            tgt.damage = 0
        elif a == "move" and tgt:
            tgt.location = ans.get("to", BASE)
            if tgt.at_battlefield:
                self._apply_contested(self.bf_by_id(tgt.location), tgt.controller)
        elif a == "draw":
            for _ in range(n):
                if who.deck:
                    o = who.deck.pop(0)
                    o.zone = Zone.HAND
                    who.hand.append(o)
        elif a == "discard":
            for _ in range(n):
                ph = next((o for o in who.hand if not o.known), who.hand[0] if who.hand else None)
                if ph:
                    who.hand.remove(ph)
                    self._to_trash(ph)
        elif a == "mill":
            # top cards of the deck straight to the trash
            for _ in range(n):
                if who.deck:
                    self._to_trash(who.deck.pop(0))
        elif a == "detach" and tgt:
            self.detach(tgt)
        elif a == "banish" and tgt:
            self._unlink(tgt)
            self._banish(tgt)
        elif a == "bounce" and tgt:
            # return to its owner's hand (Recall to hand / "bounce")
            owner = self.players[tgt.owner]
            self._unlink(tgt)
            if tgt.card.is_token:
                tgt.zone = Zone.GONE
            else:
                tgt.clear_temporary()
                tgt.exhausted = False
                tgt.zone = Zone.HAND
                tgt.location = BASE
                if not owner.hand_known:
                    tgt._declared = True              # type: ignore[attr-defined]
                owner.hand.append(tgt)
        elif a == "recycle" and tgt:
            # CR 425 Recycle: to the bottom of its owner's deck
            self._unlink(tgt)
            self._recycle_obj(tgt)
        elif a == "unstun" and tgt:
            tgt.stunned = False
        elif a == "unbuff" and tgt:
            tgt.buffs = 0
        elif a == "set_damage" and tgt:
            tgt.damage = max(0, n)
        elif a == "keyword" and tgt:
            from .objects import TempMod
            kw = str(ans.get("keyword", "")).lower().strip()
            if not kw:
                raise IllegalAction("which keyword?")
            tgt.mods.append(TempMod("keyword", True, ans.get("duration", "turn"), keyword=kw))
        elif a == "control":
            bf = self.bf_by_id(str(ans.get("battlefield", "")))
            if bf is None:
                raise IllegalAction("unknown battlefield")
            new = ans.get("player")
            bf.controller = None if new is None else int(new)
            bf.contested_by = None
        elif a == "exhaust_rune":
            ready = [r for r in who.runes if not r.exhausted]
            for r in ready[:n]:
                r.exhausted = True
        elif a == "points":
            target_p = self.players[int(ans.get("player", p.idx))]
            target_p.points = max(0, target_p.points + n)
        elif a == "xp":
            who.xp = max(0, who.xp + n)
        elif a == "add":
            who.pool.energy += int(ans.get("energy", 0))
            for dom in ans.get("power", []):
                who.pool.add_power(dom)
        elif a == "channel":
            for _ in range(n):
                if who.rune_deck:
                    r = who.rune_deck.pop(0)
                    r.zone, r.location, r.exhausted = Zone.BOARD, BASE, bool(ans.get("exhausted"))
                    who.runes.append(r)
        elif a == "ready_rune":
            spent = [r for r in who.runes if r.exhausted]
            for r in (spent[: int(ans["count"])] if ans.get("count") is not None else spent):
                r.exhausted = False
        elif a == "recycle_rune":
            # CR 425: runes recycled as a cost go back to the rune deck (exhausted ones first)
            for r in sorted(who.runes, key=lambda r: not r.exhausted)[:n]:
                recycle_rune(who, r)
        elif a == "token":
            card = self.db.find_by_name(ans.get("name", "Recruit")) or self.db.get("TOKEN-RECRUIT")
            o = self._new_obj(card, p.idx, Zone.BOARD)
            o.location = ans.get("to", BASE)
            o.exhausted = not bool(ans.get("ready"))
            if o.at_battlefield:
                self._apply_contested(self.bf_by_id(o.location), p.idx)
        elif a == "hand_size":
            # Re-sync the physical player's hand count.
            want = n
            while len(p.hand) > want and any(not o.known for o in p.hand):
                ph = next(o for o in p.hand if not o.known)
                p.hand.remove(ph)
                ph.zone = Zone.GONE
            while len(p.hand) < want:
                p.hand.append(self._new_obj(UNKNOWN_CARD, p.idx, Zone.HAND, known=False))
        elif a == "attach" and tgt:
            unit = self.obj(int(ans["to_object"]))
            if not tgt.is_gear or not unit.is_unit:
                raise IllegalAction("attach needs a gear and a unit")
            self.attach(tgt, unit)
        elif a == "deck_size":
            want = n
            while len(p.deck) > want:
                o = p.deck.pop()
                o.zone = Zone.GONE
            while len(p.deck) < want:
                p.deck.append(self._new_obj(UNKNOWN_CARD, p.idx, Zone.DECK, known=False))
        else:
            raise IllegalAction(f"unknown manual action {a}")
        self.log(f"{p.name} adjusts: {a} {ans.get('amount', '')} {tgt.name if tgt else ''}".strip(),
                 kind="manual", player=p.idx)
        self.needs_cleanup = True

    def _manual_kill(self, o: GameObject) -> None:
        # Without a generator context we cannot fire deathknells; mark lethal so the
        # next cleanup kills it properly (which does fire them).
        o.damage = max(1, max(0, self.might(o)))
        self.needs_cleanup = True
