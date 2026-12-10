"""FastAPI server: JSON API for the game plus the static single-page UI.

Run locally:  uvicorn riftbound.web.app:app --reload
Railway runs the same command with $PORT (see Dockerfile).

Games live in memory (a Python generator cannot be serialised), so a server
restart ends games in progress. Registered decks are saved to disk.
"""
from __future__ import annotations

import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..ai.decks import PRESETS, list_presets, preset
from ..ai.opponent import AIController
from ..cards.database import get_db, reload_db
from ..engine.decks import DeckList, validate_deck
from ..engine.game import Game, IllegalAction
from ..physical import storage
from ..physical.decktext import parse_deck_text
from ..physical.recognizer import Recognizer
from ..physical import speech as tts
from ..physical import transcribe as stt
from ..physical.voice import Plan, VoiceInterpreter, apply_plan, normalise
from ..physical.voicelog import LOG as VOICELOG

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="Riftbound PvE", version="0.1")

GAMES: dict[str, dict[str, Any]] = {}
LOCK = threading.Lock()
MAX_GAMES = int(os.environ.get("RIFTBOUND_MAX_GAMES", "50"))


def _build_id() -> str:
    """Short stamp that changes with every deploy, used to cache-bust app.js/style.css
    and shown in the page so you can tell which version a browser is running."""
    import hashlib
    sha = os.environ.get("RAILWAY_GIT_COMMIT_SHA") or os.environ.get("SOURCE_COMMIT") or ""
    h = hashlib.sha1(sha.encode())
    for name in ("app.js", "style.css", "index.html"):
        f = STATIC / name
        if f.exists():
            h.update(f.read_bytes())
    return h.hexdigest()[:8]


BUILD = _build_id()


# ----------------------------------------------------------------------------- models
class DeckIn(BaseModel):
    name: str = "My deck"
    text: str = ""                      # pasted deck list (see physical/decktext.py)
    deck: Optional[dict] = None         # or a ready DeckList JSON


class NewGame(BaseModel):
    deck_slug: Optional[str] = None     # registered physical deck
    deck_text: Optional[str] = None     # or paste it right here
    deck_name: str = "My deck"
    ai_preset: str = "ember_legion"
    difficulty: str = "normal"          # easy | normal | hard
    honor_mode: bool = False            # don't enforce rune payments for the human
    seed: Optional[int] = None
    human_first: Optional[bool] = None  # None = coin flip
    player_name: str = "You"


class Answer(BaseModel):
    prompt_id: int
    answer: Any = None


class Manual(BaseModel):
    action: str
    object: Optional[int] = None
    amount: Optional[int] = 1
    to: Optional[str] = None
    duration: Optional[str] = "turn"
    player: Optional[int] = None
    name: Optional[str] = None
    energy: Optional[int] = 0
    power: Optional[list[str]] = None
    exhausted: Optional[bool] = False
    ready: Optional[bool] = False
    to_object: Optional[int] = None
    keyword: Optional[str] = None       # action "keyword": tank, shield, ...
    battlefield: Optional[str] = None   # action "control"
    count: Optional[int] = None         # action "ready_rune": how many (default all)


class VoiceIn(BaseModel):
    text: str
    execute: bool = True       # apply the plan unless it asks for confirmation
    force: bool = False        # apply even plans that ask for confirmation
    source: str = "typed"      # "browser" (Web Speech), "openai" (server transcription) or "typed"


class SpeakIn(BaseModel):
    text: str


class VoiceNoteIn(BaseModel):
    id: str
    meant: str = ""            # what the player actually said / wanted
    ok: Optional[bool] = None  # True = understood correctly, False = wrong


class VoicePlanIn(BaseModel):
    plan: dict


class RecognizeIn(BaseModel):
    text: str
    limit: int = 5


# ----------------------------------------------------------------------------- helpers
def _game(gid: str) -> dict[str, Any]:
    g = GAMES.get(gid)
    if g is None:
        raise HTTPException(404, "game not found (server restarted?)")
    g["touched"] = time.time()
    return g


def _state(entry: dict[str, Any]) -> dict:
    game: Game = entry["game"]
    st = game.state_view(for_player=entry["human"])
    st["id"] = entry["id"]
    st["human"] = entry["human"]
    st["ai"] = 1 - entry["human"]
    return st


def _gc() -> None:
    if len(GAMES) <= MAX_GAMES:
        return
    for gid, e in sorted(GAMES.items(), key=lambda kv: kv[1]["touched"])[: len(GAMES) - MAX_GAMES]:
        GAMES.pop(gid, None)


def _human_deck(body: NewGame) -> DeckList:
    db = get_db()
    if body.deck_slug:
        d = storage.load_deck(body.deck_slug)
        if d is None:
            raise HTTPException(404, f"deck {body.deck_slug} not found")
        return d
    if body.deck_text:
        d, problems = parse_deck_text(body.deck_text, db, body.deck_name)
        problems += validate_deck(d, db, strict=False)
        if problems:
            raise HTTPException(400, {"problems": problems})
        return d
    raise HTTPException(400, "give deck_slug or deck_text")


# ----------------------------------------------------------------------------- routes: misc
@app.get("/api/health")
def health() -> dict:
    db = get_db()
    return {"ok": True, "cards": len(db.cards), "games": len(GAMES), "build": BUILD}


@app.get("/api/cards")
def cards(q: str = "", limit: int = 12) -> dict:
    db = get_db()
    if not q:
        return {"cards": [c.view() for c in list(db.cards.values())[:limit]], "total": len(db.cards)}
    hits = Recognizer(db).recognize(q, limit=limit)
    return {"cards": [m.card.view() | {"score": m.score, "how": m.how} for m in hits], "total": len(db.cards)}


@app.get("/api/cards/{card_id}")
def card(card_id: str) -> dict:
    c = get_db().get(card_id)
    if c is None:
        raise HTTPException(404, "no such card")
    return c.view() | {"abilities": [a.text for a in c.abilities],
                       "manual": [a.text for a in c.abilities if a.manual]}


@app.post("/api/reload")
def reload() -> dict:
    reload_db()
    from ..ai import decks as _d
    _d.reset_cache()
    return health()


@app.get("/api/presets")
def presets() -> dict:
    return {"presets": list_presets(get_db())}


# ----------------------------------------------------------------------------- routes: decks
@app.get("/api/decks")
def decks() -> dict:
    return {"decks": storage.list_decks()}


@app.post("/api/decks")
def create_deck(body: DeckIn) -> dict:
    db = get_db()
    if body.deck:
        deck = DeckList.from_json(body.deck)
        problems: list[str] = []
    else:
        deck, problems = parse_deck_text(body.text, db, body.name)
    problems += validate_deck(deck, db, strict=False)
    slug = storage.save_deck(deck) if deck.legend_id and deck.champion_id else None
    return {"slug": slug, "deck": deck.to_json(), "problems": problems,
            "cards": [db.get(c).view() for c in deck.main if db.get(c)]}


@app.get("/api/decks/{slug}")
def read_deck(slug: str) -> dict:
    d = storage.load_deck(slug)
    if d is None:
        raise HTTPException(404, "deck not found")
    db = get_db()
    return {"deck": d.to_json(), "cards": [db.get(c).view() | {"copies": n} for c, n in d.main.items() if db.get(c)]}


@app.delete("/api/decks/{slug}")
def remove_deck(slug: str) -> dict:
    return {"deleted": storage.delete_deck(slug)}


@app.post("/api/decks/preview")
def preview_deck(body: DeckIn) -> dict:
    """Parse without saving, so the UI can show problems as you type."""
    db = get_db()
    deck, problems = parse_deck_text(body.text, db, body.name)
    problems += validate_deck(deck, db, strict=False)
    return {"deck": deck.to_json(), "problems": problems,
            "cards": [db.get(c).view() | {"copies": n} for c, n in deck.main.items() if db.get(c)]}


# ----------------------------------------------------------------------------- routes: games
@app.post("/api/games")
def new_game(body: NewGame) -> dict:
    db = get_db()
    human_deck = _human_deck(body)
    try:
        ai_deck = preset(body.ai_preset, db)
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, f"bad AI preset: {exc}")
    seed = body.seed if body.seed is not None else secrets.randbelow(1 << 30)
    first = None if body.human_first is None else (0 if body.human_first else 1)
    legend = db.get(ai_deck.legend_id)
    ai_name = (legend.name.split(",")[0] if legend else ai_deck.name) + " (AI)"
    game = Game(db, [human_deck, ai_deck], ["human", "ai"], names=[body.player_name, ai_name],
                seed=seed, first_player=first, honor_mode=body.honor_mode)
    game.controllers = {1: AIController(body.difficulty, seed)}
    gid = secrets.token_urlsafe(6)
    entry = {"id": gid, "game": game, "human": 0, "touched": time.time(),
             "recognizer": Recognizer(db, list(human_deck.main) + [human_deck.champion_id])}
    with LOCK:
        GAMES[gid] = entry
        _gc()
        game.start()
    return _state(entry)


@app.get("/api/games/{gid}")
def game_state(gid: str) -> dict:
    return _state(_game(gid))


@app.get("/api/games/{gid}/events")
def game_events(gid: str, since: int = 0) -> dict:
    g = _game(gid)["game"]
    return {"events": [e for e in g.events if e["n"] >= since]}


@app.post("/api/games/{gid}/answer")
def answer(gid: str, body: Answer) -> dict:
    entry = _game(gid)
    game: Game = entry["game"]
    with LOCK:
        try:
            game.answer(body.prompt_id, body.answer)
        except IllegalAction as exc:
            raise HTTPException(400, str(exc))
    return _state(entry)


@app.post("/api/games/{gid}/manual")
def manual(gid: str, body: Manual) -> dict:
    """Hand corrections / hand-resolved card effects for the physical player."""
    entry = _game(gid)
    game: Game = entry["game"]
    with LOCK:
        try:
            game.apply_manual(game.players[entry["human"]], body.model_dump(exclude_none=True))
        except (IllegalAction, KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc))
    return _state(entry)


@app.post("/api/games/{gid}/recognize")
def recognize(gid: str, body: RecognizeIn) -> dict:
    entry = _game(gid)
    rec: Recognizer = entry["recognizer"]
    return {"matches": [m.view() for m in rec.recognize(body.text, limit=body.limit)]}


@app.post("/api/games/{gid}/voice")
def voice(gid: str, body: VoiceIn) -> dict:
    """Spoken (or typed) command -> plan; applied straight away unless it needs
    confirmation or disambiguation. Returns the plan, what to say back, and the
    new state when something was applied."""
    entry = _game(gid)
    with LOCK:
        out = _run_voice(entry, body.text, execute=body.execute, force=body.force, source=body.source)
    return out


def _run_voice(entry: dict[str, Any], text: str, execute: bool = True, force: bool = False,
               source: str = "typed", extra_log: dict | None = None) -> dict:
    """Interpret ``text`` (several alternatives may come one per line: the
    first one the game understands wins), apply it when allowed, and log what
    was heard and what came of it (see physical/voicelog.py)."""
    game: Game = entry["game"]
    vi = VoiceInterpreter(game, entry["human"], entry["recognizer"])
    alts = [a.strip() for a in (text or "").splitlines() if a.strip()] or [""]
    pend = game.pending
    plan = vi.interpret(alts[0])
    for alt in alts[1:]:
        if plan.kind != "none" or plan.choices:
            break
        cand = vi.interpret(alt)
        if cand.kind != "none" or cand.choices:
            plan = cand
    out: dict[str, Any] = {"plan": plan.view(), "say": plan.say, "heard": plan.heard, "applied": False, "errors": []}
    if plan.kind in ("answer", "manual") and execute and (force or not plan.confirm):
        try:
            res = apply_plan(game, entry["human"], entry["recognizer"], plan)
        except IllegalAction as exc:
            res = {"applied": False, "say": f"Couldn't: {exc}", "errors": [str(exc)]}
        out.update(res)
    if out["applied"] or plan.kind == "ui":
        out["state"] = _state(entry)
    action = None
    if plan.kind == "answer" and isinstance(plan.answer, dict):
        action = plan.answer.get("type")
    elif plan.kind == "manual" and plan.manual:
        action = plan.manual.get("action")
    row = VOICELOG.record(
        game=entry["id"], source=source, heard=plan.heard or alts[0], alternatives=alts[1:],
        normalised=normalise(plan.heard or alts[0]), prompt=pend.kind if pend else None,
        prompt_text=(pend.text[:160] if pend else None), plan=plan.kind, action=action, say=out.get("say", ""),
        applied=bool(out.get("applied")), errors=list(out.get("errors") or []), confirm=bool(plan.confirm),
        choices=[c["label"] for c in plan.choices], **(extra_log or {}))
    out["log_id"] = row["id"]
    return out


@app.get("/api/stt")
def stt_info() -> dict:
    """Which server-side speech services (OpenAI) are configured: ears and voice."""
    return {"available": stt.available(), "model": stt.model_name() if stt.available() else None,
            "tts": tts.available(), "tts_model": tts.model_name() if tts.available() else None,
            "tts_voice": tts.voice_name() if tts.available() else None}


@app.post("/api/speak")
async def speak(body: SpeakIn) -> Response:
    """Text -> natural speech (mp3) through OpenAI TTS; the browser plays it.
    503 when no key is configured, so the browser falls back to its own voice."""
    if not tts.available():
        raise HTTPException(503, "server-side speech is not configured (set OPENAI_API_KEY)")
    try:
        audio = await _to_thread(tts.synthesize, body.text)
    except tts.SpeechError as exc:
        raise HTTPException(502, str(exc))
    return Response(content=audio, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/voicelog")
def voicelog(limit: int = 200, game: Optional[str] = None, problems: bool = False) -> dict:
    """What was heard and what happened, newest first, plus a summary of what
    keeps going wrong. Use it to improve the vocabulary in physical/voice.py."""
    return {"entries": VOICELOG.entries(limit=limit, game=game, only_problems=problems),
            "summary": VOICELOG.summary(game=game)}


@app.get("/api/voicelog/download")
def voicelog_download() -> Response:
    text = VOICELOG.path.read_text(encoding="utf-8") if VOICELOG.path.exists() else ""
    return Response(content=text, media_type="application/x-ndjson",
                    headers={"Content-Disposition": "attachment; filename=voice_log.jsonl"})


@app.post("/api/voicelog/note")
def voicelog_note(body: VoiceNoteIn) -> dict:
    """'What I meant' for an entry that was misheard or misunderstood."""
    return VOICELOG.note(body.id, body.meant, body.ok)


@app.delete("/api/voicelog")
def voicelog_clear() -> dict:
    VOICELOG.clear()
    return {"ok": True}


def _stt_prompt(entry: dict[str, Any]) -> str:
    game: Game = entry["game"]
    rec: Recognizer = entry["recognizer"]
    names = [c.name for c in rec.deck]
    for p in game.players:
        if p.legend:
            names.append(p.legend.name)
    names += [b.name for b in game.battlefields]
    names += [o.name for o in game.board() if not o.is_rune]
    return stt.build_prompt(names, extra=stt.GAME_WORDS)


@app.post("/api/games/{gid}/transcribe")
async def transcribe_clip(gid: str, file: UploadFile = File(...), run: bool = Form(True),
                          execute: bool = Form(True)) -> dict:
    """One short audio clip from the browser -> text (biased towards this game's
    card names) -> optionally straight into the voice command handler."""
    entry = _game(gid)
    if not stt.available():
        raise HTTPException(503, "server-side speech-to-text is not configured (set OPENAI_API_KEY)")
    audio = await file.read()
    prompt = _stt_prompt(entry)
    try:
        text = await _to_thread(stt.transcribe, audio, file.filename or "clip.webm", prompt)
    except stt.TranscriptionError as exc:
        VOICELOG.record(game=entry["id"], source="openai", heard="", plan="none", applied=False,
                        errors=[f"transcription failed: {exc}"], audio_bytes=len(audio), stt_model=stt.model_name())
        raise HTTPException(502, str(exc))
    out: dict[str, Any] = {"text": text}
    if run and text:
        with LOCK:
            out.update(_run_voice(entry, text, execute=execute, source="openai",
                                  extra_log={"audio_bytes": len(audio), "stt_model": stt.model_name()}))
    elif run:
        VOICELOG.record(game=entry["id"], source="openai", heard="", plan="none", applied=False, errors=["heard nothing"],
                        audio_bytes=len(audio), stt_model=stt.model_name())
    return out


async def _to_thread(fn, *args):
    import asyncio
    return await asyncio.to_thread(fn, *args)


@app.post("/api/games/{gid}/voice/execute")
def voice_execute(gid: str, body: VoicePlanIn) -> dict:
    """Apply a plan the browser got back earlier (after a confirmation / a pick)."""
    entry = _game(gid)
    game: Game = entry["game"]
    plan = Plan.from_view(body.plan)
    with LOCK:
        try:
            res = apply_plan(game, entry["human"], entry["recognizer"], plan)
        except IllegalAction as exc:
            res = {"applied": False, "say": f"Couldn't: {exc}", "errors": [str(exc)]}
        res["state"] = _state(entry)
    VOICELOG.record(game=entry["id"], source="confirmed", heard=plan.heard, plan=plan.kind, say=res.get("say", ""),
                    applied=bool(res.get("applied")), errors=list(res.get("errors") or []))
    return res


@app.get("/api/games/{gid}/options")
def options(gid: str) -> dict:
    """Legal main-phase options for the human (also inside the pending prompt)."""
    entry = _game(gid)
    game: Game = entry["game"]
    p = game.players[entry["human"]]
    return {"options": game.main_options(p) if game.turn == p.idx and game.phase == "main" else []}


# ----------------------------------------------------------------------------- static UI
@app.get("/")
def index() -> HTMLResponse:
    # Inject the build stamp into the asset URLs so a new deploy is never served
    # from a browser's cached copy of the old script.
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    html = html.replace("/static/app.js", f"/static/app.js?v={BUILD}") \
               .replace("/static/style.css", f"/static/style.css?v={BUILD}") \
               .replace("__BUILD__", BUILD)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.middleware("http")
async def _no_stale_assets(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        # Always revalidate: the ?v= stamp makes fresh copies, this stops stale ones.
        response.headers["Cache-Control"] = "no-cache"
    return response


app.mount("/static", StaticFiles(directory=STATIC), name="static")
