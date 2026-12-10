"""Runtime game objects: units/gear on the board, runes, battlefields, players,
and the Prompt/Answer protocol the engine uses to ask a controller for a
decision.

Rule references ("CR 123") are to the Riftbound Core Rules rev. 2026-10-09.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from ..cards.schema import ANY_POWER, Card, CardType, Domain

_ids = itertools.count(1)


def next_id() -> int:
    return next(_ids)


class Zone(str, Enum):
    BOARD = "board"
    HAND = "hand"
    DECK = "deck"
    TRASH = "trash"
    BANISH = "banish"
    CHAIN = "chain"
    CHAMPION = "champion_zone"
    LEGEND = "legend_zone"
    RUNE_DECK = "rune_deck"
    FACEDOWN = "facedown"
    GONE = "gone"          # tokens that ceased to exist


BASE = "base"   # location value for a player's base; battlefields use their id string


@dataclass
class TempMod:
    """A temporary modification (CR 124.1) with an expiry.

    kind: "might" | "keyword" ; expires: "turn" | "combat" | "permanent"
    """
    kind: str
    value: Any
    expires: str = "turn"
    keyword: Optional[str] = None


@dataclass
class GameObject:
    """A card (or token) that is a game object: unit, gear, rune, legend,
    battlefield, or a card in a non-board zone."""

    card: Card
    owner: int
    controller: int
    zone: Zone = Zone.DECK
    location: str = BASE          # BASE or battlefield id, only meaningful on board
    exhausted: bool = False
    damage: int = 0
    buffs: int = 0
    stunned: bool = False
    empowered: bool = False
    mods: list[TempMod] = field(default_factory=list)
    attached_to: Optional[int] = None    # object id of top-most card
    attachments: list[int] = field(default_factory=list)
    designation: Optional[str] = None    # "attacker" | "defender" during combat
    prevent: int = 0                     # CR 438 prevent value tracked this turn
    hidden_turn: Optional[int] = None    # turn number when hidden facedown
    played_turn: Optional[int] = None
    moves_this_turn: int = 0
    once_per_turn_used: set[str] = field(default_factory=set)
    id: int = field(default_factory=next_id)
    # For physical (unknown) cards in a human's hand/deck we still use objects
    # but ``card`` may be a placeholder.
    known: bool = True

    # --- derived -----------------------------------------------------------
    @property
    def name(self) -> str:
        return self.card.name

    @property
    def is_unit(self) -> bool:
        return self.card.type == CardType.UNIT

    @property
    def is_gear(self) -> bool:
        return self.card.type == CardType.GEAR

    @property
    def is_rune(self) -> bool:
        return self.card.type == CardType.RUNE

    @property
    def on_board(self) -> bool:
        return self.zone == Zone.BOARD

    @property
    def at_battlefield(self) -> bool:
        return self.on_board and self.location != BASE

    @property
    def ready(self) -> bool:
        return not self.exhausted

    def clear_temporary(self) -> None:
        """CR 124.1 – leaving the board wipes damage, counters, mods, statuses."""
        self.damage = 0
        self.buffs = 0
        self.stunned = False
        self.empowered = False
        self.mods.clear()
        self.designation = None
        self.prevent = 0
        self.exhausted = False
        self.attachments.clear()
        self.attached_to = None
        self.once_per_turn_used.clear()
        self.moves_this_turn = 0

    def expire(self, scope: str) -> None:
        self.mods = [m for m in self.mods if m.expires != scope]

    def view(self) -> dict:
        return {
            "id": self.id, "card_id": self.card.id, "name": self.card.name,
            "type": self.card.type.value, "controller": self.controller,
            "location": self.location, "exhausted": self.exhausted, "damage": self.damage,
            "buffs": self.buffs, "stunned": self.stunned, "designation": self.designation,
            "attachments": list(self.attachments), "attached_to": self.attached_to,
            "image": self.card.image, "text": self.card.text,
            "domains": [d.value for d in self.card.domains],
        }


@dataclass
class Battlefield:
    obj: GameObject
    controller: Optional[int] = None
    contested_by: Optional[int] = None
    facedown: Optional[GameObject] = None
    showdown_staged: bool = False
    combat_staged: bool = False

    @property
    def id(self) -> str:
        return f"bf{self.obj.id}"

    @property
    def name(self) -> str:
        return self.obj.card.name

    def view(self) -> dict:
        return {"id": self.id, "name": self.name, "card_id": self.obj.card.id,
                "controller": self.controller, "contested_by": self.contested_by,
                "text": self.obj.card.text, "image": self.obj.card.image,
                "facedown": None if not self.facedown else {"controller": self.facedown.controller}}


@dataclass
class RunePool:
    """CR 165 – energy plus power by domain ('any' for universal power)."""
    energy: int = 0
    power: dict[str, int] = field(default_factory=dict)

    def add_power(self, dom: str, n: int = 1) -> None:
        self.power[dom] = self.power.get(dom, 0) + n

    def total_power(self) -> int:
        return sum(self.power.values())

    def empty(self) -> None:
        self.energy = 0
        self.power.clear()

    def can_cover(self, energy: int, power: list[str]) -> bool:
        return self.energy >= energy and _match_power(dict(self.power), list(power)) is not None

    def spend(self, energy: int, power: list[str]) -> bool:
        plan = _match_power(dict(self.power), list(power))
        if plan is None or self.energy < energy:
            return False
        self.energy -= energy
        for dom in plan:
            self.power[dom] -= 1
            if self.power[dom] <= 0:
                del self.power[dom]
        return True

    def view(self) -> dict:
        return {"energy": self.energy, "power": dict(self.power)}


def _match_power(available: dict[str, int], needs: list[str]) -> Optional[list[str]]:
    """Greedy matching of power needs against available power.

    Specific-domain needs are matched first (with that domain, then with 'any'
    power), then [A] needs take whatever is left."""
    used: list[str] = []
    specific = [n for n in needs if n != ANY_POWER]
    anys = [n for n in needs if n == ANY_POWER]
    for n in specific:
        if available.get(n, 0) > 0:
            available[n] -= 1
            used.append(n)
        elif available.get(ANY_POWER, 0) > 0:
            available[ANY_POWER] -= 1
            used.append(ANY_POWER)
        else:
            return None
    for _ in anys:
        for dom, cnt in available.items():
            if cnt > 0:
                available[dom] -= 1
                used.append(dom)
                break
        else:
            return None
    return used


@dataclass
class Player:
    idx: int
    name: str
    kind: str                       # "human" (physical cards) | "ai"
    legend: Optional[GameObject] = None
    champion_zone: Optional[GameObject] = None
    hand: list[GameObject] = field(default_factory=list)
    deck: list[GameObject] = field(default_factory=list)   # top = index 0
    trash: list[GameObject] = field(default_factory=list)
    banishment: list[GameObject] = field(default_factory=list)
    runes: list[GameObject] = field(default_factory=list)      # on board
    rune_deck: list[GameObject] = field(default_factory=list)  # top = index 0
    pool: RunePool = field(default_factory=RunePool)
    points: int = 0
    xp: int = 0
    scored_this_turn: set[str] = field(default_factory=set)
    cards_finalized_this_turn: int = 0
    conquered_this_turn: set[str] = field(default_factory=set)
    # Physical-card mode flags
    hand_known: bool = True        # False: hand is in the human's physical hands
    honor_mode: bool = False       # True: do not enforce costs for this player
    deck_list: dict[str, int] = field(default_factory=dict)   # card_id -> copies (physical)
    played_from_list: dict[str, int] = field(default_factory=dict)
    mulligan_done: bool = False
    first_turn_done: bool = False

    @property
    def is_ai(self) -> bool:
        return self.kind == "ai"

    def rune_domains(self) -> list[Domain]:
        doms = []
        for r in self.runes + self.rune_deck:
            for d in r.card.domains:
                if d not in doms:
                    doms.append(d)
        return doms

    def view(self, reveal_hand: bool = False) -> dict:
        return {
            "idx": self.idx, "name": self.name, "kind": self.kind, "points": self.points,
            "xp": self.xp, "hand_size": len(self.hand), "deck_size": len(self.deck),
            "rune_deck_size": len(self.rune_deck), "trash": [o.view() for o in self.trash],
            "banishment_size": len(self.banishment),
            "legend": self.legend.view() if self.legend else None,
            "champion_zone": self.champion_zone.view() if self.champion_zone else None,
            "runes": [o.view() for o in self.runes], "pool": self.pool.view(),
            "hand": [o.view() for o in self.hand] if reveal_hand else None,
            "hand_known": self.hand_known, "honor_mode": self.honor_mode,
            "scored_this_turn": sorted(self.scored_this_turn),
        }


# --------------------------------------------------------------------------
# Prompts: how the engine asks a controller to decide something
# --------------------------------------------------------------------------

@dataclass
class Prompt:
    """A decision request. ``kind`` tells the UI/AI what is being asked:

    main_action      – your Main Phase: play / move / ability / hide / end_turn
    reaction         – a chain item is pending; play a Reaction or pass
    showdown         – you have Focus; play an Action/Reaction or pass
    choose           – pick ``min``..``max`` of ``options`` (targets, modes, cards)
    yes_no           – a yes/no question (optional costs, "you may")
    assign_damage    – split ``amount`` damage among ``options`` units
    declare_runes    – (physical) which rune domains did you channel
    manual_effect    – (physical) resolve this card text by hand
    mulligan         – choose up to 2 cards to set aside
    choose_battlefield – which staged showdown/combat to open first
    """
    kind: str
    player: int
    text: str = ""
    options: list[dict] = field(default_factory=list)
    min: int = 0
    max: int = 1
    amount: int = 0
    context: dict = field(default_factory=dict)
    id: int = field(default_factory=next_id)

    def view(self) -> dict:
        return {"id": self.id, "kind": self.kind, "player": self.player, "text": self.text,
                "options": self.options, "min": self.min, "max": self.max,
                "amount": self.amount, "context": self.context}
