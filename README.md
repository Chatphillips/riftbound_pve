# Riftbound PvE

Play **Riftbound** (Riot's trading card game) with your **real, physical cards** against a
computer opponent. The app runs the rules, tracks the computer's deck, your runes, points,
battlefields and the chain, and asks you for decisions. Your hand and deck stay in your hands:
the app only counts them.

Built in Python (FastAPI) with a small, framework-free browser UI. Deploys to Railway from the
Dockerfile.

## Quick start

```bash
pip install -r requirements.txt
uvicorn riftbound.web.app:app --reload
```

Open <http://localhost:8000>, press **Load demo deck**, **Save deck**, then **Start game**.
The demo set (`data/seed_cards.json`) is a small fan-made card pool so everything works out of
the box. To play with the real cards, import the card database (next section).

Run the tests with `python -m pytest`. Watch the AI play itself with
`python scripts/selfplay.py 10`.

## Card data

`data/cards.json` holds the full card list (1,890 cards across all sets, imported from the
community card API). Re-import after a new set is released:

```bash
# from the community card API used by riftbound.gg
python scripts/fetch_cards.py --url "https://api.dotgg.gg/cgfw/getcards?game=riftbound&mode=indexed"
```

```bash
# or from a JSON / CSV export you already have
python scripts/fetch_cards.py --file my_cards.json
```

Add `--inspect` to see the raw fields of the first records if the mapping looks wrong, and
`--images` to download card images into `data/images/`. The result is written to
`data/cards.json`; commit it so Railway ships it. The script prints how many cards the rules
engine understands fully ("AI playable") and how many it can only track with your help.

Coverage today: all runes, about a quarter of units and spells, a fifth of gear and 50 legend
printings parse completely. Everything else still works for *you* (the app tracks the card and
asks you to resolve its text by hand); the AI simply never puts those cards in its deck.

### AI decks

The opponent picks from two kinds of deck:

- **Auto decks**, built at startup from the real cards: for each legend with a playable
  champion, a 40-card deck of fully-understood cards inside its domain identity, 12 runes and
  3 battlefields. Sixteen legends qualify right now (Jinx, Ahri, Darius, Teemo, Yasuo, Leona,
  Shen, Rengar, K'Sante, Jhin, ...). If a legend's own ability is not automated the AI
  ignores it, and the deck's description says so.
- **Demo decks** (`ember_legion`, `tidecaller`) from the built-in fan-made set.

## Playing with physical cards

Register your deck list once (paste it on the home screen). From then on the app only has to
tell apart the ~25 names in your deck, so every input method below is reliable:

| Method | How |
| --- | --- |
| Keypad | Type the collector number printed on the card (`30`, `030` or `OGN-030`). |
| Name | Type a few letters; fuzzy matching finds the card. |
| Voice | Press the microphone and say the card name (browser speech recognition). |
| Camera | Press the camera, point at the card name and tap the picture. Text is read in the browser (tesseract.js), then matched against your deck. |

During the game:

- **Runes**: the app channels your runes and, when you play a card, tells you which runes to
  exhaust or recycle. A ready rune can do both in one payment: exhaust it for the energy, then
  recycle that same rune for its power (CR 164.2), so a card costing 2 plus one Fury needs two
  runes, not three. Tick *Honor mode* if you'd rather pay by hand with no checking.
- **Hand and deck** are counted, never seen. Mulligan by telling the app how many cards you set
  aside. If the counts drift, fix them under *Manual corrections*.
- **Moves and combat**: tap your units, press *Move here* on a battlefield. The AI gets its
  reaction windows, then combat damage is computed and assigned by the rules (Tank first,
  Backline last, lethal in full).
- **Reactions**: whenever the AI plays a spell or a showdown gives you Focus, the app asks you
  whether you react. Play the Reaction/Action card from your hand and declare it.
- **Cards the engine can't model**: the rules text parser understands common keywords and
  effect templates. A card with text it can't parse is marked *manual*: you resolve the effect
  with real cards and the *Manual corrections* panel (damage, kill, buff, stun, draw, points…).
  The AI only plays decks whose cards it fully understands.

## Playing by voice

Voice is the main way to play; every button stays as a manual override.
Press **Listen** (or the `V` key) on the game screen and talk. The browser
only turns speech into text (Chrome, Edge and Safari have this built in);
`riftbound/physical/voice.py` does the understanding on the server, with the
board and the pending question in front of it, and the page reads the reply
back to you. Anything you can say you can also type into the box next to the
microphone.

| You say | What happens |
|---|---|
| `play stalwart poro` / `play poro to the peak` / `play poro with accelerate` | declares the card from your deck list, places it, pays |
| `cast charm on the enemy jinx` | plays the spell, then answers the target prompt with "enemy jinx" |
| `play my champion` | plays the card in your champion zone |
| `move poro and shaman to monastery` / `move everyone to base` / `attack the peak with drake` / `recall poro` | standard moves |
| `equip sword to lee sin` / `equip lee sin with the sword` / `attach mask to poro` | the Equip action (CR 818): pays the Equip cost and attaches the gear; gear without an Equip keyword is attached by hand and the reply says so |
| `play sword on lee sin` | plays the gear from your deck, then equips it to that unit in one go |
| `detach the sword` / `take the mask off poro` | gear comes off (CR 436), stays on the board |
| `activate wielder of water` | activates an ability (asks which if there are several) |
| `hide charm at the peak` / `play the facedown card` | hidden cards |
| `end turn` | asks you to confirm, then ends the turn |
| `pass`, `yes`, `no`, `keep`, `mulligan two`, `done`, `correct`, `fury and calm` | answers to the game's questions |
| `the enemy jinx`, `poro at the peak`, `first`, `second`, `all`, `none`, `2 to poro and 1 to shaman` | answers to choose / damage prompts |
| `deal 2 to poro` / `poro takes 2`, `poro has 1 damage`, `kill jinx`, `banish jinx`, `return jinx to hand`, `recycle jinx`, `stun` / `unstun poro`, `buff poro` / `spend the buff on poro`, `+1 might poro`, `poro gains tank this turn`, `heal`, `ready`, `exhaust` | board corrections, any time (the game's own words: Kill, Banish, Recycle, Stun, Buff, Attach, Detach, CR 4xx) |
| `I draw 2`, `the AI discards 1`, `channel 1`, `mill 2`, `exhaust 2 runes`, `ready my runes`, `recycle 1 rune`, `I gain 2 XP`, `the AI gains a point`, `I control the peak` / `nobody holds the peak` / `the peak is mine`, `hand size 5`, `recruit token at the peak` | zone, rune, score and battlefield corrections for either player |
| `I shuffle`, `predict`, `look at the top card` | acknowledged; nothing to track |
| `what does drake do`, `score`, `help`, `repeat`, `what happened`, `select poro` | information (nothing changes) |

Destructive or ambiguous commands come back as a question: "Ending your turn.
Yes or cancel?" or "Which Poro? 1: Poro at base, 2: Poro at the peak". Say
`yes` / `cancel`, a number, or the label. Tick **Confirm every action** to be
asked before anything is applied. With **Narrate the AI's turn** on, the page
reads out what the AI did and the question it is asking you, so a whole game
can be played without looking at the screen.

### The table and the chain

The game screen is drawn like a table: the AI's side on top (score, deck,
trash and hand piles, legend, champion zone, runes, its units), the
battlefields in the middle as landscape cards with each side's units placed
above and below them, and your side at the bottom. Every object is its card
image with overlays for might, damage, buffs, stun and exhaustion (turned
sideways); gear attached to a unit peeks out behind it. Hover (or press and
hold on a phone) anything to see the full card. Whenever something is waiting
to resolve, the **chain** panel above the table shows each item as its card
with its text, newest on top, so when the AI plays One-Two Punch you can read
what it does before you respond; the same panel keeps the last few cards
played by either side. Log lines that mention a card show it on hover too.

### The opponent speaks for itself

Narration is in the first person, as the other player at the table: "My turn.
I play One-Two Punch: deal 2 damage to a unit. Any response, or pass?",
"I move Garen to the Grove", "I take control of Targon's Peak", "You win,
well played." The rewrite happens in the browser (`voice.firstPerson`) from
the engine's neutral log lines, so the log itself still names both players.

### The voice log

Every command, spoken or typed, is appended to `var/voice_log.jsonl`
(`RIFTBOUND_VAR_DIR` moves it, e.g. onto a Railway volume): what the ears
heard (and the browser's other guesses), how it was normalised, which
question was pending, what the game understood it as, and whether it was
applied, refused or not understood. Press **📝 Voice log** in the voice bar to
review it: a summary of what keeps failing (the words that show up in failed
commands), the entries newest first, a "problems only" filter, and a column to
type what you actually meant, which is stored with the entry. Download the
file with **⬇ Download** (`GET /api/voicelog/download`) and use it to extend
the phrases in `riftbound/physical/voice.py`. `GET /api/voicelog?limit=200&
problems=true&game=<id>` serves the same data as JSON.

### A natural voice: OpenAI speech

With `OPENAI_API_KEY` set, the page's **Voice** switches to OpenAI: replies
and narration are turned into speech on the server (`POST /api/speak`, model
`gpt-4o-mini-tts`, voice `ash`; `RIFTBOUND_TTS_MODEL` / `RIFTBOUND_TTS_VOICE`
change them, `RIFTBOUND_TTS=0` turns it off) with instructions to sound like a
brisk, friendly game announcer. Before anything is spoken, by either voice,
the text is cleaned up: symbols such as `[E]` and `[Y]` become "exhaust" and
"order power", "You draws" becomes "You draw", and so on
(`riftbound/physical/speech.py`). Clips are cached, the microphone pauses
while a clip plays, and if the service fails the browser's own voice takes
over so the game never goes quiet.

### Better ears: OpenAI transcription

The browser's own recogniser is free but knows nothing about Riftbound, so
card names come out mangled. Two things help:

1. **Phonetic matching** (always on): what was heard is matched against your
   deck by sound as well as spelling, so "wheeled her of water" still finds
   Wielder of Water and "stall wart pour oh" finds Stalwart Poro. The browser's
   alternative guesses are all sent and the first one the game understands wins.
2. **OpenAI transcription** (optional): set `OPENAI_API_KEY` on the server
   (Railway → Variables) and the page switches its "Ears" to OpenAI. The
   browser records short clips and the server sends them to
   `gpt-4o-mini-transcribe` together with a prompt listing every card in your
   deck, the battlefields in play and the game's own vocabulary, which is what
   makes the model hear "Wielder of Water" as written. Use it hands-free
   (press Listen; a pause ends each clip) or hold **Hold to talk** / the space
   bar while you speak. The card picker's microphone uses it too.
   `RIFTBOUND_STT_MODEL` picks another model (`whisper-1` works; its prompt
   window is short, so the card names are trimmed). Audio only leaves your
   machine when this is configured; the browser engine stays as the fallback.
   Cost is a fraction of a cent per command.

API: `POST /api/games/{id}/voice {"text": "..."}` returns the plan, what to
say, and the new state when it was applied; `POST /api/games/{id}/voice/execute
{"plan": ...}` applies a plan that was returned for confirmation.
`POST /api/games/{id}/transcribe` (multipart `file`, optional `run`/`execute`)
transcribes a clip and, by default, runs it as a command. `GET /api/stt` says
whether server-side transcription is configured.

## Deploying on Railway

1. Push this repository to GitHub and create a Railway service from it. Railway picks up
   `railway.toml` and builds the `Dockerfile`; `/api/health` is the health check.
2. Optional: attach a volume and set `RIFTBOUND_VAR_DIR` to its mount path so registered
   decks survive redeploys (the browser also keeps a copy of your deck text).
3. Games are held in memory, so a redeploy ends games in progress.

## How it is built (for Python developers)

```
riftbound/
  cards/     schema.py (Card, Ability, Instruction), parser.py (card text -> abilities),
             database.py (load, fuzzy search)
  engine/    objects.py (zones, units, runes, prompts), payment.py (rune costs),
             decks.py, game.py (turn loop, chain, showdowns, combat, scoring), effects.py
  ai/        opponent.py (heuristic controller), decks.py (preset AI decks)
  physical/  recognizer.py (number / name / OCR text -> card), decktext.py, storage.py
  web/       app.py (FastAPI JSON API), static/ (index.html, app.js, style.css)
scripts/     fetch_cards.py (import card data), build_seed.py (demo set), selfplay.py
tests/       pytest suite
```

The engine is one Python generator (`Game._run`). Whenever a human must decide something it
`yield`s a `Prompt`; the web API stores it, the browser renders buttons for it, and the
answer is fed back with `Game.answer()`. The AI answers its prompts synchronously inside the
generator, so the browser never waits on it.

The browser code (`static/app.js`) is deliberately plain: one `api()` helper, a `state`
object, `render*()` functions that build HTML from it, and a `PROMPTS` table with one function
per prompt kind. No build step.

## Known limits

- Rules coverage follows the Core Rules (rev. 2026-10-09) for 1v1. Rare interactions
  (replacement-effect ordering, layered continuous effects, multi-player modes) are simplified.
- Cards whose text the parser can't read fall back to manual resolution.
- OCR works best on the card's name line in good light; the collector number keypad is the
  fastest fallback.
