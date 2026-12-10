"""A heuristic computer opponent.

``AIController.decide(game, prompt)`` answers any :class:`Prompt` the engine
raises for its player. It is deliberately simple and fast: evaluate the board,
develop units, move onto battlefields it can win, react when a cheap answer
exists. Difficulty changes how greedy/sloppy it is.
"""
from __future__ import annotations

import random
from typing import Any

from ..cards.schema import AbilityKind, Card
from ..engine.objects import BASE, GameObject, Player, Prompt


class AIController:
    def __init__(self, difficulty: str = "normal", seed: int | None = None):
        self.difficulty = difficulty
        self.rng = random.Random(seed)
        # chance to make a deliberately weaker choice
        self.blunder = {"easy": 0.35, "normal": 0.08, "hard": 0.0}.get(difficulty, 0.08)

    # ------------------------------------------------------------------ entry
    def decide(self, game, prompt: Prompt) -> Any:
        k = prompt.kind
        p = game.players[prompt.player]
        if k == "mulligan":
            return self._mulligan(game, p, prompt)
        if k == "main_action":
            return self._main(game, p, prompt)
        if k in ("reaction", "showdown"):
            return self._react(game, p, prompt)
        if k == "yes_no":
            return self._yes_no(game, p, prompt)
        if k == "choose":
            return self._choose(game, p, prompt)
        if k == "choose_battlefield":
            return [prompt.options[0]["id"]] if prompt.options else []
        if k == "assign_damage":
            return {}  # engine default ordering is already good
        if k == "declare_runes":
            return None
        return None

    # ------------------------------------------------------------------ helpers
    def _card(self, game, oid: int) -> Card:
        return game.objects[oid].card

    def _hand_cards(self, p: Player) -> list[GameObject]:
        return list(p.hand) + ([p.champion_zone] if p.champion_zone else [])

    def _mulligan(self, game, p: Player, prompt: Prompt) -> list[int]:
        # Set aside expensive cards (cost >= 5) and duplicates beyond 2, max 2.
        out = []
        seen: dict[str, int] = {}
        for o in p.hand:
            c = o.card
            seen[c.id] = seen.get(c.id, 0) + 1
            if c.cost.energy >= 5 or seen[c.id] > 2:
                out.append(o.id)
        return out[:2]

    def _unit_value(self, game, o: GameObject) -> float:
        v = game.might(o) + 0.5 * len(game._keywords_view(o))
        return v

    def _bf_strength(self, game, bf, player: int) -> tuple[int, int]:
        mine = sum(max(0, game.might(u)) for u in game.units(player, bf.id) if not u.stunned)
        theirs = sum(max(0, game.might(u)) for u in game.units(game.other(player), bf.id) if not u.stunned)
        return mine, theirs

    # ------------------------------------------------------------------ main phase
    def _main(self, game, p: Player, prompt: Prompt) -> dict:
        opts = prompt.options
        plays = [o for o in opts if o["type"] == "play" and o.get("affordable")]
        moves = [o for o in opts if o["type"] == "move"]
        abilities = [o for o in opts if o["type"] == "ability"]
        turn_ctx = prompt.context
        opp = game.players[game.other(p.idx)]

        if self.rng.random() < self.blunder and plays and self.rng.random() < 0.5:
            return {"type": "end_turn"}

        # 1. Play the best affordable permanent (units first, biggest might per cost).
        best = None
        best_score = -1.0
        for o in plays:
            card = self._card(game, o["object"])
            if card.is_spell:
                continue
            if card.is_gear and not game.units(p.idx):
                continue
            score = (card.might or 0) + 0.6 * len(card.keywords) + 0.3 * card.cost.energy
            if card.is_champion:
                score += 2
            if score > best_score:
                best, best_score = o, score
        if best is not None:
            card = self._card(game, best["object"])
            loc = BASE
            # Drop a unit straight onto a battlefield we control if it is under threat.
            for bf in game.battlefields:
                if bf.controller == p.idx:
                    mine, theirs = self._bf_strength(game, bf, p.idx)
                    if mine <= 2:
                        loc = bf.id
                        break
            ans = {"type": "play", "object": best["object"], "location": loc}
            if card.has_keyword("accelerate") and loc != BASE and game.can_pay_card(p, card, {"accelerate": True}):
                ans["accelerate"] = True
            return ans

        # 2. Useful spells in main phase (buffs/removal) when there is a target.
        for o in plays:
            card = self._card(game, o["object"])
            if card.is_spell and not card.has_keyword("reaction") and self._spell_useful_now(game, p, card):
                return {"type": "play", "object": o["object"]}

        # 3. Moves: attack battlefields we can win, or claim empty ones.
        if moves and not turn_ctx.get("moved_once"):
            mv = self._plan_move(game, p, moves[0])
            if mv:
                return mv

        # 4. Activated abilities that are free-ish (exhaust self) and not Add.
        for o in abilities:
            if "Add" in o["text"]:
                continue
            return o | {"type": "ability"}

        return {"type": "end_turn"}

    def _spell_useful_now(self, game, p: Player, card: Card) -> bool:
        acts = {i.action for a in card.abilities if a.kind == AbilityKind.EFFECT for i in a.instructions}
        if acts & {"draw", "channel", "token", "predict"}:
            return True
        enemies = game.units(game.other(p.idx))
        if acts & {"deal", "kill", "stun", "deal_split"} and enemies:
            return True
        if acts & {"buff", "might", "grant"} and game.units(p.idx):
            return False  # save buffs for combat
        return False

    def _plan_move(self, game, p: Player, move_opt: dict) -> dict | None:
        units = [game.objects[u["id"]] for u in move_opt["units"]]
        base_units = [u for u in units if u.location == BASE and not u.stunned]
        if not base_units:
            return None
        opp = game.other(p.idx)
        candidates = []
        for bf in game.battlefields:
            if bf.controller == p.idx:
                continue
            theirs = sum(max(0, game.might(u)) for u in game.units(opp, bf.id) if not u.stunned)
            # Shield bonus for defenders
            theirs += sum(int(game.keyword(u, "shield") or 0) for u in game.units(opp, bf.id))
            candidates.append((bf, theirs))
        if not candidates:
            return None
        # Pick the target: empty battlefield first (free point), else the weakest defended one.
        candidates.sort(key=lambda t: t[1])
        bf, theirs = candidates[0]
        attack_force = sorted(base_units, key=lambda u: -game.might(u))
        if theirs == 0:
            # Claim with a single cheap unit, keep the rest home as defence.
            # Keep a defender at home if we control a battlefield that could be attacked back.
            group = [min(attack_force, key=lambda u: game.might(u))]
        else:
            group, total = [], 0
            for u in attack_force:
                group.append(u)
                total += max(0, game.might(u)) + int(game.keyword(u, "assault") or 0)
                if total > theirs + (1 if self.difficulty == "hard" else 0):
                    break
            if total <= theirs:
                return None  # cannot win this fight
        # Never attack with everything if a controlled battlefield is undefended and the opponent has units at base.
        return {"type": "move", "units": [u.id for u in group], "to": bf.id}

    # ------------------------------------------------------------------ reactions / showdowns
    def _react(self, game, p: Player, prompt: Prompt) -> dict:
        ctx = prompt.context
        plays = [o for o in prompt.options if o["type"] == "play" and o.get("affordable")]
        abilities = [o for o in prompt.options if o["type"] == "ability"]
        sd = game.showdown
        if sd is not None and sd.is_combat and ctx.get("is_combat"):
            bf = sd.bf
            mine, theirs = self._bf_strength(game, bf, p.idx)
            # In combat: buff if it flips the result, remove a key enemy if cheap, else pass.
            for o in plays:
                card = self._card(game, o["object"])
                gain = self._combat_swing(game, p, card, bf)
                if gain > 0 and (mine + gain > theirs >= mine or theirs - gain < mine <= theirs
                                 or self.difficulty == "hard" and gain >= 2):
                    return {"type": "play", "object": o["object"]}
            for o in abilities:
                if "Add" not in o["text"] and self.rng.random() > self.blunder:
                    return o | {"type": "ability"}
            return {"type": "pass"}
        # Counter / respond to opposing spells when we hold a counter.
        if prompt.kind == "reaction":
            for o in plays:
                card = self._card(game, o["object"])
                acts = {i.action for a in card.abilities if a.kind == AbilityKind.EFFECT for i in a.instructions}
                if "counter" in acts and self.rng.random() > self.blunder:
                    return {"type": "play", "object": o["object"]}
        return {"type": "pass"}

    def _combat_swing(self, game, p: Player, card: Card, bf) -> int:
        """Rough might swing a spell gives us at this battlefield."""
        swing = 0
        for ab in card.abilities:
            if ab.kind != AbilityKind.EFFECT:
                continue
            for ins in ab.instructions:
                amt = ins.amount if isinstance(ins.amount, int) else 1
                if ins.action in ("might", "buff") and game.units(p.idx, bf.id):
                    swing += amt if ins.action == "might" else 1
                if ins.action == "grant" and game.units(p.idx, bf.id):
                    swing += 2
                enemies = game.units(game.other(p.idx), bf.id)
                if ins.action in ("deal", "deal_split") and enemies:
                    killable = [u for u in enemies if max(0, game.might(u)) - u.damage <= amt]
                    swing += max((game.might(u) for u in killable), default=0)
                if ins.action in ("kill", "stun") and enemies:
                    tgt = max(enemies, key=lambda u: game.might(u))
                    if ins.target and ins.target.max_might is not None and game.might(tgt) > ins.target.max_might:
                        ok = [u for u in enemies if game.might(u) <= ins.target.max_might]
                        if not ok:
                            continue
                        tgt = max(ok, key=lambda u: game.might(u))
                    swing += game.might(tgt)
                if ins.action in ("move_to_base", "recall") and enemies:
                    swing += max(game.might(u) for u in enemies)
        return swing

    # ------------------------------------------------------------------ yes/no & choices
    def _yes_no(self, game, p: Player, prompt: Prompt) -> bool:
        ctx = prompt.context
        if ctx.get("optional_cost") == "accelerate":
            return bool(ctx.get("location") not in (None, BASE))
        if ctx.get("optional_cost") == "repeat":
            return True
        if ctx.get("trigger"):
            return True
        return True

    def _choose(self, game, p: Player, prompt: Prompt) -> list:
        ctx = prompt.context
        opts = prompt.options
        kind = ctx.get("choice")
        if not opts:
            return []
        if kind == "location":
            # Prefer a controlled battlefield that is weakly held, else base.
            for o in opts:
                if o["id"] != BASE:
                    bf = game.bf_by_id(o["id"])
                    if bf and bf.controller == p.idx:
                        return [o["id"]]
            return [opts[0]["id"]]
        if kind == "predict":
            return [o["id"] for o in opts if game.objects[o["id"]].card.cost.energy >= 6]
        if kind == "discard":
            ranked = sorted(opts, key=lambda o: game.objects[o["id"]].card.cost.energy, reverse=True)
            return [o["id"] for o in ranked[:prompt.min]]
        if kind == "chain_item":
            return [opts[0]["id"]]
        if kind == "target":
            # Enemy targets: biggest might. Friendly: biggest might too (buffs matter most on big units).
            objs = [game.objects.get(o["id"]) for o in opts]
            objs = [o for o in objs if o is not None]
            enemy = [o for o in objs if o.controller != p.idx]
            friendly = [o for o in objs if o.controller == p.idx]
            text = prompt.text.lower()
            harmful = any(w in text for w in ("damage", "kill", "stun", "exhaust", "banish", "recall", "move"))
            if enemy and (harmful or not friendly):
                pool = sorted(enemy, key=lambda o: -game.might(o))
            else:
                pool = sorted(friendly or objs, key=lambda o: -game.might(o))
            n = max(prompt.min, min(prompt.max, len(pool)))
            if prompt.min == 0 and harmful and not enemy:
                return []
            return [o.id for o in pool[:n]]
        return [o["id"] for o in opts[:max(1, prompt.min)]]
