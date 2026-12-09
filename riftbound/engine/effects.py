"""Executes a single parsed :class:`Instruction` against the game.

``execute(game, item, ins, chosen, prev)`` is a generator (it may ask the
controller questions) and returns the list of objects it affected so a
following instruction can refer to "it"/"them".
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Generator

from ..cards.schema import ANY_POWER, Instruction, TargetSpec
from .objects import BASE, GameObject, Prompt, TempMod, Zone

if TYPE_CHECKING:
    from .game import ChainItem, Game

Gen = Generator[Prompt, Any, Any]


def _amount(game: "Game", item: "ChainItem", ins: Instruction) -> int:
    a = ins.amount
    if isinstance(a, int):
        return a
    if a in (None, ""):
        return 1
    s = str(a).lower()
    src = item.source
    if s in ("x", "that much", "its might", "my might") and src is not None:
        return game.might(src) if src.is_unit else 0
    if "number of" in s or "each" in s:
        return 1
    try:
        return int(s)
    except ValueError:
        return 1


def _resolve_targets(game: "Game", item: "ChainItem", ins: Instruction, chosen: list[int],
                     prev: list[GameObject]) -> list[GameObject]:
    spec: TargetSpec | None = ins.target
    src = item.source
    if spec is None:
        return [src] if src is not None and src.on_board else []
    if spec.kind == "self":
        return [src] if src is not None else []
    if spec.kind == "it":
        return prev
    if spec.count == "all":
        return game.candidates(spec, item.controller, src, item.context.get("here"))
    return [game.objects[int(i)] for i in chosen if int(i) in game.objects]


def _player_targets(game: "Game", item: "ChainItem", ins: Instruction) -> list[int]:
    spec = ins.target
    if spec is None or spec.kind != "player":
        return [item.controller]
    if spec.owner == "enemy":
        return [game.other(item.controller)]
    if spec.count == "all":
        return [0, 1]
    return [item.controller]


def execute(game: "Game", item: "ChainItem", ins: Instruction, chosen: list[int],
            prev: list[GameObject]) -> Gen:
    a = ins.action
    p = game.players[item.controller]
    src = item.source
    n = _amount(game, item, ins)
    if ins.condition and src is not None and not game._condition(src, ins.condition):
        return []
    targets = _resolve_targets(game, item, ins, chosen, prev)
    if ins.optional and targets and p.is_ai is False and ins.target and ins.target.kind not in ("self",):
        pass  # the human already chose (0 targets = declined)

    if a == "deal":
        for t in targets:
            game.deal(t, n, source=item.label)
        return targets
    if a == "deal_split":
        if not targets:
            return []
        if len(targets) == 1:
            game.deal(targets[0], n, source=item.label)
        else:
            split = yield from _split(game, item.controller, n, targets)
            for t, d in split.items():
                game.deal(game.objects[t], d, source=item.label)
        return targets
    if a == "kill":
        for t in targets:
            yield from game.kill(t, cause=item.label)
        return targets
    if a == "banish":
        for t in targets:
            game._banish(t)
            game.log(f"{t.name} is banished.", kind="banish")
        return targets
    if a == "stun":
        for t in targets:
            if t.is_unit:
                t.stunned = True
                game.log(f"{t.name} is stunned.", kind="stun", object=t.id)
        return targets
    if a == "buff":
        for t in targets:
            if t.is_unit and t.buffs == 0:
                t.buffs = 1
                game.log(f"{t.name} is buffed (+1 might).", kind="buff", object=t.id)
        return targets
    if a in ("might", "might_self"):
        dur = (ins.value or {}).get("duration", "turn") if isinstance(ins.value, dict) else "turn"
        for t in targets:
            if t.is_unit:
                t.mods.append(TempMod("might", n, dur))
                game.log(f"{t.name} gets {n:+} might ({dur}).", kind="might", object=t.id)
        return targets
    if a in ("grant", "grant_self"):
        val = ins.value or {}
        dur = val.get("duration", "turn")
        for t in targets:
            for kw, kv in val.get("keywords", []):
                t.mods.append(TempMod("keyword", kv if kv is not None else True, dur, keyword=kw))
            game.log(f"{t.name} gains {', '.join(k for k, _ in val.get('keywords', []))} ({dur}).",
                     kind="grant", object=t.id)
        return targets
    if a == "heal":
        for t in targets:
            t.damage = 0
        return targets
    if a == "ready":
        for t in targets:
            t.exhausted = False
            game.log(f"{t.name} readies.", kind="ready", object=t.id)
        return targets
    if a == "exhaust":
        for t in targets:
            t.exhausted = True
            game.log(f"{t.name} is exhausted.", kind="exhaust", object=t.id)
        return targets
    if a == "prevent":
        for t in targets:
            t.prevent += n
        return targets
    if a == "move_to_base" or a == "recall":
        for t in targets:
            game.recall(t)
        return targets
    if a == "move_here":
        here = item.context.get("here")
        if here and targets:
            yield from game.move_units([t for t in targets if t.is_unit], here, reason=item.label)
        return targets
    if a == "move":
        units = [t for t in targets if t.is_unit]
        if not units:
            return []
        dest = yield from _choose_destination(game, item.controller, units, item.label)
        if dest is not None:
            yield from game.move_units(units, dest, reason=item.label)
        return targets
    if a == "draw":
        for pi in _player_targets(game, item, ins):
            yield from game.draw(game.players[pi], n)
        return []
    if a == "controller_draws":
        yield from game.draw(p, n)
        return []
    if a == "discard":
        for pi in _player_targets(game, item, ins):
            yield from _discard(game, game.players[pi], n)
        return []
    if a == "channel":
        exhausted = bool(ins.value and "exhausted" in str(ins.value))
        yield from game.channel(p, n, exhausted=exhausted)
        return []
    if a == "ready_runes":
        for r in p.runes:
            r.exhausted = False
        return []
    if a == "add":
        val = ins.value or {}
        e = val.get("energy", 0) if isinstance(val, dict) else 0
        pw = list(val.get("power", [])) if isinstance(val, dict) else []
        if e == "x":
            e = n
        p.pool.energy += int(e)
        for dom in pw:
            if dom == "own":
                dom = (src.card.domains[0].value if src is not None and src.card.domains else ANY_POWER)
            p.pool.add_power(dom)
        game.log(f"{p.name} adds {e} energy{(' + ' + ' '.join(pw) + ' power') if pw else ''} to the pool.",
                 kind="add", player=p.idx)
        return []
    if a == "recycle_trash":
        for o in list(p.trash)[-n:] if n else []:
            p.trash.remove(o)
            game._recycle_obj(o)
        return []
    if a == "recycle":
        for t in targets:
            game._recycle_obj(t)
        return targets
    if a == "token":
        val = ins.value or {}
        count = int(val.get("count", 1) or 1)
        name = val.get("name") or "Recruit"
        card = game.db.find_by_name(name) or game.db.get(f"TOKEN-{name.upper().replace(' ', '-')}") \
            or game.db.get("TOKEN-RECRUIT")
        where = val.get("where", "base")
        loc = BASE
        if where == "here" and item.context.get("here"):
            loc = item.context["here"]
        made = []
        for _ in range(count):
            o = game._new_obj(card, p.idx, Zone.BOARD)
            o.location = loc
            o.exhausted = not bool(val.get("ready"))
            if val.get("keyword"):
                o.mods.append(TempMod("keyword", True, "permanent", keyword=val["keyword"]))
            if val.get("might") and card.might is not None and val["might"] != card.might:
                o.mods.append(TempMod("might", int(val["might"]) - card.might, "permanent"))
            made.append(o)
            if o.at_battlefield:
                game._apply_contested(game.bf_by_id(loc), p.idx)
        game.log(f"{p.name} creates {count} {card.name} token(s) at {game._loc_name(loc)}.", kind="token",
                 player=p.idx)
        from ..cards.schema import Trigger
        for o in made:
            yield from game.fire_triggers(Trigger.PLAY, source=o)
        return made
    if a == "predict":
        yield from game.predict(p, n)
        return []
    if a == "gain_points":
        p.points += n
        game.log(f"{p.name} gains {n} point(s): {p.points}.", kind="points", player=p.idx)
        return []
    if a == "opponent_gains_point":
        o = game.players[game.other(p.idx)]
        o.points += n
        game.log(f"{o.name} gains {n} point(s): {o.points}.", kind="points", player=o.idx)
        return []
    if a == "gain_xp":
        p.xp += n
        game.log(f"{p.name} gains {n} XP ({p.xp}).", kind="xp", player=p.idx)
        return []
    if a == "counter":
        for cid in chosen:
            for c in game.chain:
                if c.id == int(cid):
                    c.context["counter"] = True
                    game.log(f"{item.label} counters {c.label}.", kind="counter")
        return []
    if a == "burn":
        for pi in _player_targets(game, item, ins):
            yield from game.burn_out(game.players[pi])
        return []
    if a == "fight":
        if len(targets) >= 2:
            a1, b1 = targets[0], targets[1]
            game.deal(b1, game.might(a1), source=item.label)
            game.deal(a1, game.might(b1), source=item.label)
        return targets
    if a == "play_from_hand":
        # "You may play a unit from your hand to here" style; AI skips, human resolves manually.
        if not p.is_ai:
            yield from game.ask(p.idx, Prompt("manual_effect", p.idx,
                                              f"{item.label}: resolve by hand (play the card, then declare it).",
                                              context={"text": ins.raw}))
        return []
    if a in ("empower", "disempower"):
        for t in targets:
            t.empowered = a == "empower"
            game.log(f"{t.name} is {'empowered' if t.empowered else 'disempowered'}.", kind="empower", object=t.id)
        return targets
    if a in ("enter_ready", "enter_exhausted", "static_might", "static_keyword", "static_flag", "cost_less"):
        return []  # continuous / play-time effects handled elsewhere
    game.log(f"Unhandled effect '{a}': {ins.raw}", kind="warning")
    if not p.is_ai:
        yield from game.ask(p.idx, Prompt("manual_effect", p.idx, f"Resolve by hand: {ins.raw}",
                                          context={"text": ins.raw}))
    return []


def _split(game: "Game", player: int, total: int, targets: list[GameObject]) -> Gen:
    p = game.players[player]
    if p.is_ai:
        # kill as many as possible, biggest first
        out: dict[int, int] = {}
        left = total
        for t in sorted(targets, key=lambda u: max(0, game.might(u)) - u.damage):
            need = max(1, max(0, game.might(t)) - t.damage)
            if left >= need:
                out[t.id] = need
                left -= need
        if left and targets:
            k = targets[0].id
            out[k] = out.get(k, 0) + left
        return out
    ans = yield from game.ask(player, Prompt("assign_damage", player, f"Split {total} damage among the targets.",
                                             options=[t.view() | {"might": game.might(t)} for t in targets],
                                             amount=total))
    out = {}
    if isinstance(ans, dict):
        for k, v in ans.items():
            if any(t.id == int(k) for t in targets):
                out[int(k)] = int(v)
    if sum(out.values()) != total:
        out = {targets[0].id: total}
    return out


def _choose_destination(game: "Game", player: int, units: list[GameObject], label: str) -> Gen:
    opts = [{"id": BASE, "name": "Base"}] + [{"id": b.id, "name": b.name} for b in game.battlefields
                                             if any(u.location != b.id for u in units)]
    ans = yield from game.ask(player, Prompt("choose", player, f"{label}: move where?", options=opts, min=1, max=1,
                                             context={"choice": "location"}))
    dest = ans[0] if isinstance(ans, list) else ans
    return dest if any(o["id"] == dest for o in opts) else None


def _discard(game: "Game", p, n: int) -> Gen:
    if not p.hand:
        return
    if p.is_ai:
        ans = yield from game.ask(p.idx, Prompt("choose", p.idx, f"Discard {n}", options=[o.view() for o in p.hand],
                                                min=min(n, len(p.hand)), max=min(n, len(p.hand)),
                                                context={"choice": "discard"}))
        ids = [int(i) for i in ans]
        picks = [o for o in p.hand if o.id in ids][:n] or p.hand[:n]
    else:
        yield from game.ask(p.idx, Prompt("manual_effect", p.idx, f"Discard {n} card(s) from your hand.",
                                          context={"text": f"discard {n}"}))
        picks = [o for o in p.hand if not o.known][:n] or p.hand[:n]
    for o in picks:
        p.hand.remove(o)
        game._to_trash(o)
    game.log(f"{p.name} discards {len(picks)}.", kind="discard", player=p.idx)
