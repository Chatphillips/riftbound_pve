"""Voice commands: turn a spoken sentence into a game action.

The browser only does speech-to-text. Everything that needs to know the rules
or the board happens here, in Python:

    "play stalwart poro to the peak"      -> main_action play, location=bf…
    "move poro and shaman to monastery"   -> main_action move
    "cast charm on jinx"                  -> play Charm, then answer the
                                             target prompt with Jinx
    "the enemy jinx"                      -> answer a choose prompt
    "deal two to poro" / "kill jinx"      -> manual board correction
    "end turn", "pass", "yes", "keep"     -> prompt answers

``interpret()`` returns a :class:`Plan`.  A plan is either applied right away
by the web layer, or sent back to the browser for confirmation (``confirm``)
or disambiguation (``choices``).  ``followups`` are leftover phrases ("…on
jinx") that answer the prompt that the first action opens.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from rapidfuzz import fuzz

from ..engine.game import Game
from ..engine.objects import BASE, GameObject, Prompt
from .recognizer import Recognizer

# ----------------------------------------------------------------------------- normalising speech
_NUM_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
}
_ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "fourth": 3, "4th": 3,
             "fifth": 4, "5th": 4, "last": -1, "left": 0, "middle": 1, "right": 2, "center": 1, "centre": 1}
_FILLER = {"please", "um", "uh", "okay", "ok", "hey", "riftbound", "computer", "now", "then", "just", "go ahead and"}
_DOMAINS = {
    "fury": "fury", "red": "fury", "calm": "calm", "green": "calm", "mind": "mind", "blue": "mind",
    "body": "body", "orange": "body", "chaos": "chaos", "purple": "chaos", "order": "order", "yellow": "order",
}
_YES = {"yes", "yeah", "yep", "yup", "sure", "ok", "okay", "do it", "pay", "pay it", "confirm", "correct",
        "right", "affirmative", "accept", "go", "yes please", "use it", "accelerate", "yes accelerate"}
_NO = {"no", "nope", "nah", "negative", "don't", "do not", "skip", "decline", "no thanks", "pass", "none",
       "nothing", "no accelerate", "without accelerate", "not now", "cancel"}
_PASS = {"pass", "no", "nothing", "no reaction", "no response", "skip", "hold", "let it resolve", "resolve",
         "ok", "okay", "fine", "continue", "nope", "no thanks", "i pass", "pass priority", "no action"}
_DONE = {"done", "continue", "next", "finished", "resolved", "ok", "okay", "applied", "go on", "i'm done", "im done"}
_ENEMY_WORDS = r"(?:the )?(?:enemy|their|ai|ai's|opponent|opponent's|opposing|computer|computers|computer's|its)"
_MINE_WORDS = r"(?:my|mine|our|own|friendly)"
# "I draw 2" / "the AI draws 2": who a zone action is about
_ME_WORDS = {"i", "we", "me", "mine", "my", "myself"}
_THEM_WORDS = {"ai", "the ai", "computer", "the computer", "opponent", "the opponent", "they", "them", "it",
               "enemy", "the enemy", "my opponent", "the other player", "the bot"}
_WHO = r"i|we|me|the ai|ai|the computer|computer|the opponent|my opponent|opponent|they|the enemy|enemy|it|the bot"
_NOBODY = {"nobody", "no one", "noone", "no-one", "neither", "neutral", "uncontrolled", "nobody's", "no one's"}
# Keyword glossary (CR 8xx) – the ones a voice correction can grant for a turn
_KEYWORDS = ["accelerate", "action", "assault", "deathknell", "deflect", "ganking", "hidden", "legion", "reaction",
             "shield", "tank", "temporary", "vision", "quick-draw", "quick draw", "ambush", "backline", "hunt",
             "deploy", "disarm", "show off", "empower", "flow"]
_KW_RX = "|".join(sorted((re.escape(k) for k in _KEYWORDS), key=len, reverse=True))
_HAND_RX = r"(?:(?:my|their|its|the|his|her|your|own) )?hand"


def normalise(text: str) -> str:
    """Lower-case, strip punctuation, number words -> digits, drop filler."""
    t = (text or "").lower().strip()
    t = t.replace("’", "'").replace("`", "'")
    t = re.sub(r"[^a-z0-9' \-]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    words = []
    for w in t.split(" "):
        if w in _NUM_WORDS:
            w = str(_NUM_WORDS[w])
        words.append(w)
    t = " ".join(words)
    for f in sorted(_FILLER, key=len, reverse=True):
        t = re.sub(rf"(^| ){re.escape(f)}( |$)", " ", t)
    t = re.sub(r"\b(a|an) (card|point|rune|token|unit|damage)\b", r"1 \2", t)
    t = re.sub(r"\bplus (\d)", r"+\1", t)
    t = re.sub(r"\bminus (\d)", r"-\1", t)
    return re.sub(r"\s+", " ", t).strip()


def _strip_articles(s: str) -> str:
    return re.sub(r"^(the|a|an|that|this|those|these) ", "", s.strip()).strip()


# ----------------------------------------------------------------------------- result
@dataclass
class Plan:
    kind: str                       # "answer" | "manual" | "ui" | "none"
    say: str                        # spoken / shown back to the player
    answer: Any = None              # payload for Game.answer (kind == "answer")
    manual: Optional[dict] = None   # payload for Game.apply_manual (kind == "manual")
    ui: Optional[dict] = None       # {"show": card_id} etc. (kind == "ui")
    confirm: bool = False           # ask before doing it (end turn, kill, …)
    choices: list[dict] = field(default_factory=list)   # ambiguous: [{label, plan}]
    followups: list[str] = field(default_factory=list)  # phrases answering the next prompt(s)
    then: list = field(default_factory=list)            # whole commands to run afterwards ("play sword" -> equip it)
    prompt_id: Optional[int] = None  # the prompt this answer is for
    heard: str = ""

    @property
    def ok(self) -> bool:
        return self.kind != "none"

    def view(self) -> dict:
        return {
            "kind": self.kind, "say": self.say, "answer": self.answer, "manual": self.manual, "ui": self.ui,
            "confirm": self.confirm, "followups": self.followups, "then": self.then, "prompt_id": self.prompt_id,
            "heard": self.heard, "choices": [{"label": c["label"], "plan": c["plan"].view()} for c in self.choices],
        }

    @staticmethod
    def from_view(d: dict) -> "Plan":
        return Plan(kind=d.get("kind", "none"), say=d.get("say", ""), answer=d.get("answer"),
                    manual=d.get("manual"), ui=d.get("ui"), confirm=bool(d.get("confirm")),
                    followups=list(d.get("followups") or []), then=list(d.get("then") or []),
                    prompt_id=d.get("prompt_id"), heard=d.get("heard", ""))


def _no(say: str, heard: str = "") -> Plan:
    return Plan("none", say, heard=heard)


# ----------------------------------------------------------------------------- the interpreter
class VoiceInterpreter:
    def __init__(self, game: Game, human: int, recognizer: Recognizer):
        self.g = game
        self.h = human
        self.ai = 1 - human
        self.rec = recognizer
        self.me = game.players[human]

    # ------------------------------------------------------------------ entry point
    def interpret(self, text: str) -> Plan:
        raw = text
        t = normalise(text)
        if not t:
            return _no("I didn't catch that.", raw)
        p = self.g.pending
        mine = p is not None and p.player == self.h and self.g.winner is None

        plan = self._ui_command(t)
        if plan:
            plan.heard = raw
            return plan

        if mine:
            handler = getattr(self, f"_prompt_{p.kind}", None)
            if handler:
                plan = handler(p, t)
                if plan is not None:
                    plan.heard = raw
                    plan.prompt_id = p.id
                    return plan

        plan = self._manual_command(t)
        if plan:
            plan.heard = raw
            return plan

        if not mine:
            return _no("It's not your decision right now; wait for the AI." if self.g.winner is None
                       else "The game is over.", raw)
        return _no(f"I didn't understand \"{raw}\". {self._help_text(p)}", raw)

    # ------------------------------------------------------------------ UI / info commands
    def _describe(self, card) -> str:
        bits = [card.name]
        if card.type.value in ("unit", "spell", "gear"):
            pw = [("any of its domains" if d in ("own", "any") else str(d)) for d in card.cost.power]
            cost = f"{card.cost.energy} energy" + (f" plus {' and '.join(pw)} power" if pw else "")
            bits.append(f"{card.type.value}, cost {cost}")
        else:
            bits.append(card.type.value)
        if card.might is not None:
            bits.append(f"{card.might} might")
        head = ", ".join(bits)
        text = (card.text or "").replace("\n", " ").strip()
        return f"{head}. {text}" if text else f"{head}. No rules text."

    def _ui_command(self, t: str) -> Optional[Plan]:
        m = re.match(r"^(?:show|show me|what does|what is|what's|whats|look at|read|explain|describe|inspect|tell me about) (.+?)(?: do| say| card)?$", t)
        if m:
            phrase = _strip_articles(m.group(1))
            objs = self._board_objects(phrase)
            if len(objs) >= 1:
                o = objs[0]
                return Plan("ui", self._describe(o.card), ui={"show": o.card.id, "object": o.id})
            bf = self._bf(phrase)
            if bf:
                return Plan("ui", self._describe(bf.obj.card), ui={"show": bf.obj.card.id})
            cards = self.rec.recognize(phrase, limit=1)
            if cards:
                return Plan("ui", self._describe(cards[0].card), ui={"show": cards[0].card.id})
            return _no(f"I don't know a card called {phrase}.")
        if re.fullmatch(r"(help|what can i do|what are my options|options|commands|what can i say)", t):
            return Plan("ui", self._help_text(self.g.pending), ui={"help": True})
        if re.fullmatch(r"(repeat|say again|say that again|what was that|what|again|pardon)", t):
            p = self.g.pending
            return Plan("ui", p.text if p else "Nothing is pending.", ui={"repeat": True})
        if re.fullmatch(r"(score|status|what's the score|whats the score|how many points|points|state)", t):
            return Plan("ui", self._status_text(), ui={"status": True})
        if re.fullmatch(r"(what did (the )?(ai|computer|opponent|they) do|what happened|recap|last turn)", t):
            ev = [e["text"] for e in self.g.events[-12:] if e.get("player") == self.ai or e.get("kind") in
                  ("combat_result", "control", "showdown", "points", "kill")]
            return Plan("ui", " ".join(ev[-6:]) or "Nothing yet.", ui={"recap": True})
        return None

    def _help_text(self, p: Optional[Prompt]) -> str:
        if p is None:
            return "Waiting."
        k = p.kind
        if k == "main_action":
            return ("You can say: play <card> [to <battlefield>] [on <target>], move <units> to <battlefield or base>, "
                    "equip <gear> to <unit>, activate <unit>, hide <card> at <battlefield>, play my champion, or end turn.")
        if k in ("reaction", "showdown"):
            return "Say pass, play <card> [on <target>], or activate <unit>."
        if k == "choose":
            names = ", ".join(self._opt_label(o) for o in p.options[:6])
            return f"Choose {p.min}-{p.max}: {names}." + (" Or say none." if p.min == 0 else "")
        if k == "yes_no":
            return "Say yes or no."
        if k == "mulligan":
            return "Say keep, or mulligan one or two."
        if k == "declare_runes":
            return "Say correct, or name the domains you channeled, like fury and calm."
        if k == "assign_damage":
            return "Say how to split it, like 2 to Poro and 1 to Shaman, or all to Poro."
        if k == "manual_effect":
            return "Resolve it with your cards, then say done."
        return p.text

    def _status_text(self) -> str:
        g = self.g
        me, ai = g.players[self.h], g.players[self.ai]
        bits = [f"Turn {g.turn_number}, {'your' if g.turn == self.h else ai.name + chr(39) + 's'} turn.",
                f"You {me.points}, {ai.name} {ai.points}, playing to {g.victory}.",
                f"You have {len(me.hand)} cards in hand and {sum(1 for r in me.runes if not r.exhausted)} ready runes."]
        for bf in g.battlefields:
            who = "nobody" if bf.controller is None else ("you" if bf.controller == self.h else ai.name)
            units = [o.name for o in g.units(location=bf.id)]
            bits.append(f"{bf.name}: held by {who}" + (f", units {', '.join(units)}" if units else "") + ".")
        return " ".join(bits)

    # ------------------------------------------------------------------ prompt handlers
    def _prompt_main_action(self, p: Prompt, t: str) -> Optional[Plan]:
        if re.fullmatch(r"(end|finish|pass|done|done with|i end|i'm done with|im done with)( my| the)? turn|end turn|end|"
                        r"pass turn|pass the turn|that's it|thats it|i'm done|im done|next turn|done", t):
            return Plan("answer", "Ending your turn.", answer={"type": "end_turn"}, confirm=True)

        if re.fullmatch(r"(play|cast|summon|drop|deploy|put down)( my| the)? champion( card)?(?: (?:to|at) (.+))?", t):
            if not self.me.champion_zone:
                return _no("Your champion isn't in the champion zone.")
            m = re.fullmatch(r".*?(?:to|at) (.+)", t)
            ans: dict = {"type": "play", "object": self.me.champion_zone.id,
                         "card_id": self.me.champion_zone.card.id, "from": "champion_zone"}
            say = f"Playing {self.me.champion_zone.name}"
            if m:
                bf = self._bf(m.group(1))
                if bf is None and not re.fullmatch(r"(the )?(base|home)", m.group(1)):
                    return _no(f"I don't know a battlefield called {m.group(1)}.")
                ans["location"] = bf.id if bf else BASE
                say += f" to {bf.name if bf else 'base'}"
            return Plan("answer", say + ".", answer=ans)

        m = re.fullmatch(r"(?:play|flip|reveal|turn over|turn up)(?: the| my)? (?:facedown|face down|hidden)(?: card)?(?: (?:at|on|in) (.+))?", t)
        if m:
            opts = [o for o in p.options if o["type"] == "play_facedown"]
            if not opts:
                return _no("You have no facedown card that can be played now.")
            if m.group(1):
                bf = self._bf(m.group(1))
                opts = [o for o in opts if bf and o["battlefield"] == bf.id] or opts
            o = opts[0]
            return Plan("answer", f"Playing your facedown card at {self._bf_name(o['battlefield'])}.",
                        answer={"type": "play_facedown", "battlefield": o["battlefield"]})

        m = re.fullmatch(r"hide (.+?)(?: (?:at|on|in|to) (.+))?", t)
        if m:
            if not any(o["type"] == "hide" for o in p.options):
                return _no("You can't hide a card right now: you need to hold a battlefield with no facedown card.")
            mine = [bf for bf in self.g.battlefields if bf.controller == self.h and bf.facedown is None]
            bf = self._bf(m.group(2)) if m.group(2) else (mine[0] if len(mine) == 1 else None)
            if bf is None:
                return _no("Which battlefield? Say hide <card> at <battlefield>.")
            card = self._card(_strip_articles(m.group(1)))
            if isinstance(card, Plan):
                return card
            return Plan("answer", f"Hiding {card.name} at {bf.name}.",
                        answer={"type": "hide", "battlefield": bf.id, "card_id": card.id})

        plan = self._equip_command(p, t)
        if plan:
            return plan
        plan = self._ability_command(p, t)
        if plan:
            return plan
        plan = self._move_command(t)
        if plan:
            return plan
        plan = self._play_command(t)
        if plan:
            return plan
        return None

    def _prompt_reaction(self, p: Prompt, t: str) -> Optional[Plan]:
        if t in _PASS or re.fullmatch(r"(no|pass|skip|nothing)( .*)?", t) and len(t.split()) <= 3:
            return Plan("answer", "Passing.", answer={"type": "pass"})
        plan = self._ability_command(p, t)
        if plan:
            return plan
        plan = self._play_command(t, reacting=True)
        if plan:
            return plan
        return None

    _prompt_showdown = _prompt_reaction

    def _prompt_yes_no(self, p: Prompt, t: str) -> Optional[Plan]:
        if t in _YES or re.match(r"^(yes|yeah|yep|sure|do it|pay)\b", t):
            return Plan("answer", "Yes.", answer=True)
        if t in _NO or re.match(r"^(no|nope|don't|dont|skip|decline)\b", t):
            return Plan("answer", "No.", answer=False)
        return None

    def _prompt_manual_effect(self, p: Prompt, t: str) -> Optional[Plan]:
        if t in _DONE or t in _PASS or t in _YES or \
                re.fullmatch(r"(done|continue|next|ok|okay|finished|resolved|pass|skip|yes|go on|move on|proceed)( .*)?", t):
            return Plan("answer", "Continuing.", answer=True)
        return None

    def _prompt_mulligan(self, p: Prompt, t: str) -> Optional[Plan]:
        if re.fullmatch(r"(keep|keep all|keep everything|keep them|keep my hand|no mulligan|stay|no|none|0|zero)", t):
            return Plan("answer", "Keeping your hand.", answer=0 if not p.options else [])
        m = re.fullmatch(r"(?:mulligan|set aside|swap|replace|change|redraw|put back|bottom)?\s*(\d)(?: cards?)?", t) or \
            re.fullmatch(r"(?:mulligan|set aside|swap|replace|change|redraw|put back) (\d)(?: cards?)?", t)
        if m:
            n = min(int(m.group(1)), p.max)
            if p.options:
                return _no("Say the names of the cards to set aside.")
            return Plan("answer", f"Setting aside {n}.", answer=n)
        if p.options:
            picked = self._pick_options(p, t)
            if picked is not None:
                return picked
        return None

    def _prompt_declare_runes(self, p: Prompt, t: str) -> Optional[Plan]:
        if t in _YES or t in {"fine", "as shown", "that's right", "thats right", "correct as shown"}:
            return Plan("answer", "Runes confirmed.", answer=None)
        doms = [_DOMAINS[w] for w in t.split() if w in _DOMAINS]
        if doms:
            n = len(p.options)
            if len(doms) == 1 and n > 1:
                doms = doms * n
            if len(doms) != n:
                return _no(f"You channeled {n} runes; name {n} domains.")
            return Plan("answer", f"Runes: {', '.join(doms)}.", answer=doms)
        return None

    def _prompt_choose(self, p: Prompt, t: str) -> Optional[Plan]:
        return self._pick_options(p, t)

    _prompt_choose_battlefield = _prompt_choose

    def _prompt_assign_damage(self, p: Prompt, t: str) -> Optional[Plan]:
        opts = p.options
        total = p.amount

        def default() -> dict:
            left, out = total, {}
            for o in opts:
                give = min(left, o["needed"])
                out[o["id"]] = give
                left -= give
            if left and opts:
                out[opts[-1]["id"]] += left
            return out

        if re.fullmatch(r"(default|auto|automatic|standard|normal|in order|as shown|ok|okay|yes|fine|go)", t):
            return Plan("answer", "Assigning damage in order.", answer=default())
        m = re.fullmatch(r"(?:all|everything|all of it)(?: (?:to|on|at|into)) (.+)", t)
        if m:
            o = self._match_option(opts, m.group(1))
            if isinstance(o, Plan):
                return o
            if o is None:
                return None
            return Plan("answer", f"All {total} to {o['name']}.", answer={o["id"]: total})
        parts = re.split(r" and |, ", t)
        out: dict[int, int] = {}
        for part in parts:
            part = part.strip()
            mm = re.fullmatch(r"(\d+)(?: damage)?(?: (?:to|on|at|into))? (.+)", part)
            if mm:
                n, name = mm.group(1), mm.group(2)
            else:
                mm = re.fullmatch(r"(.+?) (?:takes|gets) (\d+)", part)
                if not mm:
                    return None
                name, n = mm.group(1), mm.group(2)
            o = self._match_option(opts, _strip_articles(name))
            if isinstance(o, Plan):
                return o
            if o is None:
                return _no(f"I don't see a unit called {name} among the targets.")
            out[o["id"]] = out.get(o["id"], 0) + int(n)
        if sum(out.values()) != total:
            return _no(f"That adds up to {sum(out.values())}; you must assign exactly {total}.")
        return Plan("answer", "Damage assigned.", answer=out)

    # ------------------------------------------------------------------ choose helpers
    def _opt_label(self, o: dict) -> str:
        name = o.get("name") or str(o.get("id"))
        if o.get("controller") is not None:
            name += " (yours)" if o["controller"] == self.h else " (enemy)"
        return name

    def _pick_options(self, p: Prompt, t: str) -> Optional[Plan]:
        opts = p.options
        if p.min == 0 and (t in _NO or t in {"none", "nothing", "no one", "nobody", "skip", "neither", "no target"}):
            return Plan("answer", "Choosing nothing.", answer=[])
        if re.fullmatch(r"(all|all of them|everything|everyone|everybody|both|each)", t) and p.max > 1:
            ids = [o["id"] for o in opts][: p.max]
            return Plan("answer", f"Choosing all {len(ids)}.", answer=ids)
        if len(opts) == 1 and (t in _YES or t in {"it", "that one", "the only one"}):
            return Plan("answer", f"Choosing {self._opt_label(opts[0])}.", answer=[opts[0]["id"]])
        phrases = [s for s in re.split(r" and |, | then ", t) if s.strip()]
        if p.max == 1:
            phrases = [t]
        ids: list[Any] = []
        names = []
        for ph in phrases:
            ph = _strip_articles(re.sub(r"^(choose|pick|select|target|take|i choose|i pick|i'll take|the)\s+", "", ph.strip()))
            o = self._match_option(opts, ph)
            if isinstance(o, Plan):
                return o
            if o is None:
                return None
            if o["id"] not in ids:
                ids.append(o["id"])
                names.append(self._opt_label(o))
        if not ids:
            return None
        if len(ids) < p.min:
            return _no(f"Choose at least {p.min}.")
        return Plan("answer", f"Choosing {', '.join(names)}.", answer=ids[: p.max])

    def _match_option(self, opts: list[dict], phrase: str) -> Any:
        """Best option for a spoken phrase; Plan with choices when ambiguous; None when nothing fits."""
        if not opts:
            return None
        phrase = phrase.strip()
        m = re.fullmatch(r"(?:number |option |choice )?(\d+)", phrase)
        if m and 1 <= int(m.group(1)) <= len(opts):
            return opts[int(m.group(1)) - 1]
        m = re.fullmatch(r"(?:the )?(first|second|third|fourth|fifth|last|left|middle|right|center|centre)(?: one| option| choice| unit| card| battlefield)?", phrase)
        if m:
            i = _ORDINALS[m.group(1)]
            if -len(opts) <= i < len(opts):
                return opts[i]
        owner = None
        if re.match(rf"^{_ENEMY_WORDS} ", phrase + " "):
            owner, phrase = self.ai, re.sub(rf"^{_ENEMY_WORDS} ?", "", phrase).strip()
        elif re.match(rf"^{_MINE_WORDS} ", phrase + " "):
            owner, phrase = self.h, re.sub(rf"^{_MINE_WORDS} ?", "", phrase).strip()
        pool = [o for o in opts if owner is None or o.get("controller") == owner] or opts
        if not phrase:
            if len(pool) == 1:
                return pool[0]
            return self._ambiguous(pool, "Which one?")
        # battlefield qualifier: "poro at the peak"
        loc = None
        mm = re.fullmatch(r"(.+?) (?:at|on|in) (.+)", phrase)
        if mm:
            bf = self._bf(mm.group(2))
            if bf or re.fullmatch(r"(the )?(base|home)", mm.group(2)):
                loc = bf.id if bf else BASE
                phrase = mm.group(1)
                pool = [o for o in pool if o.get("location") == loc] or pool
        scored = []
        for o in pool:
            name = (o.get("name") or o.get("label") or str(o.get("id"))).lower()
            s = max(fuzz.WRatio(phrase, name), fuzz.partial_ratio(phrase, name) if len(phrase) >= 4 else 0)
            scored.append((s, o))
        scored.sort(key=lambda x: -x[0])
        if not scored or scored[0][0] < 60:
            return None
        best = scored[0][0]
        top = [o for s, o in scored if s >= best - 5]
        if len(top) > 1 and len({o.get("name") for o in top}) == 1 and owner is None and loc is None and \
                len({o.get("controller") for o in top}) > 1:
            return self._ambiguous(top, f"Which {top[0].get('name')}?")
        return top[0]

    def _ambiguous(self, opts: list[dict], question: str) -> Plan:
        choices = []
        for o in opts:
            label = self._opt_label(o)
            if o.get("location"):
                label += f" at {self._bf_name(o['location'])}"
            choices.append({"label": label, "plan": Plan("answer", f"Choosing {label}.", answer=[o["id"]])})
        return Plan("none", question, choices=choices)

    # ------------------------------------------------------------------ actions
    def _ability_command(self, p: Prompt, t: str) -> Optional[Plan]:
        m = re.fullmatch(r"(?:activate|use|trigger|fire|tap)(?: the| my)? (.+?)(?:'s)?(?: (first|second|third|1st|2nd|3rd))?"
                         r"(?: ability| power| effect| skill)?", t) or \
            re.fullmatch(r"(.+?)(?:'s)? (first |second |third )?ability", t)
        if not m:
            return None
        name = _strip_articles(m.group(1))
        which = m.group(2).strip() if m.lastindex and m.lastindex >= 2 and m.group(2) else None
        abil = [o for o in p.options if o["type"] == "ability"]
        if not abil:
            return _no("Nothing of yours has an ability that can be activated right now.")
        cand = [o for o in abil if fuzz.WRatio(name, o["name"].lower()) >= 60 or fuzz.partial_ratio(name, o["name"].lower()) >= 80]
        if not cand:
            return _no(f"I don't see an ability on {name}. Available: " + "; ".join(f"{o['name']}: {o['text']}" for o in abil[:4]))
        if which:
            idx = _ORDINALS.get(which, 0)
            cand = [cand[idx]] if idx < len(cand) else cand[:1]
        if len(cand) > 1:
            return Plan("none", f"{cand[0]['name']} has several abilities. Which one?", choices=[
                {"label": f"{o['name']}: {o['text']}",
                 "plan": Plan("answer", f"Activating {o['name']}: {o['text']}", answer={"type": "ability", "object": o["object"], "index": o["index"]})}
                for o in cand])
        o = cand[0]
        return Plan("answer", f"Activating {o['name']}: {o['text']}",
                    answer={"type": "ability", "object": o["object"], "index": o["index"]})

    def _equip_command(self, p: Prompt, t: str) -> Optional[Plan]:
        """'equip sword to lee sin', 'attach mask to poro', 'arm poro with sword',
        'play sword on lee sin'. Equipment on the board -> the Equip action (pays the
        Equip cost). Gear still in hand -> play it, then equip it. Plain gear
        without Equip -> a manual attach, with a note."""
        m = re.fullmatch(r"(?:attach|equip|put|strap|arm|give|play|cast|drop) (.+?) (?:to|on|onto) (.+)", t)
        if m:
            gear_s, unit_s = m.group(1), m.group(2)
        else:
            m = re.fullmatch(r"(?:equip|arm) (.+?) with (.+)", t)
            if not m:
                return None
            unit_s, gear_s = m.group(1), m.group(2)
        gear_s, unit_s = _strip_articles(gear_s), _strip_articles(unit_s)
        if re.fullmatch(r"(base|home|my base)", unit_s) or self._bf(unit_s) is not None:
            return None     # "put poro on the peak": a play or a move, not an attach
        if re.search(r"\b(damage|might|buff|point|points|xp|counter|counters|stun)\b|^[+-]?\d+$", gear_s):
            return None     # "put 2 damage on poro" belongs to the manual corrections

        def my_unit(phrase: str):
            units = self._board_objects(phrase, owner=self.h, only_units=True)
            if units:
                return units[0]
            others = self._board_objects(phrase, only_units=True)
            if others:
                return _no(f"{others[0].name} isn't your unit; you can only equip your own units.")
            return _no(f"I don't see a unit called {phrase} on your side. Your units: "
                       + (", ".join(u.name for u in self.g.units(self.h)) or "none") + ".")

        on_board = [o for o in self._board_objects(gear_s, owner=self.h) if o.is_gear]
        if on_board:
            eq = on_board[0]
            u = my_unit(unit_s)
            if isinstance(u, Plan):
                return u
            if eq.attached_to == u.id:
                return _no(f"{eq.name} is already attached to {u.name}.")
            if eq.card.is_equipment:
                return Plan("answer", f"Equipping {eq.name} to {u.name} ({self.g.equip_text(eq)}).",
                            answer={"type": "equip", "object": eq.id, "unit": u.id})
            return Plan("manual", f"Attaching {eq.name} to {u.name}. {eq.name} has no Equip keyword, so this is a manual attach.",
                        manual={"action": "attach", "object": eq.id, "to_object": u.id})
        if not t.startswith(("attach", "equip", "strap", "arm", "give")):
            # "play X on Y": only ours to handle when X is gear in the deck
            matches = self.rec.recognize(gear_s, limit=1)
            if not matches or not matches[0].card.is_gear or matches[0].score < 75:
                return None
        card = self._card(gear_s)
        if isinstance(card, Plan):
            if t.startswith(("attach", "equip", "strap", "arm")) and not card.choices:
                return _no(f"I don't see {gear_s} on the board or in your deck.")
            for c in card.choices:
                c["plan"].then = [{"action": "equip", "card_id": c["plan"].answer["card_id"], "unit": unit_s}]
            return card
        if not card.is_gear:
            if t.startswith(("attach", "equip", "strap", "arm")):
                return _no(f"{card.name} isn't gear.")
            return None
        u = my_unit(unit_s)
        if isinstance(u, Plan):
            return u
        plan = Plan("answer", f"Playing {card.name}, then putting it on {u.name}.", answer={"type": "play", "card_id": card.id})
        if card.has_keyword("quick-draw"):
            plan.followups = [u.name]             # Quick-Draw attaches as it is played
        else:
            plan.then = [{"action": "equip" if card.is_equipment else "attach", "card_id": card.id, "unit": u.id}]
        return plan

    def _move_command(self, t: str) -> Optional[Plan]:
        m = re.fullmatch(r"(?:move|send|march|walk|run|bring|advance|push|go with|attack with|rush) (.+?) (?:to|into|at|toward|towards|onto|on) (.+)", t)
        if m:
            units_s, dest_s = m.group(1), m.group(2)
        else:
            m = re.fullmatch(r"attack (.+?) with (.+)", t)
            if m:
                dest_s, units_s = m.group(1), m.group(2)
            else:
                m = re.fullmatch(r"(?:recall|retreat|bring back|return|pull back) (.+)", t)
                if not m:
                    return None
                dest_s, units_s = "base", m.group(1)
        dest_s = _strip_articles(dest_s)
        if re.fullmatch(_HAND_RX, dest_s) or re.search(rf" (?:back )?to {_HAND_RX}$", units_s):
            return None     # "return poro to hand" is a correction, handled below
        if re.fullmatch(r"(base|home|my base|back|back home|back to base)", dest_s):
            dest = BASE
            dest_name = "base"
        else:
            bf = self._bf(dest_s)
            if bf is None:
                return _no(f"I don't know a battlefield called {dest_s}. Battlefields: "
                           + ", ".join(b.name for b in self.g.battlefields) + ", or base.")
            dest, dest_name = bf.id, bf.name
        ready = [o for o in self.g.units(self.h) if not o.exhausted and o.location != dest]
        units_s = _strip_articles(units_s)
        if re.fullmatch(r"(everyone|everybody|everything|all|all units|all my units|my units|my army|army|team|the team|all of them)(?: (?:at|from|in) (.+))?", units_s):
            mm = re.fullmatch(r".*?(?: (?:at|from|in) (.+))", units_s)
            pool = ready
            if mm and mm.group(1):
                frm = self._bf(mm.group(1))
                loc = frm.id if frm else BASE
                pool = [u for u in pool if u.location == loc]
            if not pool:
                return _no("None of your ready units can move there.")
            return Plan("answer", f"Moving {', '.join(u.name for u in pool)} to {dest_name}.",
                        answer={"type": "move", "units": [u.id for u in pool], "to": dest})
        picked: list[GameObject] = []
        for ph in re.split(r" and |, |\+", units_s):
            ph = _strip_articles(ph)
            if not ph:
                continue
            objs = self._board_objects(ph, owner=self.h, only_units=True)
            if not objs:
                any_objs = self._board_objects(ph, only_units=True)
                if any_objs:
                    return _no(f"{any_objs[0].name} isn't your unit.")
                return _no(f"I don't see a unit called {ph} on your side. Your units: "
                           + (", ".join(u.name for u in self.g.units(self.h)) or "none") + ".")
            movable = [o for o in objs if not o.exhausted and o.location != dest]
            if not movable:
                why = "already there" if all(o.location == dest for o in objs) else "exhausted"
                return _no(f"{objs[0].name} is {why}.")
            if len(movable) > 1 and len({o.location for o in movable}) > 1:
                return Plan("none", f"Which {movable[0].name}?", choices=[
                    {"label": f"{o.name} at {self._bf_name(o.location)}",
                     "plan": Plan("answer", f"Moving {o.name} to {dest_name}.", answer={"type": "move", "units": [o.id], "to": dest})}
                    for o in movable])
            # several same-named units in one place: "move poro" means one of them
            picked.append(movable[0])
        if not picked:
            return None
        return Plan("answer", f"Moving {', '.join(u.name for u in picked)} to {dest_name}.",
                    answer={"type": "move", "units": [u.id for u in picked], "to": dest})

    def _play_command(self, t: str, reacting: bool = False) -> Optional[Plan]:
        m = re.fullmatch(r"(?:play|cast|summon|drop|deploy|put down|put|i play|i cast|i'm playing|im playing|playing|casting|use spell|equip) (.+)", t)
        if not m:
            return None
        rest = m.group(1)
        if re.match(r"^[+-]?\d+\b", rest) or re.search(r"\b(damage|might|buff|counters?|stun)\b", rest):
            return None     # "put 2 damage on poro" is a correction, not a card
        opts: dict[str, Any] = {}
        if re.search(r"\b(with accelerate|accelerated|accelerate it|and accelerate|ready)$", rest):
            opts["accelerate"] = True
            rest = re.sub(r"\b(with accelerate|accelerated|accelerate it|and accelerate|ready)$", "", rest).strip()
        elif re.search(r"\b(without accelerate|no accelerate|don't accelerate|dont accelerate|exhausted)$", rest):
            opts["accelerate"] = False
            rest = re.sub(r"\b(without accelerate|no accelerate|don't accelerate|dont accelerate|exhausted)$", "", rest).strip()
        if re.search(r"\b(with repeat|repeated|twice|and repeat)$", rest):
            opts["repeat"] = True
            rest = re.sub(r"\b(with repeat|repeated|twice|and repeat)$", "", rest).strip()
        # "<card> on/targeting <target>" and "<card> to/at <battlefield>"
        targets: list[str] = []
        location: Optional[str] = None
        tail = ""
        mm = re.fullmatch(r"(.+?) (?:targeting|target|on|onto|against|at|to|into|towards|toward) (.+)", rest)
        card_phrase = rest
        if mm:
            card_phrase, tail = mm.group(1), mm.group(2)
            # First try the tail as a battlefield / base; if not, it's a target.
            bf = self._bf(tail)
            if re.fullmatch(r"(the )?(base|home|my base)", tail):
                location = BASE
            elif bf is not None and not self._board_objects(tail, only_units=False):
                location = bf.id
            else:
                targets = [_strip_articles(x) for x in re.split(r" and |, ", tail) if x.strip()]
        card_phrase = _strip_articles(card_phrase)
        card = self._card(card_phrase)
        if isinstance(card, Plan):
            # ambiguous card: keep the rest of the sentence in the alternatives
            for c in card.choices:
                c["plan"].followups = targets
                if location:
                    c["plan"].answer["location"] = location
                c["plan"].answer.update(opts)
            return card
        if location and not card.is_unit and not card.is_gear:
            # "cast X at the peak" for a spell means the target is there; treat as a target phrase
            targets = [_strip_articles(tail)]
            location = None
        if targets and (card.is_unit or card.is_gear) and not any(self._board_objects(x) for x in targets):
            return _no(f"I don't know a battlefield called {' and '.join(targets)}. Battlefields: "
                       + ", ".join(b.name for b in self.g.battlefields) + ", or base.")
        ans: dict[str, Any] = {"type": "play", "card_id": card.id}
        ans.update(opts)
        say = f"Playing {card.name}"
        if location:
            ans["location"] = location
            say += f" to {self._bf_name(location)}"
        if targets:
            say += " on " + " and ".join(targets)
        return Plan("answer", say + ".", answer=ans, followups=targets)

    # ------------------------------------------------------------------ manual corrections
    def _manual_command(self, t: str) -> Optional[Plan]:
        g = self.g

        def obj_or_plan(phrase: str, owner: Optional[int] = None) -> Any:
            objs = self._board_objects(_strip_articles(phrase), owner=owner)
            if not objs:
                return _no(f"I don't see {phrase} on the board.")
            if len(objs) > 1 and len({o.location for o in objs}) > 1:
                return Plan("none", f"Which {objs[0].name}?", choices=[
                    {"label": f"{o.name} at {self._bf_name(o.location)}", "plan": Plan("ui", "", ui={"select": o.id})}
                    for o in objs])
            return objs[0]

        def manual(action: str, say: str, obj: Optional[GameObject] = None, confirm: bool = False, **extra: Any) -> Plan:
            body = {"action": action, **extra}
            if obj is not None:
                body["object"] = obj.id
            return Plan("manual", say, manual=body, confirm=confirm)

        def who_of(word: Optional[str]) -> int:
            w = (word or "i").strip()
            return self.ai if w in _THEM_WORDS else self.h

        def who_name(idx: int) -> str:
            return "You" if idx == self.h else g.players[idx].name

        m = re.fullmatch(r"(?:deal|hit|do|put|damage) (\d+)(?: damage)?(?: (?:to|on|at|into))? (.+)", t) or \
            re.fullmatch(r"(?:deal|hit|damage) (.+?) (?:for )?(\d+)(?: damage)?", t) or \
            re.fullmatch(r"(.+?) (?:takes|took|suffers) (\d+)(?: damage)?", t)
        if m:
            n, name = (m.group(1), m.group(2)) if m.group(1).isdigit() else (m.group(2), m.group(1))
            o = obj_or_plan(name)
            if isinstance(o, Plan):
                return o
            return manual("deal", f"Dealing {n} damage to {o.name}.", o, amount=int(n))
        m = re.fullmatch(r"(?:set )?(.+?)(?:'s)? (?:has|is at|is on|now has|damage is|damage to) (\d+) damage(?: on it| marked)?", t) or \
            re.fullmatch(r"set (.+?)(?:'s)? damage to (\d+)", t)
        if m:
            o = obj_or_plan(m.group(1))
            return o if isinstance(o, Plan) else manual("set_damage", f"{o.name} now has {m.group(2)} damage.", o, amount=int(m.group(2)))
        # --- gear coming off (CR 436 Detach)
        m = re.fullmatch(r"(?:detach|unequip|unattach|un-equip|take off) (.+?)(?: from (.+))?", t) or \
            re.fullmatch(r"take (.+?) off(?: of)? (.+)", t) or re.fullmatch(r"remove (.+?) from (.+)", t)
        if m:
            o = obj_or_plan(m.group(1))
            if isinstance(o, Plan):
                return o
            if not o.is_gear:
                return _no(f"{o.name} isn't gear; say kill {o.name} or return {o.name} to hand instead.")
            if not o.attached_to:
                return _no(f"{o.name} isn't attached to anything.")
            return manual("detach", f"Detaching {o.name} from {g.obj(o.attached_to).name}.", o)
        # --- leaving the board: kill, banish, bounce to hand, recycle to the bottom of the deck
        m = re.fullmatch(r"(?:kill|destroy|remove|dies|trash|slay|get rid of|sacrifice|sac) (.+)", t) or \
            re.fullmatch(r"(.+?) (?:dies|died|is killed|is destroyed|gets killed|gets destroyed|is sacrificed|is slain)", t)
        if m:
            o = obj_or_plan(m.group(1))
            if isinstance(o, Plan):
                return o
            return manual("kill", f"Killing {o.name}.", o, confirm=True)
        m = re.fullmatch(r"banish (.+)", t) or re.fullmatch(r"(.+?) (?:is|gets) banished", t)
        if m:
            o = obj_or_plan(m.group(1))
            return o if isinstance(o, Plan) else manual("banish", f"Banishing {o.name}.", o, confirm=True)
        m = re.fullmatch(rf"(?:bounce|return|recall|send|put|move) (.+?) (?:back )?(?:to|into) {_HAND_RX}", t) or \
            re.fullmatch(rf"(.+?) (?:returns|goes back|goes|comes back|is returned|bounces) (?:to|into) {_HAND_RX}", t) or \
            re.fullmatch(r"bounce (.+)", t)
        if m:
            o = obj_or_plan(m.group(1))
            if isinstance(o, Plan):
                return o
            return manual("bounce", f"Returning {o.name} to {who_name(o.owner).lower().replace('you', 'your')} hand."
                          .replace("ai hand", "the AI's hand"), o)
        m = re.fullmatch(rf"(?:({_WHO}) )?(?:recycles?) (\d+)(?: of (?:my|their|its))? runes?", t) or \
            re.fullmatch(r"recycle (?:a|1|one) rune", t)
        if m:
            n = int(m.group(2) or 1) if m.lastindex and m.lastindex >= 2 else 1
            who = who_of(m.group(1) if m.lastindex and m.lastindex >= 1 else None)
            return manual("recycle_rune", f"{who_name(who)} recycle{'s' if who != self.h else ''} {n} rune{'s' if n != 1 else ''}.",
                          amount=n, player=who)
        m = re.fullmatch(r"recycle (.+)", t) or \
            re.fullmatch(r"(?:put|place|send) (.+?) (?:on|at|to) the bottom(?: of (?:my|the|their|its) deck)?", t) or \
            re.fullmatch(r"(.+?) (?:goes|is put|is placed) (?:to|on|at) the bottom(?: of (?:my|the|their|its) deck)?", t)
        if m:
            o = obj_or_plan(m.group(1))
            return o if isinstance(o, Plan) else manual("recycle", f"Recycling {o.name} to the bottom of the deck.", o)
        # --- statuses
        m = re.fullmatch(r"(?:unstun|unfreeze|wake up|wake) (.+)", t) or \
            re.fullmatch(r"(?:clear|remove|lift) (?:the )?stun (?:on|from|off) (.+)", t) or \
            re.fullmatch(r"(.+?) (?:is no longer|isn't|is not|is un) ?stunned", t)
        if m:
            o = obj_or_plan(m.group(1))
            return o if isinstance(o, Plan) else manual("unstun", f"{o.name} is no longer stunned.", o)
        m = re.fullmatch(r"(?:stun|freeze) (.+)", t) or re.fullmatch(r"(.+?) (?:is|gets) stunned", t)
        if m:
            o = obj_or_plan(m.group(1))
            return o if isinstance(o, Plan) else manual("stun", f"Stunning {o.name}.", o)
        m = re.fullmatch(r"(?:spend|use|remove|take|pop|consume|clear)(?: the| a| its)? buff (?:on|from|off|of) (.+)", t) or \
            re.fullmatch(r"(.+?) (?:spends|uses|pops|loses|consumes)(?: its| the| a)? buff", t) or re.fullmatch(r"unbuff (.+)", t)
        if m:
            o = obj_or_plan(m.group(1))
            return o if isinstance(o, Plan) else manual("unbuff", f"{o.name} spends its buff.", o)
        m = re.fullmatch(r"(?:buff|give a buff to|put a buff on) (.+)", t) or re.fullmatch(r"give (.+?) (?:a )?buff", t) or \
            re.fullmatch(r"(.+?) (?:gets|gains) (?:a )?buff", t)
        if m:
            o = obj_or_plan(m.group(1))
            return o if isinstance(o, Plan) else manual("buff", f"Buffing {o.name}.", o)
        m = re.fullmatch(r"(?:give |add )?([+-]?\d+) might (?:to |on |for )?(.+?)(?: (?:this turn|permanently|forever|until end of turn))?", t) or \
            re.fullmatch(r"(.+?) (?:gets|gains|has|loses) ([+-]?\d+) might(?: (?:this turn|permanently|forever|until end of turn))?", t)
        if m:
            if m.group(1).lstrip("+-").isdigit():
                n, name = m.group(1), m.group(2)
            else:
                name, n = m.group(1), m.group(2)
                if "loses" in t and not n.startswith("-"):
                    n = "-" + n
            o = obj_or_plan(name)
            if isinstance(o, Plan):
                return o
            dur = "permanent" if re.search(r"permanent|forever", t) else "turn"
            return manual("might", f"{o.name} gets {int(n):+d} might{' permanently' if dur == 'permanent' else ' this turn'}.",
                          o, amount=int(n), duration=dur)
        m = re.fullmatch(rf"(?:give|grant) (.+?) ({_KW_RX})(?: (\d+))?(?: this turn| until end of turn| permanently| forever)?", t) or \
            re.fullmatch(rf"(.+?) (?:gains?|gets?|has|now has) ({_KW_RX})(?: (\d+))?(?: this turn| until end of turn| permanently| forever)?", t)
        if m:
            o = obj_or_plan(m.group(1))
            if isinstance(o, Plan):
                return o
            kw = m.group(2).replace(" ", "-")
            dur = "permanent" if re.search(r"permanent|forever", t) else "turn"
            return manual("keyword", f"{o.name} gains {kw.title()}{' permanently' if dur == 'permanent' else ' this turn'}.",
                          o, keyword=kw, duration=dur)
        m = re.fullmatch(rf"(?:({_WHO}) )?(?:exhausts?|taps?|uses?|spends?) (\d+)(?: of (?:my|their|its))? runes?", t)
        if m:
            who = who_of(m.group(1))
            return manual("exhaust_rune", f"{who_name(who)} exhaust{'s' if who != self.h else ''} {m.group(2)} rune{'s' if m.group(2) != '1' else ''}.",
                          amount=int(m.group(2)), player=who)
        m = re.fullmatch(rf"(?:({_WHO}) )?(?:ready|readies|untaps?|refresh|refreshes) (\d+)(?: of (?:my|their|its))? runes?", t)
        if m:
            who = who_of(m.group(1))
            return manual("ready_rune", f"{who_name(who)} read{'ies' if who != self.h else 'y'} {m.group(2)} rune{'s' if m.group(2) != '1' else ''}.",
                          count=int(m.group(2)), player=who)
        m = re.fullmatch(r"(?:ready|untap|unexhaust|refresh) (.+)", t)
        if m and not re.fullmatch(r"(my |all |the |their |all their |all my )?(runes?|all runes|my runes|all my runes)", m.group(1)):
            o = obj_or_plan(m.group(1))
            return o if isinstance(o, Plan) else manual("ready", f"Readying {o.name}.", o)
        m = re.fullmatch(r"(?:exhaust|tap) (.+)", t)
        if m:
            o = obj_or_plan(m.group(1))
            return o if isinstance(o, Plan) else manual("exhaust", f"Exhausting {o.name}.", o)
        m = re.fullmatch(r"(?:heal|remove damage from|clear damage on|fully heal) (.+)", t)
        if m:
            o = obj_or_plan(m.group(1))
            return o if isinstance(o, Plan) else manual("heal", f"Healing {o.name}.", o)
        m = re.fullmatch(r"(?:attach|equip|put|strap) (.+?) (?:to|on|onto) (.+)", t)
        if m:
            eq = obj_or_plan(m.group(1), owner=self.h)
            if isinstance(eq, Plan):
                return eq
            u = obj_or_plan(m.group(2))
            if isinstance(u, Plan):
                return u
            if not eq.is_gear:
                return _no(f"{eq.name} isn't gear.")
            return manual("attach", f"Attaching {eq.name} to {u.name}.", eq, to_object=u.id)
        m = re.fullmatch(rf"(?:({_WHO}) )?(?:draws?|drew)(?: (\d+))?(?: cards?)?", t)
        if m:
            who, n = who_of(m.group(1)), int(m.group(2) or 1)
            return manual("draw", f"{who_name(who)} draw{'s' if who != self.h else ''} {n}.", amount=n, player=who)
        m = re.fullmatch(rf"(?:({_WHO}) )?(?:discards?|discarded)(?: (\d+))?(?: cards?)?", t)
        if m:
            who, n = who_of(m.group(1)), int(m.group(2) or 1)
            return manual("discard", f"{who_name(who)} discard{'s' if who != self.h else ''} {n}.", amount=n, player=who)
        m = re.fullmatch(rf"(?:({_WHO}) )?(?:mills?|milled) (\d+)(?: cards?)?", t) or \
            re.fullmatch(rf"(?:({_WHO}) )?(?:trash|trashes|discard|discards|bin) (?:the |my |their )?top (\d+)?(?: ?cards?)?(?: of (?:my|the|their) deck)?", t)
        if m:
            who, n = who_of(m.group(1)), int(m.group(2) or 1)
            return manual("mill", f"{who_name(who)} mill{'s' if who != self.h else ''} {n}.", amount=n, player=who)
        m = re.fullmatch(rf"(?:({_WHO}) )?(?:channels?|channeled)(?: (\d+))?(?: runes?)?( exhausted)?", t)
        if m:
            who, n = who_of(m.group(1)), int(m.group(2) or 1)
            return manual("channel", f"{who_name(who)} channel{'s' if who != self.h else ''} {n} rune{'s' if n != 1 else ''}.",
                          amount=n, exhausted=bool(m.group(3)), player=who)
        m = re.fullmatch(rf"(?:({_WHO}) )?(?:ready|readies|refresh|refreshes|untaps?)(?: all| my| all my| the| their| all their)? runes", t)
        if m:
            who = who_of(m.group(1))
            return manual("ready_rune", f"Readying {'your' if who == self.h else 'the AI' + chr(39) + 's'} runes.", player=who)
        m = re.fullmatch(rf"(?:({_WHO}) )?(?:gains?|gets?|earns?|has|have|loses?|lost) (\d+) (?:xp|experience|experience points?)", t) or \
            re.fullmatch(r"(?:plus|add|\+)(\d+) (?:xp|experience)", t)
        if m:
            who = who_of(m.group(1) if m.lastindex >= 2 else None)
            n = int(m.group(2) if m.lastindex >= 2 else m.group(1))
            if re.search(r"\blos", t):
                n = -n
            return manual("xp", f"{who_name(who)} {'gain' if n >= 0 else 'lose'}{'s' if who != self.h else ''} {abs(n)} XP.", amount=n, player=who)
        # --- who holds a battlefield (CR 190 control)
        who_s = bf_s = None
        m = re.fullmatch(rf"({_WHO}|nobody|no one|noone) (?:now )?(?:controls?|takes?|took|holds?|conquers?|conquered|captures?|captured|claims?|owns?|has|have|gets?|got|wins?|won) (.+)", t)
        if m:
            who_s, bf_s = m.group(1), m.group(2)
        else:
            m = re.fullmatch(rf"(?:give|hand) (.+?) to ({_WHO})", t) or \
                re.fullmatch(r"(.+?) (?:is|is now|belongs to|goes to) (mine|theirs|yours|ours|the ai's|ai's|neutral|uncontrolled|nobody's|no one's|empty|controlled by me|controlled by the ai|controlled by them)", t)
            if m:
                bf_s, who_s = m.group(1), m.group(2)      # "the peak is mine", "give the peak to the ai"
        if m:
            bf = self._bf(bf_s)
            if bf is None:
                return _no(f"I don't know a battlefield called {bf_s}. Battlefields: " + ", ".join(b.name for b in g.battlefields) + ".")
            if who_s in _NOBODY or who_s in ("empty",):
                return manual("control", f"Nobody holds {bf.name}.", battlefield=bf.id, player=None)
            idx = self.h if who_s in _ME_WORDS or who_s in ("mine", "yours", "ours", "controlled by me") else self.ai
            return manual("control", f"{who_name(idx)} {'hold' if idx == self.h else 'holds'} {bf.name}.", battlefield=bf.id, player=idx)
        # --- things that only happen with the real cards: acknowledge them
        if re.fullmatch(r"(?:i )?(?:shuffle|shuffled|shuffling)(?: (?:my|the) deck)?|(?:i )?predict(?: \d+)?|"
                        r"(?:i )?(?:look at|looked at|peek at|reveal|revealed) .+", t):
            return Plan("ui", "Okay, do that with your real cards. Tell me anything that changes the board.", ui={"ack": True})
        m = re.fullmatch(r"(?:add|gain|i gain|i get|i have) (\d+) energy", t)
        if m:
            return manual("add", f"Adding {m.group(1)} energy to your pool.", energy=int(m.group(1)))
        m = re.fullmatch(r"(i|we|me|ai|the ai|computer|the computer|opponent|the opponent|they|enemy|the enemy) (?:gains?|gets?|scores?|wins?|takes?|loses?|lose) (\d+) points?", t) or \
            re.fullmatch(r"(?:give|add) (\d+) points? to (me|the ai|ai|the opponent|opponent|them|the computer|computer)", t) or \
            re.fullmatch(r"(?:plus|add|\+)(\d+) points?(?: (?:for|to) (me|the ai|ai|the opponent|opponent|them))?", t)
        if m:
            who_s = m.group(1) if not m.group(1).isdigit() else (m.group(2) or "me")
            n = int(m.group(2) if not m.group(1).isdigit() else m.group(1))
            if re.search(r"\blos", t):
                n = -n
            who = self.h if who_s in ("i", "we", "me") else self.ai
            return manual("points", f"{'You' if who == self.h else g.players[who].name} {'gain' if n >= 0 else 'lose'} {abs(n)} point{'s' if abs(n) != 1 else ''}.",
                          amount=n, player=who)
        m = re.fullmatch(r"(?:i )?(?:lose|minus|-)(\d+) points?", t)
        if m:
            return manual("points", f"You lose {m.group(1)} point(s).", amount=-int(m.group(1)), player=self.h)
        m = re.fullmatch(r"(?:make|create|summon|spawn|add)(?: a| 1)? (?:(.+?) )?token(?: (?:at|to|in|on) (.+))?", t)
        if m:
            name = (m.group(1) or "recruit").strip()
            name = re.sub(r"\b(ready|exhausted)\b", "", name).strip() or "recruit"
            loc = BASE
            if m.group(2):
                bf = self._bf(m.group(2))
                if bf is None and not re.fullmatch(r"(the )?(base|home)", m.group(2)):
                    return _no(f"I don't know a battlefield called {m.group(2)}.")
                loc = bf.id if bf else BASE
            return manual("token", f"Creating a {name.title()} token at {self._bf_name(loc)}.", name=name.title(), to=loc,
                          ready=" ready" in f" {t}")
        m = re.fullmatch(r"(?:my )?hand(?: size)?(?: is| has| equals)? (\d+)(?: cards?)?", t) or re.fullmatch(r"i have (\d+) cards?(?: in (?:my )?hand)?", t)
        if m:
            return manual("hand_size", f"Hand size set to {m.group(1)}.", amount=int(m.group(1)))
        m = re.fullmatch(r"(?:my )?deck(?: size)?(?: is| has| equals)? (\d+)(?: cards?)?", t)
        if m:
            return manual("deck_size", f"Deck size set to {m.group(1)}.", amount=int(m.group(1)))
        # manual move (outside the main phase, or for enemy units)
        m = re.fullmatch(r"(?:move|put|place|teleport) (.+?) (?:to|into|at|onto) (.+)", t)
        if m:
            o = obj_or_plan(m.group(1))
            if isinstance(o, Plan):
                return o
            dest_s = _strip_articles(m.group(2))
            bf = self._bf(dest_s)
            if bf is None and not re.fullmatch(r"(base|home|my base|their base|the base)", dest_s):
                return _no(f"I don't know a battlefield called {dest_s}.")
            loc = bf.id if bf else BASE
            return manual("move", f"Moving {o.name} to {self._bf_name(loc)} (manual).", o, to=loc, confirm=True)
        if re.fullmatch(r"(select|pick|tap|choose|grab) (.+)", t):
            o = obj_or_plan(re.sub(r"^(select|pick|tap|choose|grab) ", "", t))
            return o if isinstance(o, Plan) else Plan("ui", f"Selected {o.name}.", ui={"select": o.id})
        return None

    # ------------------------------------------------------------------ entity resolution
    def _board_objects(self, phrase: str, owner: Optional[int] = None, only_units: bool = False) -> list[GameObject]:
        """Board objects whose name sounds like ``phrase``. Qualifiers: my/enemy, 'at <bf>'."""
        phrase = phrase.strip().lower()
        if not phrase:
            return []
        if re.match(rf"^{_ENEMY_WORDS} ", phrase + " "):
            owner, phrase = self.ai, re.sub(rf"^{_ENEMY_WORDS} ?", "", phrase).strip()
        elif re.match(rf"^{_MINE_WORDS} ", phrase + " "):
            owner, phrase = self.h, re.sub(rf"^{_MINE_WORDS} ?", "", phrase).strip()
        loc = None
        mm = re.fullmatch(r"(.+?) (?:at|on|in|from) (.+)", phrase)
        if mm:
            bf = self._bf(mm.group(2))
            if bf or re.fullmatch(r"(the |my |their )?(base|home)", mm.group(2)):
                loc = bf.id if bf else BASE
                phrase = mm.group(1).strip()
        phrase = _strip_articles(phrase)
        pool = [o for o in self.g.board() if not o.is_rune and (owner is None or o.controller == owner)
                and (loc is None or o.location == loc) and (not only_units or o.is_unit)]
        for p in self.g.players:
            if p.legend and (owner is None or p.idx == owner) and not only_units and loc is None:
                pool.append(p.legend)
        if not pool:
            return []
        if re.fullmatch(r"(legend|my legend|the legend)", phrase) and self.me.legend:
            return [self.me.legend]
        if re.fullmatch(r"(champion|my champion)", phrase):
            champs = [o for o in pool if o.card.is_champion and o.controller == (owner if owner is not None else self.h)]
            if champs:
                return champs
        scored: list[tuple[float, GameObject]] = []
        for o in pool:
            name = o.name.lower()
            s = max(fuzz.WRatio(phrase, name), fuzz.token_set_ratio(phrase, name),
                    fuzz.partial_ratio(phrase, name) if len(phrase) >= 4 else 0)
            # a word of the phrase that exactly matches a word of the name counts a lot
            if any(w in name.replace(",", " ").split() for w in phrase.split() if len(w) >= 4):
                s = max(s, 88)
            scored.append((s, o))
        scored.sort(key=lambda x: -x[0])
        if not scored or scored[0][0] < 70:
            return []
        best = scored[0][0]
        return [o for s, o in scored if s >= best - 4 and s >= 70]

    def _bf(self, phrase: str):
        phrase = _strip_articles((phrase or "").strip().lower())
        phrase = re.sub(r"^(battlefield|bf|field) ", "", phrase)
        if not phrase or re.fullmatch(r"(base|home|my base)", phrase):
            return None
        bfs = self.g.battlefields
        m = re.fullmatch(r"(?:battlefield |bf )?(\d)|(first|second|third|left|middle|right|center|centre|last)(?: battlefield| one| bf)?", phrase)
        if m:
            i = int(m.group(1)) - 1 if m.group(1) else _ORDINALS[m.group(2)]
            if -len(bfs) <= i < len(bfs):
                return bfs[i]
        best, best_s = None, 0
        for bf in bfs:
            name = bf.name.lower()
            s = max(fuzz.WRatio(phrase, name), fuzz.token_set_ratio(phrase, name),
                    fuzz.partial_ratio(phrase, name) if len(phrase) >= 4 else 0)
            if any(w in re.split(r"[ ,'\-]", name) for w in phrase.split() if len(w) >= 4):
                s = max(s, 90)
            if s > best_s:
                best, best_s = bf, s
        return best if best_s >= 70 else None

    def _bf_name(self, loc: str) -> str:
        if loc == BASE:
            return "base"
        bf = self.g.bf_by_id(loc)
        return bf.name if bf else loc

    def _card(self, phrase: str):
        """A card from the registered deck (or the whole database). Plan when ambiguous/unknown."""
        matches = self.rec.recognize(phrase, limit=4)
        if not matches:
            return _no(f"I don't know a card called {phrase}.")
        top = matches[0]
        if top.score >= 75 and (len(matches) == 1 or matches[1].score <= top.score - 10 or
                                matches[1].card.name == top.card.name):
            return top.card
        choices = []
        seen = set()
        for mt in matches:
            if mt.card.name in seen:
                continue
            seen.add(mt.card.name)
            choices.append({"label": f"{mt.card.name} ({mt.card.id})",
                            "plan": Plan("answer", f"Playing {mt.card.name}.", answer={"type": "play", "card_id": mt.card.id})})
        return Plan("none", f"Did you mean {' or '.join(c['label'] for c in choices)}?", choices=choices)


# ----------------------------------------------------------------------------- applying plans
def apply_plan(game: Game, human: int, recognizer: Recognizer, plan: Plan) -> dict:
    """Run a plan against the game: the answer or manual action, then any
    follow-up phrases against the prompts that open next. Returns what happened."""
    p = game.players[human]

    def new_errors(since: int) -> list[str]:
        return [re.sub(r"^Illegal(?: reaction)?: ", "", e["text"]) for e in game.events[since:]
                if e.get("kind") == "error" and e.get("player") in (None, human)]

    before = len(game.events)
    if plan.kind == "answer":
        if game.pending is None or (plan.prompt_id is not None and game.pending.id != plan.prompt_id):
            return {"applied": False, "say": "That decision has already passed.", "errors": ["stale prompt"]}
        game.answer(game.pending.id, plan.answer)
    elif plan.kind == "manual":
        game.apply_manual(p, dict(plan.manual or {}))
    else:
        return {"applied": False, "say": plan.say, "errors": []}
    errors = new_errors(before)
    if errors:
        # The engine refused it (can't pay, illegal move, ...): say why, not "Playing X".
        return {"applied": False, "say": "Couldn't: " + " ".join(errors), "errors": errors}
    said: list[str] = [plan.say] if plan.say else []
    # follow-ups: "...on jinx" answers the target prompt the play just opened
    for phrase in plan.followups:
        pend = game.pending
        if pend is None or pend.player != human or pend.kind not in ("choose", "yes_no", "choose_battlefield"):
            break
        sub = VoiceInterpreter(game, human, recognizer).interpret(phrase)
        if sub.kind != "answer":
            said.append(sub.say)
            break
        b2 = len(game.events)
        game.answer(pend.id, sub.answer)
        said.append(sub.say)
        errs = new_errors(b2)
        if errs:
            said.append("Couldn't: " + " ".join(errs))
            errors += errs
            break
    # then-steps: whole commands that need the board as the first action left it
    # ("play B.F. Sword on Lee Sin" = play it, then Equip it to Lee Sin).
    for step in plan.then:
        # our own reaction window to what we just played is not what the player asked about
        guard = 0
        while game.pending is not None and game.pending.player == human and \
                game.pending.kind in ("reaction", "showdown") and guard < 3:
            game.answer(game.pending.id, {"type": "pass"})
            guard += 1
        pend = game.pending
        if pend is None or pend.player != human or pend.kind != "main_action":
            said.append("Finish the current decision, then say the rest again.")
            break
        if isinstance(step, dict):
            sub = _then_step(game, human, step, pend)
        else:
            sub = VoiceInterpreter(game, human, recognizer).interpret(str(step))
        if sub.kind not in ("answer", "manual"):
            said.append(sub.say)
            break
        sub.then = []
        res = apply_plan(game, human, recognizer, sub)
        said.append(res["say"])
        errors += res["errors"]
        if not res["applied"]:
            break
    return {"applied": True, "say": " ".join(said), "errors": errors}


def _then_step(game: Game, human: int, step: dict, pend: Prompt) -> Plan:
    """A structured follow-up: find the gear we just played and put it on the unit."""
    vi = VoiceInterpreter(game, human, None)  # type: ignore[arg-type]
    card_id = step.get("card_id")
    mine = [o for o in game.gear(human) if o.card.id == card_id and not o.attached_to]
    if not mine:
        return _no(f"I can't find {card_id} on your side of the board to attach.")
    eq = max(mine, key=lambda o: o.id)
    unit_ref = step.get("unit")
    if isinstance(unit_ref, int):
        unit = game.objects.get(unit_ref)
        if unit is None or not unit.on_board:
            return _no("That unit isn't on the board any more.")
    else:
        units = vi._board_objects(str(unit_ref), owner=human, only_units=True)
        if not units:
            return _no(f"I don't see a unit called {unit_ref} on your side.")
        unit = units[0]
    if step.get("action") == "equip" and eq.card.is_equipment:
        return Plan("answer", f"Equipping {eq.name} to {unit.name} ({game.equip_text(eq)}).",
                    answer={"type": "equip", "object": eq.id, "unit": unit.id}, prompt_id=pend.id)
    return Plan("manual", f"Attaching {eq.name} to {unit.name}.", manual={"action": "attach", "object": eq.id, "to_object": unit.id})


def interpret(game: Game, human: int, recognizer: Recognizer, text: str) -> Plan:
    return VoiceInterpreter(game, human, recognizer).interpret(text)
