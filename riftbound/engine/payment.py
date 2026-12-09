"""Costs and rune payments (CR 160-168, 201-206, 356-357).

A Basic Rune can be exhausted for 1 Energy ([E]: Add [1]) or recycled for one
Power of its domain (Recycle this: Add [C]). Recycling does not need the rune
to be ready, so Power can come from exhausted runes; Energy only from ready
ones. The solver below picks the cheapest way to pay: power from exhausted
runes first (they were spent already), then from ready runes with the right
domain, energy from the remaining ready runes, and it always prefers using
what is already in the Rune Pool.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from ..cards.schema import ANY_POWER
from .objects import GameObject, Player, RunePool


@dataclass
class PaymentPlan:
    exhaust: list[GameObject] = field(default_factory=list)   # runes exhausted for energy
    recycle: list[GameObject] = field(default_factory=list)   # runes recycled for power
    pool_energy: int = 0
    pool_power: list[str] = field(default_factory=list)

    def describe(self) -> str:
        parts = []
        if self.pool_energy or self.pool_power:
            parts.append(f"from pool: {self.pool_energy} energy, {len(self.pool_power)} power")
        if self.exhaust:
            parts.append(f"exhaust {len(self.exhaust)} rune(s)")
        if self.recycle:
            doms = ", ".join(r.card.domains[0].value if r.card.domains else "?" for r in self.recycle)
            parts.append(f"recycle {len(self.recycle)} rune(s) ({doms})")
        return "; ".join(parts) or "free"

    def view(self) -> dict:
        return {"exhaust": [r.id for r in self.exhaust], "recycle": [r.id for r in self.recycle],
                "pool_energy": self.pool_energy, "pool_power": self.pool_power,
                "text": self.describe()}


def _rune_domain(r: GameObject) -> str:
    return r.card.domains[0].value if r.card.domains else ANY_POWER


def plan_payment(player: Player, energy: int, power: list[str]) -> Optional[PaymentPlan]:
    """Return a plan that pays ``energy`` + ``power`` or None if impossible."""
    plan = PaymentPlan()
    pool = RunePool(player.pool.energy, dict(player.pool.power))

    # 1. Use pool energy first.
    use_e = min(pool.energy, energy)
    plan.pool_energy = use_e
    energy -= use_e

    # 2. Power: pool first (specific needs before [A] needs).
    needs = sorted(power, key=lambda p: p == ANY_POWER)
    remaining_needs: list[str] = []
    for n in needs:
        if n != ANY_POWER and pool.power.get(n, 0) > 0:
            pool.power[n] -= 1
            plan.pool_power.append(n)
        else:
            remaining_needs.append(n)
    needs2: list[str] = []
    for n in remaining_needs:
        if n == ANY_POWER:
            dom = next((d for d, c in pool.power.items() if c > 0), None)
            if dom:
                pool.power[dom] -= 1
                plan.pool_power.append(dom)
                continue
        elif pool.power.get(ANY_POWER, 0) > 0:
            pool.power[ANY_POWER] -= 1
            plan.pool_power.append(ANY_POWER)
            continue
        needs2.append(n)

    # 3. Power from runes: exhausted runes first, matching domain first.
    runes = [r for r in player.runes if r.on_board]
    free = list(runes)

    def take(pred):
        for r in sorted(free, key=lambda r: (not r.exhausted,)):   # exhausted first
            if pred(r):
                free.remove(r)
                return r
        return None

    for n in sorted(needs2, key=lambda p: p == ANY_POWER):
        if n == ANY_POWER:
            r = take(lambda r: True)
        else:
            r = take(lambda r: _rune_domain(r) == n)
        if r is None:
            return None
        plan.recycle.append(r)

    # 4. Energy from ready runes.
    ready = [r for r in free if not r.exhausted]
    if len(ready) < energy:
        return None
    plan.exhaust = ready[:energy]
    return plan


def can_afford(player: Player, energy: int, power: list[str]) -> bool:
    return player.honor_mode or plan_payment(player, energy, power) is not None


def apply_payment(player: Player, plan: PaymentPlan) -> None:
    """Execute a plan: spend pool, exhaust and recycle runes."""
    player.pool.energy -= plan.pool_energy
    for dom in plan.pool_power:
        player.pool.power[dom] -= 1
        if player.pool.power[dom] <= 0:
            del player.pool.power[dom]
    for r in plan.exhaust:
        r.exhausted = True
    for r in plan.recycle:
        recycle_rune(player, r)


def recycle_rune(player: Player, r: GameObject) -> None:
    """CR 417.1.b – runes recycle to the bottom of the Rune Deck."""
    if r in player.runes:
        player.runes.remove(r)
    r.exhausted = False
    from .objects import Zone
    r.zone = Zone.RUNE_DECK
    player.rune_deck.append(r)


def max_energy_available(player: Player) -> int:
    return player.pool.energy + sum(1 for r in player.runes if not r.exhausted)
