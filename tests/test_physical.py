from riftbound.physical.decktext import parse_deck_text
from riftbound.physical.recognizer import Recognizer


def test_recognizer_number_and_fuzzy(db):
    r = Recognizer(db, ["TEST-002", "TEST-004", "TEST-012"])
    assert r.recognize("4")[0].card.name == "Cinder Brawler"
    assert r.recognize("cindr brawler")[0].card.name == "Cinder Brawler"
    assert r.recognize("TEST-012")[0].how == "exact"


def test_recognizer_ocr_blob(db):
    r = Recognizer(db, ["TEST-002", "TEST-004", "TEST-012"])
    m = r.recognize("SEAR1NG B0LT\nReaction\nDeal 3 damage\n012/060")
    assert m and m[0].card.name == "Searing Bolt"


def test_deck_text(db):
    deck, problems = parse_deck_text("Legend: Pyra, the Ember Legend\nChampion: Pyra, Flamebrand x2\n3 Cinder Brawler\nRunes: 12 Fury\nBattlefield: Old Quarry", db)
    assert problems == []
    assert deck.legend_id == "TEST-001" and deck.champion_id == "TEST-002"
    assert deck.main == {"TEST-002": 1, "TEST-004": 3}
    assert deck.runes == {"RUNE-FURY": 12} and deck.battlefield_ids == ["TEST-052"]


def test_api_roundtrip(db, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from riftbound.physical import storage
    monkeypatch.setattr(storage, "DECK_DIR", tmp_path / "decks")
    from riftbound.web.app import app
    c = TestClient(app)
    assert c.get("/api/health").json()["ok"]
    text = "Legend: Pyra, the Ember Legend\nChampion: Pyra, Flamebrand x3\n3 Cinder Brawler\n3 Ember Recruit\nRunes: 12 Fury\nBattlefield: Old Quarry\nBattlefield: Beacon Hill\nBattlefield: Training Grounds"
    r = c.post("/api/decks", json={"text": text, "name": "T"}).json()
    assert r["slug"] == "t"
    st = c.post("/api/games", json={"deck_slug": "t", "ai_preset": "tidecaller", "seed": 1, "human_first": True}).json()
    assert st["pending"]["kind"] == "mulligan"
    st = c.post(f"/api/games/{st['id']}/answer", json={"prompt_id": st["pending"]["id"], "answer": 0}).json()
    assert st["pending"]["kind"] == "main_action"
    m = c.post(f"/api/games/{st['id']}/recognize", json={"text": "cinder"}).json()["matches"]
    assert m[0]["card"]["name"] == "Cinder Brawler"
    st = c.post(f"/api/games/{st['id']}/manual", json={"action": "draw", "amount": 2}).json()
    assert st["players"][0]["hand_size"] == 7


def test_riftboundgg_export_format(db):
    """The riftbound.gg export: '<count> <name> (<id>)' lines, no labels, champion inside the 40."""
    from pathlib import Path
    from riftbound.engine.decks import validate_deck
    text = (Path(__file__).parent / "leesin_riftboundgg.txt").read_text()
    deck, problems = parse_deck_text(text, db, "Lee Sin")
    assert problems == []
    assert deck.legend_id == "OGN-257"
    assert deck.champion_id == "OGN-151"            # the Lee Sin listed once
    assert deck.main_count() == 39                  # 40 listed, one copy in the champion zone
    assert deck.main["OGN-078"] == 2 and "OGN-151" not in deck.main
    assert deck.runes == {"OGN-042": 6, "OGN-126": 6}
    assert deck.battlefield_ids == ["OGN-289", "OGN-282", "OGN-280"]
    assert validate_deck(deck, db, strict=True) == []


def test_resolve_accepts_riftboundgg_style_ids(db):
    assert db.resolve("(OGN-128)").id == "OGN-128"
    assert db.resolve("Lee Sin - Centered (OGN-151)").id == "OGN-151"
    assert db.resolve("ogn-128").id == "OGN-128"
    assert db.resolve("Lee Sin, Centered").id == "OGN-151"
    assert db.resolve("not a card at all") is None
