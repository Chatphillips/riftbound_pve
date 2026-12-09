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
