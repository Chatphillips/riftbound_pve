#!/usr/bin/env python3
"""Build ``data/cards.json`` (the real Riftbound card database).

The app ships without real card data because the card list is not published
by Riot as a file. You run this script once (and again after each new set):

    # 1. From the JSON a community card database serves, e.g. the one
    #    behind riftbound.gg (its web app loads it from
    #    https://api.dotgg.gg/cgfw/getcards?game=riftbound&mode=indexed):
    python scripts/fetch_cards.py --url "https://api.dotgg.gg/cgfw/getcards?game=riftbound&mode=indexed"

    # 2. Or from a file you downloaded/exported yourself (JSON list, JSON
    #    {"names": [...], "data": [[...]]} indexed form, or CSV with a header row):
    python scripts/fetch_cards.py --file my_cards.json

    # Look at the first raw record to check the field mapping:
    python scripts/fetch_cards.py --file my_cards.json --inspect

    # Optionally download card images for the camera matcher:
    python scripts/fetch_cards.py --file my_cards.json --images

Please respect the terms of whatever source you use; this is for personal,
non-commercial play. The normaliser below is tolerant about field names so
other exports (spreadsheets, other sites) usually work with no changes. If a
field is missing you will see it in the summary printed at the end.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from riftbound.cards.database import card_from_json  # noqa: E402
from riftbound.cards.parser import clean_symbols  # noqa: E402
from riftbound.cards.schema import Domain  # noqa: E402

BASIC_RUNE_TEXT = "[Reaction] [E]: Add [1].\n[Reaction] Recycle this: Add [C]."

OUT = ROOT / "data" / "cards.json"
IMG_DIR = ROOT / "data" / "images"

# Field aliases: our name -> candidate source names (first hit wins).
ALIASES = {
    "id": ["id", "cardId", "card_id", "code", "number_full", "collector_id"],
    "name": ["name", "title", "cardName"],
    "type": ["type", "cardtype", "cardType", "card_type"],
    "supertypes": ["supertype", "supertypes", "superType"],
    "tags": ["tags", "tag", "subtypes", "traits"],
    "domains": ["domains", "domain", "color", "colors", "colour"],
    "energy": ["energy", "cost", "energyCost", "energy_cost"],
    "power": ["power", "powerCost", "power_cost", "runeCost", "pips"],
    "might": ["might", "attack", "strength"],
    "might_bonus": ["mightBonus", "might_bonus", "bonus"],
    "text": ["text", "effect", "rules", "rulesText", "rules_text", "description", "ability"],
    "effect_text": ["effectText", "effect_text", "equipText"],
    "rarity": ["rarity"],
    "set": ["set", "setId", "set_id", "setCode", "set_code"],
    "number": ["number", "collectorNumber", "collector_number", "num"],
    "image": ["image", "img", "imageUrl", "image_url"],
    "keywords": ["keywords"],
}

DOMAIN_WORDS = {d.value: d.value for d in Domain}
DOMAIN_WORDS.update({"red": "fury", "green": "calm", "blue": "mind", "orange": "body",
                     "purple": "chaos", "yellow": "order", "r": "fury", "g": "calm", "b": "mind",
                     "o": "body", "p": "chaos", "y": "order", "colorless": None, "none": None})


def pick(rec: dict, key: str):
    for alias in ALIASES[key]:
        for k in rec:
            if k.lower() == alias.lower():
                return rec[k]
    return None


def as_list(v) -> list:
    if v is None or v == "":
        return []
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        try:
            j = json.loads(v)
            if isinstance(j, list):
                return j
        except Exception:
            pass
        return [p.strip() for p in re.split(r"[;,/|]", v) if p.strip()]
    return [v]


def normalise_domains(v) -> list[str]:
    out = []
    for d in as_list(v):
        w = DOMAIN_WORDS.get(str(d).strip().lower())
        if w and w not in out:
            out.append(w)
    return out


def normalise_power(v, domains: list[str]) -> list[str]:
    """Power cost may be an int (count of pips in the card's own domain), a
    string like "RR" / "[R][R]" / "chaos,chaos", or a list."""
    if v is None or v == "":
        return []
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.strip().isdigit()):
        n = int(v)
        if not domains:
            return []                      # colorless cards cost only energy
        # Every card with a domain shows at least one power pip; the community
        # API records some one-pip cards as 0 (verified against card images).
        n = max(1, n)
        dom = domains[0] if len(domains) == 1 else "own"   # "own" = any of the card's domains
        return [dom] * n
    out = []
    for p in as_list(v) if not isinstance(v, str) or "," in v else re.findall(r"[A-Za-z]+", v):
        w = DOMAIN_WORDS.get(str(p).strip().lower())
        if w:
            out.append(w)
        elif str(p).strip().lower() in ("a", "any", "rainbow"):
            out.append("any")
    return out


def normalise_type(v, supertypes: list[str]) -> str:
    t = str(v or "").strip().lower()
    if "legend" in t:
        return "legend"
    if "battlefield" in t:
        return "battlefield"
    if "rune" in t:
        return "rune"
    if "gear" in t or "equip" in t:
        return "gear"
    if "spell" in t:
        return "spell"
    return "unit"


def _int(v):
    try:
        return int(str(v).strip()) if v not in (None, "", "-") else None
    except ValueError:
        return None


def normalise(rec: dict) -> dict | None:
    name = pick(rec, "name")
    cid = pick(rec, "id")
    if not name or not cid:
        return None
    supertypes = [str(s).lower() for s in as_list(pick(rec, "supertypes"))]
    domains = normalise_domains(pick(rec, "domains"))
    raw_type = pick(rec, "type")
    if isinstance(raw_type, list):
        raw_type = raw_type[0] if raw_type else None
    if not raw_type:
        return None  # token sheets, trackers, promos without a card type
    typ = normalise_type(raw_type, supertypes)
    if "token" in supertypes or str(raw_type).lower() == "token":
        return None  # tokens come from the seed file
    energy = pick(rec, "energy")
    try:
        energy = int(str(energy).strip() or 0) if energy not in (None, "") else 0
    except ValueError:
        energy = 0
    might = pick(rec, "might")
    try:
        might = int(might) if might not in (None, "", "-") else None
    except (TypeError, ValueError):
        might = None
    text = clean_symbols(str(pick(rec, "text") or "")).strip()
    if typ == "rune" and not text:
        text = BASIC_RUNE_TEXT
    kws = as_list(pick(rec, "keywords"))
    # Some sources list keywords separately from the text; put them back in.
    for kw in kws:
        kw = str(kw).strip()
        if kw and f"[{kw}" not in text and kw.lower() not in text.lower():
            text = f"[{kw}]\n{text}"
    set_code = str(pick(rec, "set") or str(cid).split("-")[0]).upper()
    number = str(pick(rec, "number") or "-".join(str(cid).split("-")[1:]))
    return {
        "id": str(cid).upper(),
        "name": str(name).replace(" - ", ", ").strip(),
        "type": typ,
        "supertypes": [s for s in supertypes if s in ("champion", "signature")],
        "tags": [str(t) for t in as_list(pick(rec, "tags"))],
        "domains": domains,
        "energy": energy,
        "power": normalise_power(pick(rec, "power"), domains),
        "might": might,
        "might_bonus": _int(pick(rec, "might_bonus")),
        "text": text,
        "effect_text": str(pick(rec, "effect_text") or ""),
        "rarity": str(pick(rec, "rarity") or "").lower(),
        "set": set_code,
        "number": number,
        "image": str(pick(rec, "image") or ""),
    }


def load_records(path: Path | None, url: str | None) -> list[dict]:
    if url:
        import httpx
        r = httpx.get(url, timeout=60, follow_redirects=True,
                      headers={"User-Agent": "riftbound-pve card importer"})
        r.raise_for_status()
        text = r.text
    else:
        text = Path(path).read_text(encoding="utf-8")
    if text.lstrip().startswith(("{", "[")):
        payload = json.loads(text)
        if isinstance(payload, dict) and "names" in payload and "data" in payload:
            # indexed form: {"names": [...columns...], "data": [[...], ...]}
            return [dict(zip(payload["names"], row)) for row in payload["data"]]
        if isinstance(payload, dict):
            for k in ("cards", "data", "results", "items"):
                if isinstance(payload.get(k), list):
                    return payload[k]
            return [payload]
        return payload
    return list(csv.DictReader(text.splitlines()))


def download_images(cards: list[dict]) -> None:
    import httpx
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        for c in cards:
            if not c.get("image"):
                continue
            dest = IMG_DIR / f"{c['id']}{Path(c['image'].split('?')[0]).suffix or '.webp'}"
            if dest.exists():
                continue
            try:
                r = client.get(c["image"])
                r.raise_for_status()
                dest.write_bytes(r.content)
            except Exception as exc:  # noqa: BLE001
                print(f"  image failed {c['id']}: {exc}")
    print(f"images in {IMG_DIR}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--url", help="HTTP(S) URL returning JSON card data")
    src.add_argument("--file", help="local JSON or CSV file")
    ap.add_argument("--inspect", action="store_true", help="print the first raw record and exit")
    ap.add_argument("--images", action="store_true", help="also download card images to data/images/")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    records = load_records(Path(args.file) if args.file else None, args.url)
    if args.inspect:
        print(json.dumps(records[0], indent=2, ensure_ascii=False))
        print(f"\n{len(records)} records; fields: {sorted(records[0].keys())}")
        return 0

    cards, skipped = [], 0
    for rec in records:
        n = normalise(rec)
        if n is None:
            skipped += 1
            continue
        cards.append(n)

    # Parse every card so we can report how many the AI can use.
    parsed = [card_from_json(c) for c in cards]
    manual = [c for c in parsed if not c.ai_playable]
    Path(args.out).write_text(json.dumps({"schema_version": 1, "source": args.url or args.file,
                                          "cards": cards}, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"wrote {len(cards)} cards to {args.out} ({skipped} records skipped)")
    print(f"fully understood by the engine: {len(parsed) - len(manual)}; need manual resolution: {len(manual)}")
    missing_cost = sum(1 for c in cards if c['type'] in ('unit', 'spell', 'gear') and c['energy'] == 0 and not c['power'])
    if missing_cost > len(cards) * 0.3:
        print("WARNING: many cards have no cost; check the 'energy'/'power' field mapping with --inspect")
    if args.images:
        download_images(cards)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
