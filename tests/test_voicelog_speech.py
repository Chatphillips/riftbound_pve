"""The voice log (what was heard, what happened) and the natural-speech text clean-up."""
import httpx

from riftbound.physical import speech
from riftbound.physical.voicelog import VoiceLog


def test_voicelog_records_notes_and_summarises(tmp_path):
    log = VoiceLog(tmp_path / "voice_log.jsonl")
    a = log.record(game="g1", source="browser", heard="equip sword to lee sin", normalised="equip sword to lee sin",
                   plan="answer", action="equip", applied=True, errors=[])
    b = log.record(game="g1", source="openai", heard="attach the blade", normalised="attach the blade",
                   plan="none", applied=False, errors=[])
    log.record(game="g2", source="typed", heard="play poro", normalised="play poro", plan="answer",
               applied=False, errors=["cannot pay"])
    log.note(b["id"], meant="equip B.F. Sword to Lee Sin", ok=False)
    rows = log.entries()
    assert [r["heard"] for r in rows] == ["play poro", "attach the blade", "equip sword to lee sin"]
    assert [r["result"] for r in rows] == ["refused", "unknown", "applied"]
    assert rows[1]["meant"] == "equip B.F. Sword to Lee Sin" and rows[1]["ok"] is False
    assert [r["heard"] for r in log.entries(game="g1", only_problems=True)] == ["attach the blade"]
    s = log.summary()
    assert s["total"] == 3 and s["by_result"] == {"refused": 1, "unknown": 1, "applied": 1}
    assert ("blade", 1) in s["problem_words"] and "sword" not in dict(s["problem_words"])
    assert s["corrections"] == [{"heard": "attach the blade", "meant": "equip B.F. Sword to Lee Sin"}]
    # a fresh instance reads the file back, notes included
    again = VoiceLog(tmp_path / "voice_log.jsonl")
    assert again.entries()[1]["meant"] == "equip B.F. Sword to Lee Sin"
    assert a["id"] != b["id"]
    again.clear()
    assert again.entries() == [] and not (tmp_path / "voice_log.jsonl").exists()


def test_humanize_reads_like_speech():
    h = speech.humanize
    assert h("You draws 2 cards.") == "You draw 2 cards."
    assert h("You holds Monastery of Hirana") == "You hold Monastery of Hirana."
    assert h("AI pays for Equip B.F. Sword: 1 [Y].") == "AI pays for Equip B.F. Sword: 1 order power."
    assert h("[Reaction] [E]: Add [1].") == "Reaction exhaust: Add 1 energy."
    assert h("Ready runes: 3/5") == "Ready runes: 3 of 5."
    assert h("You plays Stalwart Poro (AI)") == "You play Stalwart Poro."
    assert h("") == ""


def test_synthesize_posts_text_and_caches(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("RIFTBOUND_TTS_VOICE", "coral")
    speech._cache.clear()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json
        body = json.loads(request.content)
        calls.append(body)
        assert request.headers["authorization"] == "Bearer sk-test"
        return httpx.Response(200, content=b"ID3fake-mp3", headers={"content-type": "audio/mpeg"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert speech.synthesize("You draws 2 cards.", client=client) == b"ID3fake-mp3"
    assert calls[0]["input"] == "You draw 2 cards." and calls[0]["voice"] == "coral"
    assert calls[0]["model"] == "gpt-4o-mini-tts" and "announcer" in calls[0]["instructions"]
    assert speech.synthesize("You draws 2 cards.", client=client) == b"ID3fake-mp3"
    assert len(calls) == 1                      # second time came from the cache
    assert speech.available()
    monkeypatch.setenv("RIFTBOUND_TTS", "0")
    assert not speech.available()


def test_synthesize_reports_service_errors(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    speech._cache.clear()
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(401, json={"error": {"message": "bad key"}})))
    try:
        speech.synthesize("Hello there.", client=client)
    except speech.SpeechError as exc:
        assert "401" in str(exc) and "bad key" in str(exc)
    else:
        raise AssertionError("expected SpeechError")


def test_speak_and_voicelog_routes(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from riftbound.web import app as webapp
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(webapp.tts, "synthesize", lambda text: b"MP3" + text.encode())
    monkeypatch.setattr(webapp, "VOICELOG", VoiceLog(tmp_path / "log.jsonl"))
    c = TestClient(webapp.app)
    r = c.post("/api/speak", json={"text": "Your turn."})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg" and r.content == b"MP3Your turn."
    info = c.get("/api/stt").json()
    assert info["tts"] is True and info["tts_voice"] == "ash"
    # a typed command is logged with its outcome
    from pathlib import Path
    text = (Path(__file__).parent / "leesin_riftboundgg.txt").read_text()
    g = c.post("/api/games", json={"deck_text": text, "ai_preset": "ember_legion", "seed": 3, "human_first": True}).json()
    c.post(f"/api/games/{g['id']}/voice", json={"text": "flibber the wobble", "source": "browser"})
    out = c.post(f"/api/games/{g['id']}/voice", json={"text": "keep"}).json()
    assert out["applied"] and out["log_id"]
    data = c.get("/api/voicelog", params={"game": g["id"]}).json()
    assert [e["heard"] for e in data["entries"]] == ["keep", "flibber the wobble"]
    assert data["entries"][1]["result"] == "unknown" and data["entries"][1]["source"] == "browser"
    assert data["entries"][0]["prompt"] == "mulligan" and data["summary"]["by_result"]["unknown"] == 1
    assert c.post("/api/voicelog/note", json={"id": data["entries"][1]["id"], "meant": "keep my hand"}).status_code == 200
    assert c.get("/api/voicelog", params={"problems": "true"}).json()["entries"][0]["meant"] == "keep my hand"
    dl = c.get("/api/voicelog/download")
    assert dl.status_code == 200 and dl.text.count("\n") == 3
    assert c.delete("/api/voicelog").json() == {"ok": True}
    assert c.get("/api/voicelog").json()["entries"] == []
