"""Turn printed rules text into structured :class:`Ability` objects.

Riftbound card text is fairly regular ("Deal 4 to a unit at a battlefield.
Draw 1."), so a template/regex approach covers most keywords and the common
instruction shapes. Anything we cannot understand is kept as a ``raw``
instruction and the ability is flagged ``manual`` so the engine knows a human
has to resolve it (and the AI never picks that card).

The parser is deliberately tolerant about notation because different data
sources write symbols differently: ``[E]``/``{E}``/``[T]`` for exhaust,
``[M]``/``[Might]``, ``[>]``/``—``/``:`` after keywords, etc.
"""
from __future__ import annotations

import re
from typing import Optional

from .schema import (
    ANY_POWER, Ability, AbilityCost, AbilityKind, Card, Domain, Instruction,
    TargetSpec, Trigger,
)

# Keywords whose behaviour is implemented directly by the engine (CR 800).
SIMPLE_KEYWORDS = {
    "accelerate", "action", "reaction", "assault", "deathknell", "deflect",
    "ganking", "hidden", "legion", "shield", "tank", "temporary", "vision",
    "equip", "quick-draw", "repeat", "weaponmaster", "ambush", "hunt", "level",
    "unique", "backline", "empower", "empowered", "flow", "deploy", "disarm",
    "show off",
}
VALUED_KEYWORDS = {"assault", "deflect", "shield", "hunt", "level", "disarm"}
DEPENDENT_KEYWORDS = {"legion", "level", "empowered"}

# --------------------------------------------------------------------------
# normalisation
# --------------------------------------------------------------------------

# Symbols as the community card API writes them (":rb_might:" etc.) -> bracket form.
_SOURCE_SYMBOLS = [
    (re.compile(r"<br\s*/?>", re.I), "\n"),
    (re.compile(r"</?[a-z]+[^>]*>", re.I), ""),            # any other html tag
    (re.compile(r":rb_might:"), "[M]"),
    (re.compile(r":rb_exhaust:"), "[E]"),
    (re.compile(r":rb_energy_(\d+):"), r"[\1]"),
    (re.compile(r":rb_rune_rainbow:"), "[A]"),
    (re.compile(r":rb_rune_fury:"), "[R]"),
    (re.compile(r":rb_rune_calm:"), "[G]"),
    (re.compile(r":rb_rune_mind:"), "[B]"),
    (re.compile(r":rb_rune_body:"), "[O]"),
    (re.compile(r":rb_rune_chaos:"), "[P]"),
    (re.compile(r":rb_rune_order:"), "[Y]"),
    (re.compile(r":rb_[a-z0-9_]+:"), ""),
    (re.compile(r"\[NO TEXT\]", re.I), ""),
    (re.compile(r"&amp;"), "&"),
    (re.compile(r"&nbsp;"), " "),
    (re.compile(r"[’]"), "'"),
]


_BRACKET_VERBS = re.compile(r"\[(Add|Buff|Stun|Mighty|Predict|Burn|Empower|Disempower)\]", re.I)


def clean_symbols(text: str) -> str:
    """Rewrite source-specific markup into the bracket notation the parser reads.
    Keeps reminder text (used by the importer so stored card text stays readable)."""
    import html
    text = html.unescape(text or "")
    for rx, rep in _SOURCE_SYMBOLS:
        text = rx.sub(rep, text)
    # The API brackets some verbs like keywords ("[Add] [1]", "[Buff] a unit"); use plain words.
    text = _BRACKET_VERBS.sub(lambda m: m.group(1)[0].upper() + m.group(1)[1:].lower(), text)
    return text


_SYMBOL_MAP = [
    (re.compile(r"\{([^{}]+)\}"), r"[\1]"),                 # {E} -> [E]
    (re.compile(r"\[(?:Exhaust|T)\]", re.I), "[E]"),
    (re.compile(r"\[(?:Might|S)\]", re.I), "[M]"),
    (re.compile(r"\[(?:Fury|Red)\]", re.I), "[R]"),
    (re.compile(r"\[(?:Calm|Green)\]", re.I), "[G]"),
    (re.compile(r"\[(?:Mind|Blue)\]", re.I), "[B]"),
    (re.compile(r"\[(?:Body|Orange)\]", re.I), "[O]"),
    (re.compile(r"\[(?:Chaos|Purple)\]", re.I), "[P]"),
    (re.compile(r"\[(?:Order|Yellow)\]", re.I), "[Y]"),
    (re.compile(r"\[(?:Any|Rainbow)\]", re.I), "[A]"),
    (re.compile(r"\[Energy\s*(\d+)\]", re.I), r"[\1]"),
    (re.compile(r"\[>\]|\[->\]|\s[—–]\s|\s-\s(?=[A-Z])"), " > "),  # keyword separators
    (re.compile(r"\((?:[^()]|\([^()]*\))*\)"), ""),      # reminder text
    (re.compile(r"[ \t]+"), " "),
]


def normalise(text: str) -> str:
    text = clean_symbols(text.replace("\r", "\n"))
    for rx, rep in _SYMBOL_MAP:
        text = rx.sub(rep, text)
    # Plain-word costs sometimes appear as "Exhaust:" rather than "[E]:".
    text = re.sub(r"^\s*Exhaust\s*(?=[:,])", "[E]", text, flags=re.I | re.M)
    return "\n".join(line.strip() for line in text.split("\n") if line.strip())


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

NUM_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
             "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}


def _num(s: str) -> Optional[int]:
    s = s.strip().lower()
    if s.isdigit():
        return int(s)
    return NUM_WORDS.get(s)


KEYWORD_TOKEN = re.compile(
    r"\[(Accelerate|Action|Reaction|Assault|Deathknell|Deflect|Ganking|Hidden|Legion|"
    r"Shield|Tank|Temporary|Vision|Equip|Quick-Draw|Repeat|Weaponmaster|Ambush|Hunt|"
    r"Level|Unique|Backline|Empower|Empowered|Flow|Deploy|Disarm|Show Off)"
    r"(?:\s+(\d+))?\]",
    re.I,
)

COST_TOKEN = re.compile(r"\[(\d+|E|A|C|R|G|B|O|P|Y)\]", re.I)


def parse_resource_cost(s: str, card_domains: list[Domain]) -> tuple[int, list[str], bool]:
    """Return (energy, power_list, exhaust_self) from a string of cost tokens."""
    energy, power, exhaust = 0, [], False
    for tok in COST_TOKEN.findall(s):
        t = tok.upper()
        if t.isdigit():
            energy += int(t)
        elif t == "E":
            exhaust = True
        elif t == "A":
            power.append(ANY_POWER)
        elif t == "C":
            # [C] = one power of this card's own domain (CR 135.2.e.6).
            if len(card_domains) == 1:
                power.append(card_domains[0].value)
            else:
                power.append(ANY_POWER if not card_domains else "own")
        else:
            d = Domain.from_symbol(t)
            if d:
                power.append(d.value)
    return energy, power, exhaust


# --------------------------------------------------------------------------
# target grammar
# --------------------------------------------------------------------------

TARGET_RX = re.compile(
    r"^(?P<count>all|each|any number of|up to (?:\d+|\w+)|another|an?|\d+|one|two|three)?\s*"
    r"(?P<other>other\s+)?"
    r"(?P<owner>friendly|enemy|your|their)?\s*"
    r"(?P<kind>units?|gears?|runes?|legends?|battlefields?|cards?|permanents?|players?|opponents?)"
    r"(?P<rest>.*)$",
    re.I,
)


def parse_target(s: str) -> Optional[TargetSpec]:
    s = s.strip().rstrip(".").strip()
    low = s.lower()
    if low in ("me", "this", "myself", "this unit", "this gear"):
        return TargetSpec(kind="self")
    if low in ("it", "that unit", "that gear", "them", "that card", "the chosen unit"):
        return TargetSpec(kind="it")
    low = re.sub(r"\s+(you|they) control$", lambda m: "", low)
    low = re.sub(r"\bunits?, gear,? and/or runes?\b", "cards", low)
    low = re.sub(r"\bunits? (?:and/or|or|and) gear\b", "permanents", low)
    low = re.sub(r"\bgear (?:and/or|or|and) units?\b", "permanents", low)
    m = TARGET_RX.match(low)
    if not m:
        return None
    spec = TargetSpec()
    cnt = (m.group("count") or "a").strip()
    if cnt in ("all", "each"):
        spec.count = "all"
    elif cnt == "any number of":
        spec.count = "any"
    elif cnt.startswith("up to"):
        n = _num(cnt.split()[-1])
        spec.count = f"up_to_{n or 1}"
    elif cnt == "another":
        spec.count = "1"
        spec.extra["another"] = True
    else:
        n = _num(cnt)
        spec.count = str(n or 1)
    if m.group("other"):
        spec.extra["another"] = True
    owner = (m.group("owner") or "").lower()
    if owner in ("friendly", "your"):
        spec.owner = "friendly"
    elif owner in ("enemy", "their"):
        spec.owner = "enemy"
    kind = m.group("kind").lower().rstrip("s")
    if kind == "opponent":
        kind, spec.owner = "player", "enemy"
    spec.kind = kind
    rest = (m.group("rest") or "").strip()
    if re.search(r"\bhere\b|at my battlefield|at this battlefield", rest):
        spec.location = "here"
    elif re.search(r"at (?:a|an enemy|an occupied|any) battlefield", rest):
        spec.location = "battlefield"
    elif re.search(r"in (?:a|your|their|its) base", rest):
        spec.location = "base"
    elif re.search(r"at another location|at a different location", rest):
        spec.location = "another"
    if re.search(r"\byou control\b|\bfriendly\b", rest):
        spec.owner = "friendly"
    if re.search(r"\bthey control\b|\benemy\b|an opponent controls", rest):
        spec.owner = "enemy"
    mm = re.search(r"with (?:\[M\]|might) (\d+) or (greater|more|less|fewer)", rest)
    if mm:
        n, cmp = int(mm.group(1)), mm.group(2)
        if cmp in ("greater", "more"):
            spec.min_might = n
        else:
            spec.max_might = n
    mm = re.search(r"with (\d+) or (less|fewer|more|greater) (?:\[M\]|might)", rest)
    if mm:
        n, cmp = int(mm.group(1)), mm.group(2)
        if cmp in ("greater", "more"):
            spec.min_might = n
        else:
            spec.max_might = n
    if re.search(r"\bmighty\b", rest):
        spec.min_might = 5
    if re.search(r"\bexhausted\b", rest):
        spec.extra["exhausted"] = True
    if re.search(r"\bready\b", rest):
        spec.extra["ready"] = True
    if re.search(r"\bstunned\b", rest):
        spec.extra["stunned"] = True
    # Anything else left over means a condition we don't model -> unknown.
    leftover = re.sub(
        r"\b(here|at (a|an enemy|an occupied|any|my|this) battlefield|in (a|your|their|its) base|"
        r"you control|they control|an opponent controls|friendly|enemy|with (\[M\]|might) \d+ or (greater|more|less|fewer)|"
        r"with \d+ or (less|fewer|more|greater) (\[M\]|might)|mighty|exhausted|ready|stunned|at another location|at a different location|and|or|that|is)\b",
        "", rest).strip(" ,.")
    if leftover:
        spec.extra["unknown"] = leftover
    return spec


# --------------------------------------------------------------------------
# instruction templates
# --------------------------------------------------------------------------

AMOUNT = r"(?P<amount>\d+|a|an|one|two|three|four|five|damage equal to (?:my|its|their|that unit's) might|that much|x)"
TGT = r"(?P<target>.+?)"

INSTRUCTION_TEMPLATES: list[tuple[str, re.Pattern]] = [
    ("deal",       re.compile(rf"^deal {AMOUNT}(?: damage)? to {TGT}$", re.I)),
    ("deal_split", re.compile(rf"^deal {AMOUNT}(?: damage)? split among {TGT}$", re.I)),
    ("draw",       re.compile(rf"^draw {AMOUNT}(?: cards?)?$", re.I)),
    ("buff",       re.compile(rf"^buff {TGT}$", re.I)),
    ("kill",       re.compile(rf"^kill {TGT}$", re.I)),
    ("stun",       re.compile(rf"^stun {TGT}$", re.I)),
    ("might",      re.compile(rf"^give {TGT} (?P<sign>[+-])(?P<amount>\d+) \[M\](?P<dur> this turn| this combat)?(?:, to a minimum of (?P<min>\d+) \[M\])?$", re.I)),
    ("might_self", re.compile(r"^(?:i (?:get|have)|get|gain) (?P<sign>[+-])(?P<amount>\d+) \[M\](?P<dur> this turn| this combat)$", re.I)),
    ("grant",      re.compile(rf"^give {TGT} (?P<kws>\[[A-Za-z -]+?(?: \d+)?\](?:,? and \[[A-Za-z -]+?(?: \d+)?\])*)(?P<dur> this turn)?$", re.I)),
    ("grant_self", re.compile(r"^(?:i (?:have|gain)|gain) \[(?P<kw>[A-Za-z -]+?)(?: (?P<kwval>\d+))?\](?P<dur> this turn)?$", re.I)),
    ("move_to_base", re.compile(rf"^(?:move|return) {TGT} to (?:its |their |my |your )?base$", re.I)),
    ("move_here",  re.compile(rf"^move {TGT} (?:here|to (?:this|my) battlefield)$", re.I)),
    ("move",       re.compile(rf"^move {TGT}$", re.I)),
    ("recall",     re.compile(rf"^recall {TGT}$", re.I)),
    ("ready",      re.compile(rf"^ready {TGT}$", re.I)),
    ("exhaust",    re.compile(rf"^exhaust {TGT}$", re.I)),
    ("heal",       re.compile(rf"^heal {TGT}$", re.I)),
    ("channel",    re.compile(rf"^channel {AMOUNT} runes?(?P<exh> exhausted)?$", re.I)),
    ("add",        re.compile(r"^add (?P<tokens>(?:\[(?:\d+|A|C|R|G|B|O|P|Y)\])+)$", re.I)),
    ("recycle_trash", re.compile(rf"^recycle {AMOUNT}(?: cards?)? from your trash$", re.I)),
    ("recycle",    re.compile(rf"^recycle {TGT}$", re.I)),
    ("token",      re.compile(r"^(?:play|create) (?:a|an|two|three|\d+) (?:ready )?(?P<might>\d+) \[M\] (?P<name>[A-Za-z' ]+?) (?:unit )?tokens?(?: with \[(?P<kw>[A-Za-z]+)\])?(?P<where> here| into your base| to your base| there)?(?: exhausted)?$", re.I)),
    ("predict",    re.compile(r"^predict(?: (?P<amount>\d+))?$", re.I)),
    ("discard",    re.compile(rf"^discard {AMOUNT}(?: cards?)?$", re.I)),
    ("gain_points", re.compile(r"^(?:gain|score) (?P<amount>\d+|a) points?$", re.I)),
    ("opponent_gains_point", re.compile(r"^(?:choose an opponent\. )?(?:they|an opponent) gains? (?P<amount>\d+) points?$", re.I)),
    ("banish",     re.compile(rf"^banish {TGT}$", re.I)),
    ("counter",    re.compile(rf"^counter (?P<target>an? (?:enemy )?(?:spell|ability)(?: that costs no more than .+)?)$", re.I)),
    ("controller_draws", re.compile(r"^its controller draws (?P<amount>\d+)$", re.I)),
    ("prevent",    re.compile(r"^prevent the next (?P<amount>\d+|all) damage that would be dealt to (?P<target>.+?) this turn$", re.I)),
    ("gain_xp",    re.compile(r"^(?:gain|get) (?P<amount>\d+) xp$", re.I)),
    ("ready_runes", re.compile(r"^ready (?:up to )?(?P<amount>\d+|all|your) (?:friendly )?runes$", re.I)),
    ("burn",       re.compile(rf"^burn {AMOUNT}$", re.I)),
    ("empower",    re.compile(rf"^empower (?P<target>.+?)$", re.I)),
    ("disempower", re.compile(rf"^disempower (?P<target>.+?)$", re.I)),
    ("play_from_hand", re.compile(r"^(?:you may )?play (?:a|an) (?P<kind>unit|gear|spell|card) from your hand(?P<ign>, ignoring its costs?)?(?: to (?P<where>.+))?$", re.I)),
]

OPTIONAL_PREFIX = re.compile(r"^(?:you may|they may)\s+", re.I)
CONDITION_PREFIX = re.compile(r"^(?:if|while) (?P<cond>[^,]+?),\s*(?P<rest>.+)$", re.I)
CONDITION_SUFFIX = re.compile(r"^(?P<rest>.+?)\s+(?:if|while) (?P<cond>.+)$", re.I)


def _resolve_amount(a: Optional[str]):
    if a is None:
        return None
    a = a.strip().lower()
    if a.startswith("damage equal to"):
        return "my_might" if "my" in a else "its_might"
    if a in ("that much", "x"):
        return "that_much"
    return _num(a) if _num(a) is not None else a


def parse_instruction(sentence: str, card_domains: list[Domain]) -> Instruction:
    raw = sentence.strip().rstrip(".").strip()
    s = raw
    optional = False
    condition = None
    m = OPTIONAL_PREFIX.match(s)
    if m:
        optional = True
        s = s[m.end():]
    m = CONDITION_PREFIX.match(s)
    if m:
        condition, s = m.group("cond"), m.group("rest")
    else:
        m = CONDITION_SUFFIX.match(s)
        if m and not re.search(r"\bwith\b", m.group("cond")):
            condition, s = m.group("cond"), m.group("rest")
    s = s.strip().rstrip(".")
    for action, rx in INSTRUCTION_TEMPLATES:
        m = rx.match(s)
        if not m:
            continue
        gd = m.groupdict()
        ins = Instruction(action=action, optional=optional, condition=condition, raw=raw)
        tgt = gd.get("target")
        if action == "counter":
            t = gd["target"].lower()
            me = re.search(r"no more than \[(\d+)\]", t)
            mp = re.findall(r"no more than ((?:\[[acrgbopy]\])+)", t)
            ins.target = TargetSpec(kind="chain_item", owner="enemy" if "enemy" in t else "any")
            ins.value = {"raw": t, "max_energy": int(me.group(1)) if me else None,
                         "max_power": sum(len(re.findall(r"\[", x)) for x in mp) if mp else None}
            return ins
        if tgt is not None:
            spec = parse_target(tgt)
            if spec is None or spec.extra.get("unknown"):
                return Instruction(action="raw", optional=optional, condition=condition, raw=raw)
            ins.target = spec
        if "amount" in gd and gd["amount"] is not None:
            ins.amount = _resolve_amount(gd["amount"])
        if action in ("might", "might_self"):
            ins.amount = int(gd["amount"]) * (1 if gd["sign"] == "+" else -1)
            ins.value = {"duration": "turn" if gd.get("dur") else "permanent",
                         "min": int(gd["min"]) if gd.get("min") else None}
            if action == "might_self":
                ins.action, ins.target = "might", TargetSpec(kind="self")
        elif action in ("grant", "grant_self"):
            if action == "grant":
                kws = [(k.lower(), int(v) if v else True)
                       for k, v in re.findall(r"\[([A-Za-z -]+?)(?: (\d+))?\]", gd["kws"])]
            else:
                kws = [(gd["kw"].lower(), int(gd["kwval"]) if gd.get("kwval") else True)]
            if any(k not in SIMPLE_KEYWORDS for k, _ in kws):
                return Instruction(action="raw", optional=optional, condition=condition, raw=raw)
            ins.value = {"keywords": kws, "duration": "turn" if gd.get("dur") else "permanent"}
            if action == "grant_self":
                ins.action, ins.target = "grant", TargetSpec(kind="self")
        elif action == "add":
            e, p, _ = parse_resource_cost(gd["tokens"], card_domains)
            ins.value = {"energy": e, "power": p}
        elif action == "channel":
            ins.amount = _resolve_amount(gd["amount"]) or 1
            ins.value = {"exhausted": bool(gd.get("exh"))}
        elif action == "token":
            ins.value = {"might": int(gd["might"]), "name": gd["name"].strip().title(),
                         "keyword": (gd.get("kw") or "").lower() or None,
                         "where": (gd.get("where") or "").strip() or "base",
                         "count": _num(s.split()[1]) or 1}
        elif action == "predict":
            ins.amount = int(gd["amount"]) if gd.get("amount") else 1
        elif action in ("gain_points", "opponent_gains_point", "gain_xp"):
            ins.amount = _num(gd["amount"]) or 1
        elif action == "ready_runes":
            ins.amount = 99 if gd["amount"] in ("all", "your") else int(gd["amount"])
        elif action == "prevent":
            ins.amount = 999 if gd["amount"].lower() == "all" else int(gd["amount"])
        elif action == "play_from_hand":
            ins.value = {"kind": gd["kind"].lower(), "ignore_cost": bool(gd.get("ign")),
                         "where": gd.get("where")}
        elif action == "counter":
            ins.target = TargetSpec(kind="chain_item")
        return ins
    return Instruction(action="raw", optional=optional, condition=condition, raw=raw)


SENTENCE_SPLIT = re.compile(r"(?<=[.!])\s+|\s*;\s*|,\s*then\s+|\.\s*then\s+", re.I)


FIGHT_RX = re.compile(
    r"^choose a friendly unit and an enemy unit(?: at the same location| here)?\.\s*they deal damage equal to their mights to each other\.?$",
    re.I)
MOVE_HERE_WHOLE = re.compile(r"^you may move an enemy unit to this battlefield\.?$", re.I)


def parse_effect(text: str, card_domains: list[Domain]) -> list[Instruction]:
    text = text.strip()
    if not text:
        return []
    if FIGHT_RX.match(text):
        return [Instruction(action="fight", raw=text,
                            target=TargetSpec(kind="unit", owner="friendly"),
                            value={"second": TargetSpec(kind="unit", owner="enemy")})]
    out = []
    for sentence in SENTENCE_SPLIT.split(text):
        sentence = sentence.strip()
        if not sentence:
            continue
        # "Deal 2 to a unit and draw 1" -> two instructions when both halves parse.
        if " and " in sentence:
            a, b = sentence.split(" and ", 1)
            ia, ib = parse_instruction(a, card_domains), parse_instruction(b, card_domains)
            if ia.action != "raw" and ib.action != "raw":
                out += [ia, ib]
                continue
        out.append(parse_instruction(sentence, card_domains))
    return out


# --------------------------------------------------------------------------
# trigger grammar
# --------------------------------------------------------------------------

TRIGGER_PATTERNS: list[tuple[Trigger, re.Pattern]] = [
    (Trigger.PLAY, re.compile(r"^when (?:you play (?:me|this)|i(?:'m| am) played|this is played)", re.I)),
    (Trigger.ATTACK, re.compile(r"^when i attack\b", re.I)),
    (Trigger.DEFEND, re.compile(r"^when i defend\b", re.I)),
    (Trigger.CONQUER, re.compile(r"^when (?:i|you) conquer( here)?\b", re.I)),
    (Trigger.HOLD, re.compile(r"^when (?:i|you) hold( here)?\b", re.I)),
    (Trigger.SCORE_HERE, re.compile(r"^when you score here\b", re.I)),
    (Trigger.DIE, re.compile(r"^when i die\b", re.I)),
    (Trigger.MOVE, re.compile(r"^when i move\b", re.I)),
    (Trigger.BEGINNING, re.compile(r"^at the start of your beginning phase", re.I)),
    (Trigger.MAIN_START, re.compile(r"^at the start of your main phase", re.I)),
    (Trigger.END_TURN, re.compile(r"^at the end of (?:your|this|the) turn", re.I)),
    (Trigger.FRIENDLY_UNIT_DIES, re.compile(r"^when another friendly unit dies", re.I)),
    (Trigger.ENEMY_UNIT_DIES, re.compile(r"^when an enemy unit dies", re.I)),
    (Trigger.YOU_PLAY_SPELL, re.compile(r"^when you play a spell", re.I)),
    (Trigger.YOU_PLAY_UNIT, re.compile(r"^when you play a(?:nother)? unit", re.I)),
    (Trigger.PLAYER_PLAYS_SPELL, re.compile(r"^when a player plays a spell", re.I)),
]

ATTACK_OR_DEFEND = re.compile(r"^when i attack or defend,?\s*(.*)$", re.I)
PLAY_OR_HOLD = re.compile(r"^when you play me or when i hold,?\s*(.*)$", re.I)


def parse_triggered(line: str, card_domains: list[Domain]) -> list[Ability]:
    """Return one or more triggered abilities (compound triggers split)."""
    m = ATTACK_OR_DEFEND.match(line)
    if m:
        return [_triggered(Trigger.ATTACK, m.group(1), line, card_domains),
                _triggered(Trigger.DEFEND, m.group(1), line, card_domains)]
    m = PLAY_OR_HOLD.match(line)
    if m:
        return [_triggered(Trigger.PLAY, m.group(1), line, card_domains),
                _triggered(Trigger.HOLD, m.group(1), line, card_domains)]
    for trig, rx in TRIGGER_PATTERNS:
        m = rx.match(line)
        if m:
            rest = line[m.end():].lstrip(" ,")
            # "When you play me, if I'm at a battlefield, draw 1" -> condition.
            cond = None
            cm = re.match(r"^(?:if|while) ([^,]+?),\s*(.+)$", rest, re.I)
            if cm:
                cond, rest = cm.group(1), cm.group(2)
            ab = _triggered(trig, rest, line, card_domains)
            ab.trigger_condition = cond
            return [ab]
    ab = Ability(kind=AbilityKind.TRIGGERED, text=line, trigger=Trigger.UNKNOWN,
                 instructions=[Instruction(action="raw", raw=line)], manual=True)
    return [ab]


def _triggered(trig: Trigger, effect: str, text: str, card_domains) -> Ability:
    ins = parse_effect(effect, card_domains)
    ab = Ability(kind=AbilityKind.TRIGGERED, text=text, trigger=trig, instructions=ins)
    ab.manual = any(i.action == "raw" for i in ins) or not ins
    return ab


# --------------------------------------------------------------------------
# line classification
# --------------------------------------------------------------------------

ACTIVATED_RX = re.compile(r"^(?P<perm>(?:\[(?:Action|Reaction)\]\s*>?\s*)?)(?P<cost>[^:]{1,80}):\s*(?P<effect>.+)$", re.I)
TRIGGER_START = re.compile(r"^(?:when|at the|the first time|once each turn, when)\b", re.I)
PLAY_RESTRICTION = re.compile(r"^play (?:me|this) only\b", re.I)
PASSIVE_MIGHT = re.compile(
    r"^(?P<who>(?:other )?friendly (?:\w+ )?units?(?: here| at my battlefield| at battlefields)?|units? here|i)"
    r" (?:have|has|get|gets) (?P<sign>[+-])(?P<amt>\d+) \[M\](?P<loc> here)?\s*(?P<cond>(?:while|if) .+)?$", re.I)
PASSIVE_KEYWORD = re.compile(
    r"^(?P<who>(?:other )?friendly (?:\w+ )?units?(?: here)?|units? here|i) (?:have|has) \[(?P<kw>[A-Za-z -]+?)(?: (?P<kwval>\d+))?\]\s*(?P<cond>(?:while|if) .+)?$", re.I)
ENTER_READY = re.compile(r"^i enter ready\b", re.I)


def _keyword_ability(name: str, value) -> Ability:
    name = name.lower()
    return Ability(kind=AbilityKind.KEYWORD, text=f"[{name}]", keyword=name, keyword_value=value)


def parse_card_text(card: Card) -> None:
    """Populate ``card.keywords``, ``card.abilities`` and ``card.parse_notes``."""
    card.keywords = {}
    card.abilities = []
    card.effect_abilities = []
    card.parse_notes = []
    etext = normalise(card.effect_text or "")
    for line in etext.split("\n"):
        if line:
            for ab in parse_line(line, card):
                card.effect_abilities.append(ab)
                if ab.manual:
                    card.parse_notes.append(f"unparsed effect text: {ab.text}")
    text = normalise(card.text or "")
    if not text:
        return
    for line in text.split("\n"):
        for ab in parse_line(line, card):
            card.abilities.append(ab)
            if ab.kind == AbilityKind.KEYWORD:
                if ab.keyword in VALUED_KEYWORDS:
                    card.keywords[ab.keyword] = card.keywords.get(ab.keyword, 0) + (
                        ab.keyword_value if isinstance(ab.keyword_value, int) else 1)
                else:
                    card.keywords[ab.keyword] = ab.keyword_value if ab.keyword_value is not None else True
            if ab.manual:
                card.parse_notes.append(f"unparsed: {ab.text}")


def parse_line(line: str, card: Card) -> list[Ability]:
    doms = card.domains
    line = line.strip()
    if line.endswith(".") and line.count(".") == 1:
        line = line[:-1].strip()
    if not line:
        return []
    # 1. a line that is only keywords: "[Accelerate] [Tank]"
    only_kw = KEYWORD_TOKEN.sub("", line).strip(" ,.")
    if not only_kw:
        return [_keyword_ability(m.group(1), int(m.group(2)) if m.group(2) else True)
                for m in KEYWORD_TOKEN.finditer(line)]

    # 2. keyword with a cost: Equip [2], Repeat [4][C], Flow [1][G], Empower [1]
    m = re.match(r"^\[?(Equip|Repeat|Flow|Empower)\]?\s*(?:>\s*)?((?:\[[^\]]+\]\s*)+)\.?\s*(?P<rest>.*)$", line, re.I)
    if m:
        kw = m.group(1).lower()
        e, p, exh = parse_resource_cost(m.group(2), doms)
        ab = Ability(kind=AbilityKind.KEYWORD, text=line, keyword=kw,
                     keyword_value={"energy": e, "power": p, "exhaust": exh})
        out = [ab]
        if m.group("rest"):
            out += parse_line(m.group("rest"), card)
        return out

    # 3. keyword-prefixed ability: "[Deathknell] > Draw 1", "[Legion] > I cost [2] less"
    m = re.match(r"^\[(?P<kw>[A-Za-z -]+?)(?: (?P<val>\d+))?\]\s*>\s*(?P<rest>.+)$", line, re.I)
    if m:
        kw = m.group("kw").lower()
        rest = m.group("rest")
        if kw == "deathknell":
            ab = _triggered(Trigger.DIE, rest, line, doms)
            return [ab]
        if kw in DEPENDENT_KEYWORDS:
            inner = parse_line(rest, card)
            dep = kw if kw != "level" else f"level:{m.group('val') or 1}"
            for ab in inner:
                ab.dependent_on = dep
                ab.text = line
            kwab = _keyword_ability(kw, int(m.group("val")) if m.group("val") else True)
            return [kwab] + inner
        if kw in ("action", "reaction"):
            inner = parse_line(rest, card)
            for ab in inner:
                ab.permissions.add(kw)
            return inner
        return [Ability(kind=AbilityKind.PASSIVE, text=line, manual=True,
                        instructions=[Instruction(action="raw", raw=line)])]

    # "[B]: [Action] > effect" (cost written before the permission): reorder and retry
    m = re.match(r"^(?P<cost>[^:\[]*(?:\[[^\]]+\][^:\[]*)*):\s*(?P<perm>\[(?:Action|Reaction)\])\s*>?\s*(?P<effect>.+)$", line, re.I)
    if m and not line.lower().startswith(("[action]", "[reaction]")):
        inner = parse_line(f"{m.group('perm')} {m.group('cost')}: {m.group('effect')}", card)
        for ab in inner:
            ab.text = line
        return inner
    # 4. activated ability "COST: effect"
    m = ACTIVATED_RX.match(line)
    if m and (COST_TOKEN.search(m.group("cost")) or re.match(r"^(kill (?:this|me)|recycle (?:this|me)|banish (?:this|me)|recycle \d+ from your trash|discard \d+|spend a buff)", m.group("cost"), re.I)):
        e, p, exh = parse_resource_cost(m.group("cost"), doms)
        other = [c.strip() for c in COST_TOKEN.sub("", m.group("cost")).split(",") if c.strip()]
        cost = AbilityCost(exhaust_self=exh, energy=e, power=p, other=other)
        effect = m.group("effect")
        restriction = None
        rm = re.search(r"\.?\s*(?:Use|Play) this (?:ability )?only (.+)$", effect, re.I)
        if rm:
            restriction, effect = rm.group(1), effect[:rm.start()]
        ins = parse_effect(effect, doms)
        ab = Ability(kind=AbilityKind.ACTIVATED, text=line, cost=cost, instructions=ins)
        ab.manual = any(i.action == "raw" for i in ins) or not ins or any(
            not re.match(r"^(kill|recycle|banish) (this|me)$", o, re.I) for o in other)
        if restriction:
            ab.trigger_condition = restriction
            if not re.match(r"^(while|if) i'?m at a battlefield$", restriction, re.I):
                ab.manual = True
        perm = (m.group("perm") or "").lower()
        if "reaction" in perm:
            ab.permissions.add("reaction")
        if "action" in perm:
            ab.permissions.add("action")
        return [ab]

    # 5. triggered
    if TRIGGER_START.match(line):
        once = False
        if line.lower().startswith("once each turn, "):
            once, line2 = True, line[len("once each turn, "):]
        else:
            line2 = line
        abs_ = parse_triggered(line2, doms)
        for ab in abs_:
            ab.once_per_turn = once
            ab.text = line
        return abs_

    # 6. play restrictions
    if PLAY_RESTRICTION.match(line):
        return [Ability(kind=AbilityKind.PLAY_RESTRICTION, text=line, manual=True,
                        instructions=[Instruction(action="raw", raw=line)])]

    # 7. a few passive shapes we model
    cm = re.match(r"^((?:while|if) [^,]+?),\s*(.+)$", line, re.I)
    if cm and not TRIGGER_START.match(line):
        inner = parse_line(cm.group(2), card)
        if len(inner) == 1 and inner[0].kind == AbilityKind.PASSIVE and inner[0].instructions \
                and inner[0].instructions[0].action in ("static_might", "static_keyword"):
            ab = inner[0]
            ab.text = line
            ab.instructions[0].condition = cm.group(1)
            ab.manual = not _supported_static_condition(cm.group(1))
            return [ab]
    if ENTER_READY.match(line):
        return [Ability(kind=AbilityKind.PASSIVE, text=line,
                        instructions=[Instruction(action="enter_ready", raw=line)])]
    if re.match(r"^(?:i|this) enters? exhausted$", line, re.I):
        return [Ability(kind=AbilityKind.PASSIVE, text=line,
                        instructions=[Instruction(action="enter_exhausted", raw=line)])]
    if re.match(r"^i (?:don't|do not|can't|cannot) deal combat damage$", line, re.I):
        return [Ability(kind=AbilityKind.PASSIVE, text=line,
                        instructions=[Instruction(action="static_flag", value={"who": "i", "flag": "no_combat_damage"}, raw=line)])]
    if re.match(r"^i must be assigned combat damage last$", line, re.I):
        return [Ability(kind=AbilityKind.PASSIVE, text=line,
                        instructions=[Instruction(action="static_keyword", raw=line,
                                                  value={"who": "i", "keyword": "backline", "value": True})])]
    if re.match(r"^i must be assigned combat damage first$", line, re.I):
        return [Ability(kind=AbilityKind.PASSIVE, text=line,
                        instructions=[Instruction(action="static_keyword", raw=line,
                                                  value={"who": "i", "keyword": "tank", "value": True})])]
    m = PASSIVE_MIGHT.match(line)
    if m:
        who = m.group("who").lower() + (m.group("loc") or "")
        amt = int(m.group("amt")) * (1 if m.group("sign") == "+" else -1)
        ins = Instruction(action="static_might", amount=amt, raw=line,
                          value={"who": who}, condition=m.group("cond"))
        ab = Ability(kind=AbilityKind.PASSIVE, text=line, instructions=[ins])
        ab.manual = not _supported_static_condition(m.group("cond"))
        return [ab]
    m = PASSIVE_KEYWORD.match(line)
    if m and m.group("kw").lower() in SIMPLE_KEYWORDS:
        ins = Instruction(action="static_keyword", raw=line,
                          value={"who": m.group("who").lower(), "keyword": m.group("kw").lower(),
                                 "value": int(m.group("kwval")) if m.group("kwval") else True},
                          condition=m.group("cond"))
        ab = Ability(kind=AbilityKind.PASSIVE, text=line, instructions=[ins])
        ab.manual = not _supported_static_condition(m.group("cond"))
        return [ab]
    m = re.match(r"^i cost \[(\d+)\] less\b(.*)$", line, re.I)
    if m:
        ab = Ability(kind=AbilityKind.PASSIVE, text=line,
                     instructions=[Instruction(action="cost_less", amount=int(m.group(1)), raw=line,
                                               condition=m.group(2).strip(" ,.") or None)])
        ab.manual = bool(m.group(2).strip(" ,."))
        return [ab]

    # 8. plain imperative text (spell bodies): "Deal 4 to a unit at a battlefield. Draw 1."
    ins = parse_effect(line, doms)
    if ins and any(i.action != "raw" for i in ins):
        ab = Ability(kind=AbilityKind.EFFECT, text=line, instructions=ins)
        ab.manual = any(i.action == "raw" for i in ins)
        return [ab]

    # 9. give up: manual passive
    return [Ability(kind=AbilityKind.PASSIVE, text=line, manual=True,
                    instructions=[Instruction(action="raw", raw=line)])]


SUPPORTED_STATIC_CONDITIONS = [
    re.compile(r"^while i'?m at a battlefield$", re.I),
    re.compile(r"^while i'?m (?:attacking|defending)$", re.I),
    re.compile(r"^while i'?m (?:attacking or defending )?alone$", re.I),
    re.compile(r"^while i'?m in combat$", re.I),
    re.compile(r"^while i'?m mighty$", re.I),
    re.compile(r"^while you have (\d+) or more cards in (?:your )?hand$", re.I),
    re.compile(r"^while i'?m (?:exhausted|ready|buffed)$", re.I),
]


def _supported_static_condition(cond: Optional[str]) -> bool:
    if not cond:
        return True
    cond = cond.strip().rstrip(".")
    return any(rx.match(cond) for rx in SUPPORTED_STATIC_CONDITIONS)
