"""Speech-to-text helpers: phonetic card matching, the OpenAI transcription
client (against a fake server), and the /transcribe route."""
import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from riftbound.cards.database import phonetic
from riftbound.physical import transcribe as stt


def test_phonetic_matching_lands_misheard_names(db):
    deck = [db.get(i) for i in ("OGN-055", "OGN-052", "OGN-065", "OGN-125", "OGN-053", "OGN-137", "OGN-060")]
    cases = {
        "wheeled her of water": "Wielder of Water",
        "stall wart pour oh": "Stalwart Poro",
        "wise and elder": "Wizened Elder",
        "bill water bully": "Bilgewater Bully",
        "stand you knighted": "Stand United",
        "storm claw you're sign": "Stormclaw Ursine",
        "mask of four sight": "Mask of Foresight",
    }
    for heard, want in cases.items():
        hits = db.search(heard, limit=1, candidates=deck, score_cutoff=50)
        assert hits and hits[0][0].name == want, (heard, hits)
    assert phonetic("wielder of water") == phonetic("wheelder of water")


def test_build_prompt_keeps_card_names_for_whisper(monkeypatch):
    monkeypatch.setenv("RIFTBOUND_STT_MODEL", "whisper-1")
    names = [f"Card Number {i}" for i in range(200)]
    p = stt.build_prompt(names, extra=stt.GAME_WORDS)
    assert len(p) <= 800 and p.endswith("Card Number 199.")
    monkeypatch.setenv("RIFTBOUND_STT_MODEL", "gpt-4o-mini-transcribe")
    p = stt.build_prompt(["Stalwart Poro", "Stalwart Poro", "Charm"], extra=["play"])
    assert p == "Riftbound card game commands. Card names: play, Stalwart Poro, Charm."


def test_transcribe_posts_prompt_and_reads_text(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        body = request.content
        seen["has_prompt"] = b"Stalwart Poro" in body
        seen["has_file"] = b'filename="clip.webm"' in body
        return httpx.Response(200, json={"text": " play stalwart poro "})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    text = stt.transcribe(b"x" * 2000, "clip.webm", prompt=stt.build_prompt(["Stalwart Poro"]), client=client)
    assert text == "play stalwart poro"
    assert seen == {"auth": "Bearer sk-test", "has_prompt": True, "has_file": True}

    def bad(request):
        return httpx.Response(401, json={"error": {"message": "bad key"}})
    with pytest.raises(stt.TranscriptionError, match="401: bad key"):
        stt.transcribe(b"x" * 2000, "clip.webm", client=httpx.Client(transport=httpx.MockTransport(bad)))


def test_transcribe_route_runs_the_command(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("RIFTBOUND_VAR_DIR", str(tmp_path))
    from riftbound.web import app as webapp
    monkeypatch.setattr(stt, "transcribe", lambda audio, fn, prompt: "make a ready recruit token")
    c = TestClient(webapp.app)
    assert c.get("/api/stt").json()["available"] is True
    deck_text = open("tests/leesin_riftboundgg.txt").read()
    st = c.post("/api/games", json={"deck_text": deck_text, "ai_preset": "ember_legion", "seed": 2, "human_first": True}).json()
    gid = st["id"]
    c.post(f"/api/games/{gid}/answer", json={"prompt_id": st["pending"]["id"], "answer": 0})
    r = c.post(f"/api/games/{gid}/transcribe", files={"file": ("clip.webm", b"z" * 3000, "audio/webm")},
               data={"run": "true", "execute": "true"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["text"] == "make a ready recruit token"
    assert out["applied"] is True and "Recruit" in out["say"]
    assert any(o["name"] == "Recruit" for o in out["state"]["board"])
    # several browser guesses, one per line: the first one the game understands wins
    r = c.post(f"/api/games/{gid}/voice", json={"text": "flibber the wobble\nscore"}).json()
    assert r["plan"]["kind"] == "ui" and r["heard"] == "score"


def test_stt_route_unavailable_without_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    from riftbound.web import app as webapp
    c = TestClient(webapp.app)
    assert c.get("/api/stt").json() == {"available": False, "model": None, "tts": False, "tts_model": None, "tts_voice": None}
