"""Card data model.

Everything the engine knows about a card comes from these dataclasses. They are
built from the JSON in ``data/`` by :mod:`riftbound.cards.database` and the
rules text is turned into structured abilities by :mod:`riftbound.cards.parser`.

Rule references in comments ("CR 134") point at the Riftbound Core Rules
(revision 2026-10-09) section numbers.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class Domain(str, Enum):
    """CR 134 — the six domains, with the shorthand used in printed costs."""

    FURY = "fury"      # [R] red
    CALM = "calm"      # [G] green
    MIND = "mind"      # [B] blue
    BODY = "body"      # [O] orange
    CHAOS = "chaos"    # [P] purple
    ORDER = "order"    # [Y] yellow

    @property
    def symbol(self) -> str:
        return {
            Domain.FURY: "R", Domain.CALM: "G", Domain.MIND: "B",
            Domain.BODY: "O", Domain.CHAOS: "P", Domain.ORDER: "Y",
        }[self]

    @classmethod
    def from_symbol(cls, s: str) -> Optional["Domain"]:
        s = s.strip().upper()
        for d in cls:
            if d.symbol == s or d.value.upper() == s:
                return d
        return None


# Power cost entries: a Domain value, or ANY_POWER for [A] (any domain).
ANY_POWER = "any"


class CardType(str, Enum):
    UNIT = "unit"
    SPELL = "spell"
    GEAR = "gear"
    RUNE = "rune"
    BATTLEFIELD = "battlefield"
    LEGEND = "legend"


@dataclass
class Cost:
    """CR 131 — energy (the numeral) plus a list of power symbols."""

    energy: int = 0
    power: list[str] = field(default_factory=list)  # Domain values or ANY_POWER

    def total_power(self) -> int:
        return len(self.power)

    def __str__(self) -> str:
        sym = "".join(
            "[A]" if p == ANY_POWER else "[C]" if p == "own" else f"[{Domain(p).symbol}]" for p in self.power
        )
        return f"[{self.energy}]{sym}"


@dataclass
class Card:
    id: str                       # collector id, e.g. "OGN-030"
    name: str                     # "Jinx, Demolitionist"
    type: CardType
    text: str = ""                # printed rules text
    effect_text: str = ""         # CR 136 — only on Equipment
    domains: list[Domain] = field(default_factory=list)
    cost: Cost = field(default_factory=Cost)
    might: Optional[int] = None   # units only
    might_bonus: Optional[int] = None  # equipment only (CR 137)
    supertypes: list[str] = field(default_factory=list)  # "champion", "signature"
    tags: list[str] = field(default_factory=list)
    rarity: str = ""
    set_code: str = ""
    collector_number: str = ""
    image: str = ""               # URL or local path, may be empty
    is_token: bool = False
    # Filled in by the parser:
    keywords: dict[str, Any] = field(default_factory=dict)   # {"assault": 2, "tank": True}
    abilities: list["Ability"] = field(default_factory=list)
    effect_abilities: list["Ability"] = field(default_factory=list)  # from effect_text (CR 136)
    parse_notes: list[str] = field(default_factory=list)      # what we could not parse

    # ----- convenience -------------------------------------------------
    @property
    def is_unit(self) -> bool:
        return self.type == CardType.UNIT

    @property
    def is_spell(self) -> bool:
        return self.type == CardType.SPELL

    @property
    def is_gear(self) -> bool:
        return self.type == CardType.GEAR

    @property
    def is_permanent(self) -> bool:  # CR 133.4.a
        return self.type in (CardType.UNIT, CardType.GEAR)

    @property
    def is_champion(self) -> bool:
        return "champion" in self.supertypes

    @property
    def is_equipment(self) -> bool:
        return self.is_gear and "Equipment" in self.tags

    @property
    def champion_tag(self) -> Optional[str]:
        """Tags that link legends/champions/signatures (CR 133.8.b)."""
        for t in self.tags:
            if t in CHAMPION_TAGS:
                return t
        return None

    def has_keyword(self, kw: str) -> bool:
        return kw.lower() in self.keywords

    @property
    def ai_playable(self) -> bool:
        """True when every ability was understood by the parser.

        The AI only puts fully-understood cards in its decks so it never has to
        resolve text it cannot execute. Human (physical) players can play any
        card; unparsed effects are resolved manually through the UI.
        """
        return not any(a.manual for a in self.abilities + self.effect_abilities)

    def short(self) -> str:
        m = f" {self.might}M" if self.might is not None else ""
        return f"{self.name} ({self.cost}{m})"

    def view(self) -> dict:
        """JSON shape used by the web UI."""
        return {
            "id": self.id, "name": self.name, "type": self.type.value, "text": self.text,
            "effect_text": self.effect_text, "cost": str(self.cost), "energy": self.cost.energy,
            "power": list(self.cost.power), "might": self.might, "domains": [d.value for d in self.domains],
            "supertypes": list(self.supertypes), "tags": list(self.tags), "set": self.set_code,
            "number": self.collector_number, "image": self.image, "keywords": list(self.keywords),
            "ai_playable": self.ai_playable, "notes": list(self.parse_notes),
        }


# --------------------------------------------------------------------------
# Structured abilities (output of the parser)
# --------------------------------------------------------------------------

class AbilityKind(str, Enum):
    KEYWORD = "keyword"        # a bare keyword like [Tank]
    PASSIVE = "passive"        # CR 363 statement of fact
    TRIGGERED = "triggered"    # CR 382 "When ..."/"At ..."
    ACTIVATED = "activated"    # CR 376 "COST: effect"
    EFFECT = "effect"          # plain imperative text (spell bodies)
    PLAY_RESTRICTION = "play_restriction"


class Trigger(str, Enum):
    PLAY = "play"                # When you play me / When this is played
    ATTACK = "attack"            # When I attack
    DEFEND = "defend"            # When I defend
    CONQUER = "conquer"          # When I/you conquer (here)
    HOLD = "hold"                # When I/you hold (here)
    DIE = "die"                  # Deathknell / When I die
    MOVE = "move"                # When I move
    BEGINNING = "beginning"      # At the start of your Beginning Phase
    MAIN_START = "main_start"    # At the start of your Main Phase
    END_TURN = "end_turn"        # At the end of your turn
    FRIENDLY_UNIT_DIES = "friendly_unit_dies"
    ENEMY_UNIT_DIES = "enemy_unit_dies"
    YOU_PLAY_SPELL = "you_play_spell"
    YOU_PLAY_UNIT = "you_play_unit"
    SCORE_HERE = "score_here"    # battlefield: When you score here
    PLAYER_PLAYS_SPELL = "player_plays_spell"
    UNKNOWN = "unknown"


@dataclass
class TargetSpec:
    """Who/what an instruction acts on. ``kind`` is unit/gear/rune/legend/
    battlefield/player/self/it (``it`` = the previous instruction's target)."""

    kind: str = "unit"
    owner: str = "any"            # friendly / enemy / any
    count: str = "1"              # "1", "all", "up_to_N", "any", "N"
    location: str = "any"         # any / here / battlefield / base / another
    min_might: Optional[int] = None
    max_might: Optional[int] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> str:
        parts = []
        if self.count == "all":
            parts.append("all")
        elif self.count.startswith("up_to_"):
            parts.append(f"up to {self.count[6:]}")
        elif self.count == "any":
            parts.append("any number of")
        elif self.count != "1":
            parts.append(self.count)
        else:
            parts.append("a")
        if self.owner != "any":
            parts.append(self.owner)
        parts.append(self.kind)
        if self.location == "here":
            parts.append("here")
        elif self.location == "battlefield":
            parts.append("at a battlefield")
        elif self.location == "base":
            parts.append("in a base")
        return " ".join(parts)


@dataclass
class Instruction:
    """One imperative (CR 135.2.b): ``action`` + its complement.

    Supported actions (see ``riftbound.engine.effects``): deal, draw, buff,
    kill, stun, might (give +/-N), grant (keyword), move_to_base, move_here,
    ready, exhaust, heal, channel, add, recycle_trash, token, predict, discard,
    gain_points, recall, banish, counter, prevent, play_from_hand, raw.
    """

    action: str
    target: Optional[TargetSpec] = None
    amount: Any = None            # int or a formula string like "my_might"
    value: Any = None             # extra payload (keyword name, token spec, domain...)
    optional: bool = False        # "you may ..."
    condition: Optional[str] = None  # raw "if ..." clause (evaluated where supported)
    raw: str = ""

    def __str__(self) -> str:
        return self.raw or self.action


@dataclass
class Ability:
    kind: AbilityKind
    text: str
    keyword: Optional[str] = None            # for KEYWORD / dependent keyword
    keyword_value: Any = None                # e.g. Assault 2 -> 2
    trigger: Optional[Trigger] = None
    trigger_condition: Optional[str] = None  # extra "if ..." right after the trigger
    cost: Optional["AbilityCost"] = None     # for ACTIVATED
    instructions: list[Instruction] = field(default_factory=list)
    dependent_on: Optional[str] = None       # "legion" / "level:3" / "empowered"
    once_per_turn: bool = False
    permissions: set[str] = field(default_factory=set)   # {"action", "reaction"}
    manual: bool = False                     # True when not fully parsed

    def summary(self) -> str:
        if self.kind == AbilityKind.KEYWORD:
            return f"[{self.keyword}{'' if self.keyword_value in (None, True) else ' ' + str(self.keyword_value)}]"
        return self.text


@dataclass
class AbilityCost:
    exhaust_self: bool = False
    energy: int = 0
    power: list[str] = field(default_factory=list)
    other: list[str] = field(default_factory=list)   # unparsed non-resource costs e.g. "Kill this"


# Tags that link Legends, Champion Units and Signature cards (CR 763.1 lists
# every tag; these are the champion ones).
CHAMPION_TAGS = {
    "Ahri", "Akali", "Akshan", "Ambessa", "Anivia", "Annie", "Aphelios", "Ashe", "Azir",
    "Bard", "Blitzcrank", "Caitlyn", "Darius", "Diana", "Dr. Mundo", "Draven", "Ekko",
    "Evelynn", "Ezreal", "Fiora", "Fizz", "Galio", "Gangplank", "Garen", "Graves",
    "Heimerdinger", "Hwei", "Illaoi", "Irelia", "Ivern", "Janna", "Jarvan IV", "Jax",
    "Jayce", "Jhin", "Jinx", "K'Sante", "Kai'Sa", "Karma", "Karthus", "Katarina", "Kayle",
    "Kayn", "Kennen", "Kha'Zix", "Kog'Maw", "LeBlanc", "Lee Sin", "Leona", "Lillia",
    "Lucian", "Lulu", "Lux", "Malzahar", "Master Yi", "Mel", "Miss Fortune", "Mordekaiser",
    "Morgana", "Nami", "Nasus", "Neeko", "Nidalee", "Nilah", "Nocturne", "Orianna", "Ornn",
    "Poppy", "Pyke", "Qiyana", "Rek'Sai", "Rell", "Renata Glasc", "Renekton", "Rengar",
    "Riven", "Rumble", "Seraphine", "Sett", "Shen", "Sivir", "Sona", "Soraka", "Swain",
    "Syndra", "Taric", "Teemo", "Tryndamere", "Twisted Fate", "Udyr", "Vayne", "Vex", "Vi",
    "Viktor", "Volibear", "Warwick", "Xerath", "Xin Zhao", "Yasuo", "Yone", "Yuumi", "Zed",
    "Ziggs", "Zilean",
}
