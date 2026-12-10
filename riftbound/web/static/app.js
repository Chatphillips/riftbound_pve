/* Riftbound PvE front end.
 *
 * Plain JavaScript, no build step, no framework. If you know Python but not
 * front-end code, read it top to bottom:
 *
 *   1. api()            – one helper that talks JSON to the FastAPI server
 *   2. state            – the single object we keep on the client
 *   3. render*()        – functions that turn `state` into HTML
 *   4. renderPrompt()   – the heart: the server says "I need a decision of
 *                         kind X", we show matching buttons, and send the
 *                         answer back with POST /api/games/{id}/answer
 *   5. the card picker  – keypad / typing / voice / camera -> a card id
 *   6. wiring           – event listeners for the buttons in index.html
 *
 * The server does ALL rules work. The browser never decides anything about
 * the game; it only displays state and collects answers.
 */

'use strict';

// ----------------------------------------------------------------------------
// 1. talking to the server
// ----------------------------------------------------------------------------
async function api(path, method = 'GET', body = null) {
  const res = await fetch(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body === null ? null : JSON.stringify(body),
  });
  if (!res.ok) {
    let msg = res.statusText;
    try { const j = await res.json(); msg = typeof j.detail === 'string' ? j.detail : JSON.stringify(j.detail); } catch (e) { /* ignore */ }
    throw new Error(msg);
  }
  return res.json();
}

const $ = (sel) => document.querySelector(sel);
const el = (tag, attrs = {}, ...children) => {
  // tiny helper: el('button', {class: 'x', onclick: f}, 'text') -> <button>
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') n.className = v;
    else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined) n.setAttribute(k, v);
  }
  for (const c of children) n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return n;
};

// ----------------------------------------------------------------------------
// 2. client state
// ----------------------------------------------------------------------------
const state = {
  game: null,          // last state object from the server
  gameId: null,
  selected: new Set(), // object ids of units the human has tapped (for moves / manual)
  moveMode: false,
  lastEvent: 0,
  pickerResolve: null, // promise resolver while the card picker dialog is open
};

function showScreen(name) {
  for (const s of document.querySelectorAll('section')) s.hidden = s.id !== `screen-${name}`;
  if (name === 'game') $('#nav-game').disabled = false;
}

// ----------------------------------------------------------------------------
// 3. rendering the board
// ----------------------------------------------------------------------------

// Battlefield cards are landscape, but the card API stores every image in
// portrait orientation (rotated 90°). rotImg() draws such an image turned
// upright inside a w×h box; see .rot in style.css for the transform.
function rotImg(src, w, h, cls = '') {
  return el('div', { class: `rot ${cls}`, style: `width:${w}px;height:${h}px` },
    el('img', { src, alt: '', loading: 'lazy', style: `width:${h}px` }));
}
// Picks the right <img> for a card: rotated for battlefields, plain otherwise.
function cardArt(card, w, h, cls = '') {
  if (!card.image) return null;
  if (card.type === 'battlefield') return rotImg(card.image, w, h, cls);
  return el('img', { class: cls, src: card.image, alt: '', loading: 'lazy', style: `width:${w}px` });
}
function domainClass(domains) { return (domains && domains[0]) || 'any'; }

// ---- the table: every object is drawn as its card, like a real table ----
// A card on the table. `o` is a board object view (unit, gear, rune, legend...).
// Overlays carry the state: might, damage, buff, exhausted (turned sideways),
// stunned, selected. Hovering shows the full card (data-card / data-img).
function cardNode(o, opts = {}) {
  const g = state.game;
  const mine = o.controller === g.human;
  const cls = ['pcard', mine ? 'mine' : 'theirs', opts.cls || ''];
  if (o.exhausted) cls.push('exhausted');
  if (o.stunned) cls.push('stunned');
  if (o.type === 'gear') cls.push('gear');
  if (state.selected.has(o.id)) cls.push('selected');
  const n = el('div', { class: cls.join(' '), 'data-card': o.card_id, 'data-img': o.image || '', title: o.name,
    onclick: opts.onclick || (() => onUnitClick(o)) });
  // gear attached to this unit peeks out behind it
  const attached = (o.attachments || []).map(id => g.board.find(b => b.id === id)).filter(Boolean);
  attached.forEach((a, i) => n.append(el('div', { class: 'attached', style: `left:${10 + i * 10}px`, 'data-card': a.card_id, 'data-img': a.image || '', title: a.name },
    a.image ? el('img', { src: a.image, alt: '' }) : el('span', { class: 'noart' }, a.name))));
  n.append(o.image ? el('img', { src: o.image, alt: o.name, loading: 'lazy' }) : el('div', { class: 'noart' }, o.name));
  const badges = el('div', { class: 'badges' });
  if (o.type === 'unit' && o.might !== undefined) badges.append(el('span', { class: 'might' }, o.might));
  if (o.damage) badges.append(el('span', { class: 'dmg' }, `-${o.damage}`));
  if (o.buffs) badges.append(el('span', { class: 'buff' }, '★'));
  if (o.designation) badges.append(el('span', { class: 'desig' }, o.designation[0].toUpperCase()));
  n.append(badges);
  if (opts.caption !== false) n.append(el('div', { class: 'cap' }, opts.caption || o.name));
  return n;
}

// A pile: deck (face down), trash (top card up), hand (face down fan).
function pileNode(kind, count, top, label) {
  const n = el('div', { class: `pile ${kind}`, title: `${label}: ${count}` });
  if (count === 0) n.append(el('div', { class: 'slot' }, label));
  else if (kind === 'trash' && top) n.append(el('img', { src: top.image, alt: '', 'data-card': top.card_id, 'data-img': top.image || '' }));
  else n.append(el('div', { class: 'cardback' }, el('span', {}, 'RB')));
  n.append(el('span', { class: 'count' }, count), el('span', { class: 'plabel' }, label));
  if (kind === 'trash' && top) { n.dataset.card = top.card_id; n.dataset.img = top.image || ''; }
  return n;
}

function runeNode(rune) {
  const n = el('div', { class: `pcard rune ${domainClass(rune.domains)} ${rune.exhausted ? 'exhausted' : ''}`, 'data-card': rune.card_id, 'data-img': rune.image || '', title: rune.name });
  n.append(rune.image ? el('img', { src: rune.image, alt: '' }) : el('div', { class: 'noart' }, rune.name));
  return n;
}

// One player's side of the table: piles, legend + champion zone, runes, base units, score.
function sideNode(p) {
  const g = state.game;
  const mine = p.idx === g.human;
  const side = el('div', { class: `side ${mine ? 'me' : 'ai'} ${g.turn_player === p.idx ? 'active' : ''}`, id: mine ? 'my-side' : 'ai-side' });
  const score = el('div', { class: 'scorecard' },
    el('div', { class: 'pname' }, p.name),
    el('div', { class: 'pts' }, el('b', {}, p.points), el('span', {}, ` / ${g.victory_score}`)),
    el('div', { class: 'small muted' }, (p.xp ? `XP ${p.xp} · ` : '') + (g.turn_player === p.idx ? (mine ? 'your turn' : 'their turn') : '')));
  const piles = el('div', { class: 'piles' },
    pileNode('deck', p.deck_size, null, 'deck'),
    pileNode('trash', p.trash.length, p.trash[p.trash.length - 1], 'trash'),
    pileNode('hand', p.hand_size, null, 'hand'));
  const zones = el('div', { class: 'zonecards' });
  if (p.legend) zones.append(cardNode(p.legend, { caption: 'Legend', cls: 'legend', onclick: () => showCard(p.legend.card_id) }));
  if (p.champion_zone) zones.append(cardNode(p.champion_zone, { caption: 'Champion', cls: 'champ', onclick: () => showCard(p.champion_zone.card_id) }));
  const runes = el('div', { class: 'runes' });
  p.runes.forEach(r => runes.append(runeNode(r)));
  if (p.pool && (p.pool.energy || Object.keys(p.pool.power).length)) {
    runes.append(el('span', { class: 'pool' }, `pool ${p.pool.energy}E ${Object.entries(p.pool.power).map(([d, n]) => `${n}${d[0].toUpperCase()}`).join(' ')}`));
  }
  const units = el('div', { class: 'baseunits', id: mine ? 'my-base-units' : 'ai-base-units' });
  g.board.filter(o => o.controller === p.idx && o.location === 'base' && o.type !== 'rune' && !o.attached_to).forEach(o => units.append(cardNode(o)));
  if (!units.children.length) units.append(el('div', { class: 'empty muted small' }, mine ? 'Your base' : `${p.name}'s base`));
  if (mine && state.moveMode && state.selected.size) units.append(el('button', { class: 'drop', onclick: () => sendMove('base') }, 'Move to base'));
  // The AI's side reads top-down (score, piles, zones, runes, then its units next to
  // the battlefields); ours is the mirror image, units nearest the battlefields.
  if (mine) side.append(el('div', { class: 'siderow units' }, units), el('div', { class: 'siderow' }, score, piles, zones, runes));
  else side.append(el('div', { class: 'siderow' }, score, piles, zones, runes), el('div', { class: 'siderow units' }, units));
  return side;
}

function bfNode(bf) {
  const g = state.game;
  const cls = ['bfzone'];
  if (bf.controller !== null) cls.push('controlled-' + (bf.controller === g.human ? 0 : 1));
  if (bf.contested_by !== null) cls.push('contested');
  if (g.showdown && g.showdown.battlefield === bf.id) cls.push('showdown');
  // the battlefield card is stored portrait; .rot.bfcard turns it landscape (sized by CSS)
  const art = bf.image ? el('div', { class: 'rot bfcard' }, el('img', { src: bf.image, alt: '' })) : el('div', { class: 'bfcard noart' }, bf.name);
  const head = el('div', { class: 'bfhead', 'data-card': bf.card_id, 'data-img': bf.image || '', 'data-landscape': '1', onclick: () => showCard(bf.card_id) }, art,
    el('div', { class: 'bfname' }, bf.name,
      bf.controller !== null ? el('span', { class: 'holder' }, ` · held by ${bf.controller === g.human ? 'you' : g.players[bf.controller].name}`) : '',
      bf.contested_by !== null ? el('span', { class: 'holder' }, ' · contested') : '',
      bf.facedown ? el('span', { class: 'holder' }, ' · 🂠 facedown') : ''));
  const top = el('div', { class: 'bfunits theirs' });
  const bottom = el('div', { class: 'bfunits mine' });
  for (const o of g.board.filter(o => o.location === bf.id && !o.attached_to && o.type !== 'rune')) {
    (o.controller === g.human ? bottom : top).append(cardNode(o));
  }
  const z = el('div', { class: cls.join(' '), 'data-bf': bf.id }, top, head, bottom);
  if (state.moveMode && state.selected.size) z.append(el('button', { class: 'drop primary', onclick: () => sendMove(bf.id) }, 'Move here'));
  return z;
}

// The chain (the "stack"): what has been played and is waiting to resolve, newest on top,
// each shown as its card so you can read what it does. Plus the last few cards played.
function renderChain() {
  const g = state.game;
  const box = $('#chain'); box.innerHTML = '';
  const items = [...g.chain].reverse();
  if (items.length || g.showdown) {
    const head = el('div', { class: 'chainhead' }, items.length ? `On the chain (${items.length}) — resolves top down` : 'Showdown');
    if (g.showdown) {
      const bf = g.battlefields.find(b => b.id === g.showdown.battlefield);
      head.append(el('span', { class: 'muted small' }, ` · ${g.showdown.is_combat ? 'combat' : 'showdown'} at ${bf ? bf.name : '?'}${g.showdown.focus !== undefined ? `, ${g.showdown.focus === g.human ? 'you have' : g.players[g.showdown.focus].name + ' has'} focus` : ''}`));
    }
    box.append(head);
    const row = el('div', { class: 'chainrow' });
    items.forEach((c, i) => {
      const src = c.source || {};
      const who = c.controller === g.human ? 'you' : g.players[c.controller].name;
      row.append(el('div', { class: `chainitem ${c.controller === g.human ? 'mine' : 'theirs'}`, 'data-card': src.card_id || '', 'data-img': src.image || '' },
        src.image ? el('img', { src: src.image, alt: '' }) : el('div', { class: 'noart' }, src.name || c.label),
        el('div', { class: 'chaintext' },
          el('b', {}, (i === 0 ? '▶ ' : '') + (src.name || c.label)),
          el('div', { class: 'small muted' }, `${c.kind} · ${who}`),
          el('div', { class: 'small' }, src.text || ''))));
    });
    box.append(row);
  }
  // recently played: a strip of the last cards either side played, newest first
  const played = g.events.filter(e => e.kind === 'play' && e.card_id).slice(-6).reverse();
  if (played.length) {
    const strip = el('div', { class: 'recent' }, el('span', { class: 'small muted' }, 'Recently played: '));
    for (const e of played) {
      strip.append(el('span', { class: `recentcard ${e.player === g.human ? 'mine' : 'theirs'}`, 'data-card': e.card_id, 'data-img': e.card_image || '', title: e.text },
        e.card_image ? el('img', { src: e.card_image, alt: '' }) : el('span', {}, e.card_id)));
    }
    box.append(strip);
  }
  box.hidden = !box.children.length;
}

function renderBoard() {
  const g = state.game;
  const me = g.players[g.human], ai = g.players[g.ai];

  // turn / phase strip
  const sb = $('#scoreboard'); sb.innerHTML = '';
  sb.append(el('div', { class: 'turnstrip' },
    el('b', {}, `Turn ${g.turn_number}`), ` · ${g.turn_player === g.human ? 'your' : ai.name + "'s"} ${g.phase}`,
    g.showdown ? ' · showdown' : '', g.chain.length ? ` · chain ${g.chain.length}` : ''));

  renderChain();
  const table = $('#table'); table.innerHTML = '';
  table.append(sideNode(ai));
  const mid = el('div', { class: 'mid', id: 'battlefields' });
  g.battlefields.forEach(bf => mid.append(bfNode(bf)));
  table.append(mid);
  table.append(sideNode(me));

  $('#sel-name').textContent = [...state.selected].map(id => (g.board.find(o => o.id === id) || {}).name).filter(Boolean).join(', ') || 'nothing';
  $('#fix-hand').placeholder = me.hand_size; $('#fix-deck').placeholder = me.deck_size;
}

function renderLog() {
  const log = $('#log');
  const g = state.game;
  for (const e of g.events) {
    if (e.n < state.lastEvent) continue;
    const kind = (e.kind || '').replace(/[^a-z_]/g, '');
    const row = el('div', { class: kind }, voice.firstPerson(e.text, g, { you_only: true }));
    if (e.card_id) { row.dataset.card = e.card_id; row.dataset.img = e.card_image || ''; row.classList.add('hascard'); }
    log.append(row);
    state.lastEvent = e.n + 1;
  }
  log.scrollTop = log.scrollHeight;
}

function onUnitClick(o) {
  const g = state.game;
  if (o.controller === g.human || !state.moveMode) {
    if (state.selected.has(o.id)) state.selected.delete(o.id); else state.selected.add(o.id);
    renderBoard();
  }
  if (o.controller !== g.human && !state.moveMode) showCard(o.card_id);
}

async function showCard(cardId) {
  try {
    const c = await api(`/api/cards/${encodeURIComponent(cardId)}`);
    const body = $('#card-dialog-body'); body.innerHTML = '';
    const hasCost = ['unit', 'spell', 'gear'].includes(c.type);
    body.append(el('h3', {}, c.name, ' ', el('span', { class: 'muted' }, (hasCost ? c.cost : c.type) + (c.might !== null ? ` · ${c.might}M` : ''))));
    if (c.image) body.append(c.type === 'battlefield' ? rotImg(c.image, 330, 236, 'cardimg') : el('img', { class: 'cardimg', src: c.image, alt: '' }));
    body.append(el('p', { style: 'white-space:pre-line' }, c.text || '(no text)'));
    if (c.manual && c.manual.length) body.append(el('p', { class: 'problems' }, 'App cannot run automatically: ' + c.manual.join(' / ')));
    $('#card-dialog').showModal();
  } catch (e) { alert(e.message); }
}

// ----------------------------------------------------------------------------
// 4. prompts: the server asks, we answer
// ----------------------------------------------------------------------------
async function sendAnswer(answer) {
  const p = state.game.pending;
  if (!p) return;
  try {
    const st = await api(`/api/games/${state.gameId}/answer`, 'POST', { prompt_id: p.id, answer });
    applyState(st);
  } catch (e) {
    $('#prompt-panel').prepend(el('div', { class: 'problems' }, e.message));
  }
}

function applyState(st) {
  state.game = st;
  state.moveMode = false;
  state.selected.clear();
  renderBoard();
  renderLog();
  renderPrompt();
  voice.onState(st);
}

function renderPrompt() {
  const panel = $('#prompt-panel'); panel.innerHTML = '';
  const g = state.game;
  if (g.winner !== null) {
    panel.append(el('h2', {}, g.winner === g.human ? '🏆 You win!' : '💀 The AI wins.'),
      el('button', { class: 'primary', onclick: () => showScreen('home') }, 'New game'));
    return;
  }
  const p = g.pending;
  if (!p) { panel.append(el('div', { class: 'waiting' }, 'Waiting for the server…')); return; }
  panel.append(el('div', { class: 'prompt-text' }, p.text));
  const kindFn = PROMPTS[p.kind] || promptGeneric;
  kindFn(panel, p);
}

const PROMPTS = {
  mulligan(panel, p) {
    const row = el('div', { class: 'row' });
    for (const n of [0, 1, 2]) row.append(el('button', { class: n === 0 ? 'primary' : '', onclick: () => sendAnswer(n) }, n === 0 ? 'Keep all' : `Set aside ${n}`));
    panel.append(row);
  },

  yes_no(panel) {
    panel.append(el('div', { class: 'row' },
      el('button', { class: 'primary', onclick: () => sendAnswer(true) }, 'Yes'),
      el('button', { onclick: () => sendAnswer(false) }, 'No')));
  },

  manual_effect(panel, p) {
    panel.append(el('p', { class: 'muted', style: 'white-space:pre-line' }, p.context.text || ''),
      el('p', { class: 'small' }, 'Apply the effect with your real cards (and the Manual corrections panel if the board must change), then continue.'),
      el('button', { class: 'primary', onclick: () => sendAnswer(true) }, 'Done, continue'));
  },

  declare_runes(panel, p) {
    // The app guessed which rune domains you channeled; correct them if needed.
    const selects = p.options.map(o => {
      const s = el('select', {});
      for (const d of p.context.domains) s.append(el('option', { value: d, selected: d === o.domain ? '' : null }, d));
      return s;
    });
    const row = el('div', { class: 'row wrap' }); selects.forEach(s => row.append(s));
    panel.append(row, el('div', { class: 'row' },
      el('button', { class: 'primary', onclick: () => sendAnswer(null) }, 'Correct as shown'),
      el('button', { onclick: () => sendAnswer(selects.map(s => s.value)) }, 'Use my selection')));
  },

  choose(panel, p) {
    // Pick between p.min and p.max of the options.
    const chosen = new Set();
    const confirm = el('button', { class: 'primary', disabled: p.min > 0 ? '' : null, onclick: () => sendAnswer([...chosen]) }, p.max === 1 ? 'Choose' : `Confirm (${p.min}-${p.max})`);
    for (const o of p.options) {
      const label = o.name !== undefined ? `${o.name}${o.might !== undefined ? ` (${o.might}M)` : ''}${o.controller !== undefined ? (o.controller === state.game.human ? ' – yours' : ' – enemy') : ''}` : String(o.id);
      const b = el('button', { class: 'opt', 'data-card': o.card_id || '', 'data-img': o.image || '', 'data-landscape': o.contested_by !== undefined ? '1' : null, onclick: () => {
        if (p.max === 1) { sendAnswer([o.id]); return; }
        if (chosen.has(o.id)) chosen.delete(o.id); else if (chosen.size < p.max) chosen.add(o.id);
        b.classList.toggle('chosen', chosen.has(o.id));
        confirm.disabled = chosen.size < p.min;
      } }, label);
      panel.append(b);
    }
    if (p.max !== 1 || p.min === 0) panel.append(confirm);
    if (p.min === 0) panel.append(el('button', { onclick: () => sendAnswer([]) }, 'None'));
  },

  choose_battlefield(panel, p) { PROMPTS.choose(panel, { ...p, min: 1, max: 1 }); },

  assign_damage(panel, p) {
    // One number input per enemy unit; must sum to p.amount.
    const inputs = {};
    let left = p.amount;
    for (const o of p.options) {
      const give = Math.min(left, o.needed); left -= give;
      const inp = el('input', { type: 'number', min: 0, max: p.amount, value: give, style: 'width:4em' });
      inputs[o.id] = inp;
      panel.append(el('div', { class: 'row' }, inp, `${o.name} (${o.might}M, needs ${o.needed}${o.tank ? ', Tank' : ''}${o.backline ? ', Backline' : ''})`));
    }
    panel.append(el('button', { class: 'primary', onclick: () => {
      const ans = {}; let sum = 0;
      for (const [id, inp] of Object.entries(inputs)) { ans[id] = Number(inp.value || 0); sum += ans[id]; }
      if (sum !== p.amount) { alert(`Damage must total ${p.amount} (you assigned ${sum}).`); return; }
      sendAnswer(ans);
    } }, 'Assign'));
  },

  main_action(panel, p) {
    const g = state.game;
    const me = g.players[g.human];
    const grid = el('div', { class: 'actions' });
    grid.append(el('button', { class: 'primary', onclick: () => playCardFlow() }, '▶ Play a card'));
    if (me.champion_zone) grid.append(el('button', { onclick: () => sendAnswer({ type: 'play', object: me.champion_zone.id, from: 'champion_zone' }) }, `♛ Play ${me.champion_zone.name}`));
    grid.append(el('button', { onclick: () => { state.moveMode = !state.moveMode; renderBoard(); renderPrompt(); } }, state.moveMode ? '✖ Cancel move' : '➜ Move units'));
    for (const o of p.options) {
      if (o.type === 'ability') grid.append(el('button', { onclick: () => sendAnswer({ type: 'ability', object: o.object, index: o.index }) }, `⚡ ${o.name}: ${o.text}`));
      if (o.type === 'play_facedown') grid.append(el('button', { onclick: () => sendAnswer({ type: 'play_facedown', battlefield: o.battlefield }) }, `🂠 Play facedown card at ${bfName(o.battlefield)}`));
      if (o.type === 'hide') grid.append(el('button', { onclick: () => hideFlow() }, '🂠 Hide a card'));
      if (o.type === 'equip') grid.append(el('button', { onclick: () => sendAnswer({ type: 'equip', object: o.object }) }, `🗡 ${o.text}: ${o.name}`));
    }
    grid.append(el('button', { class: 'danger', onclick: () => sendAnswer({ type: 'end_turn' }) }, '⏭ End turn'));
    panel.append(grid);
    if (state.moveMode) panel.append(el('p', { class: 'small muted' }, 'Tap your ready units to select them, then press "Move here" on a battlefield (or "Move to base"). Units need Ganking to go battlefield → battlefield.'));
    const pool = me.pool;
    panel.append(el('p', { class: 'small muted' }, `Ready runes: ${me.runes.filter(r => !r.exhausted).length}/${me.runes.length}` + (pool.energy ? ` · pool ${pool.energy} energy` : '')));
  },

  reaction(panel, p) { reactionPanel(panel, p, false); },
  showdown(panel, p) { reactionPanel(panel, p, true); },
};

function reactionPanel(panel, p, isShowdown) {
  const grid = el('div', { class: 'actions' });
  grid.append(el('button', { class: 'primary', onclick: () => sendAnswer({ type: 'pass' }) }, isShowdown ? 'Pass' : 'No reaction'));
  grid.append(el('button', { onclick: () => playCardFlow() }, isShowdown ? '▶ Play Action/Reaction' : '▶ Play a Reaction'));
  for (const o of p.options) {
    if (o.type === 'ability') grid.append(el('button', { onclick: () => sendAnswer({ type: 'ability', object: o.object, index: o.index }) }, `⚡ ${o.name}: ${o.text}`));
    if (o.type === 'play_facedown') grid.append(el('button', { onclick: () => sendAnswer({ type: 'play_facedown', battlefield: o.battlefield }) }, `🂠 Facedown card at ${bfName(o.battlefield)}`));
  }
  panel.append(grid);
  if (p.context && p.context.chain && p.context.chain.length) {
    panel.append(el('p', { class: 'small muted' }, 'On the chain: ' + p.context.chain.map(c => c.label).join(' → ')));
  }
}

function promptGeneric(panel, p) {
  panel.append(el('pre', { class: 'small' }, JSON.stringify(p, null, 1)),
    el('button', { onclick: () => sendAnswer(null) }, 'Continue'));
}

function bfName(id) { const b = state.game.battlefields.find(x => x.id === id); return b ? b.name : id; }

async function sendMove(dest) {
  const units = [...state.selected];
  if (!units.length) return;
  await sendAnswer({ type: 'move', units, to: dest });
}

async function playCardFlow() {
  const cardId = await pickCard('Which card are you playing?');
  if (!cardId) return;
  await sendAnswer({ type: 'play', card_id: cardId });
}

async function hideFlow() {
  const g = state.game;
  const mine = g.battlefields.filter(b => b.controller === g.human && !b.facedown);
  if (!mine.length) return;
  let bf = mine[0].id;
  if (mine.length > 1) {
    const pick = prompt('Hide at which battlefield? ' + mine.map((b, i) => `${i + 1}=${b.name}`).join(', '), '1');
    bf = (mine[Number(pick) - 1] || mine[0]).id;
  }
  const cardId = await pickCard('Which card are you hiding?');
  if (!cardId) return;
  await sendAnswer({ type: 'hide', battlefield: bf, card_id: cardId });
}

// ----------------------------------------------------------------------------
// 5. the card picker: keypad / typed name / voice / camera -> card id
// ----------------------------------------------------------------------------
function pickCard(title) {
  return new Promise((resolve) => {
    state.pickerResolve = resolve;
    $('#picker-title').textContent = title;
    $('#picker-input').value = '';
    $('#picker-matches').innerHTML = '';
    $('#picker-status').textContent = '';
    stopCamera();
    $('#picker').showModal();
    $('#picker-input').focus();
  });
}

function closePicker(result) {
  stopCamera();
  $('#picker').close();
  const r = state.pickerResolve; state.pickerResolve = null;
  if (r) r(result || null);
}

let recognizeTimer = null;
async function recognizeText(text) {
  if (!text.trim()) { $('#picker-matches').innerHTML = ''; return; }
  const url = state.gameId ? `/api/games/${state.gameId}/recognize` : null;
  let matches;
  if (url) matches = (await api(url, 'POST', { text })).matches;
  else matches = (await api(`/api/cards?q=${encodeURIComponent(text)}`)).cards.map(c => ({ card: c, score: c.score || 100, how: c.how || 'name' }));
  const box = $('#picker-matches'); box.innerHTML = '';
  if (!matches.length) { box.append(el('div', { class: 'muted small' }, 'No match. Try the collector number.')); return; }
  for (const m of matches) {
    const c = m.card;
    box.append(el('div', { class: 'item', 'data-card': c.id, 'data-img': c.image || '', 'data-landscape': c.type === 'battlefield' ? '1' : null, onclick: () => closePicker(c.id) },
      el('span', { class: 'withthumb' }, cardArt(c, c.type === 'battlefield' ? 31 : 22, c.type === 'battlefield' ? 22 : 31, 'thumb') || '', `${c.name} `, el('span', { class: 'muted' }, c.cost + (c.might !== null && c.might !== undefined ? ` ${c.might}M` : ''))),
      el('span', { class: 'score' }, `${c.number || c.id} · ${Math.round(m.score)}% ${m.how}`)));
  }
}

function buildKeypad() {
  const kp = $('#picker-keypad'); kp.innerHTML = '';
  for (const k of ['1', '2', '3', '4', '5', '6', '7', '8', '9', '⌫', '0', 'OK']) {
    kp.append(el('button', { onclick: () => {
      const inp = $('#picker-input');
      if (k === '⌫') inp.value = inp.value.slice(0, -1);
      else if (k === 'OK') { const first = $('#picker-matches .item'); if (first) first.click(); return; }
      else inp.value += k;
      recognizeText(inp.value);
    } }, k));
  }
}

// --- voice: the browser's built-in speech recognition (Chrome, Safari, Edge).
async function startVoice() {
  if (voice.engine === 'openai') {
    // record until you pause, transcribe on the server, feed the text to the picker
    $('#picker-status').textContent = 'Listening (OpenAI)… say the card name, then pause.';
    if (!(await voice.openMic())) return;
    voice.beginClip();
    const buf = new Float32Array(voice.analyser.fftSize);
    let quiet = 0, started = performance.now();
    const tick = setInterval(async () => {
      voice.analyser.getFloatTimeDomainData(buf);
      let sum = 0; for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
      const rms = Math.sqrt(sum / buf.length);
      quiet = rms < 0.02 ? quiet + 50 : 0;
      const long = performance.now() - started > 6000;
      if ((quiet > 900 && performance.now() - started > 1200) || long) {
        clearInterval(tick);
        const rec = voice.recorder; voice.recorder = null; voice.talking = false;
        if (!rec) return;
        rec.onstop = async () => {
          const blob = new Blob(voice.chunks, { type: rec.mimeType || 'audio/webm' }); voice.chunks = [];
          const text = await voice.sendClip(blob, false);
          if (!voice.listening) voice.stopRecording();
          if (text) { $('#picker-input').value = text; $('#picker-status').textContent = `Heard: "${text}"`; recognizeText(text); }
          else $('#picker-status').textContent = 'Heard nothing.';
        };
        rec.stop();
      }
    }, 50);
    return;
  }
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { $('#picker-status').textContent = 'Speech recognition is not available in this browser.'; return; }
  const rec = new SR();
  rec.lang = 'en-US'; rec.interimResults = false; rec.maxAlternatives = 5;
  $('#picker-status').textContent = 'Listening… say the card name.';
  rec.onresult = (ev) => {
    // Try each alternative the browser heard; the server picks the best card.
    const heard = [...ev.results[0]].map(r => r.transcript).join('\n');
    $('#picker-input').value = ev.results[0][0].transcript;
    $('#picker-status').textContent = `Heard: "${ev.results[0][0].transcript}"`;
    recognizeText(heard);
  };
  rec.onerror = (ev) => { $('#picker-status').textContent = 'Voice error: ' + ev.error; };
  rec.start();
}

// --- camera: show the live camera, snap a frame, OCR it with tesseract.js,
//     send the text to the server which fuzzy-matches it against your deck.
let cameraStream = null;
async function startCamera() {
  const video = $('#picker-video');
  try {
    cameraStream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'environment', width: { ideal: 1280 } } });
  } catch (e) { $('#picker-status').textContent = 'Camera not available: ' + e.message; return; }
  video.srcObject = cameraStream; video.hidden = false; await video.play();
  $('#picker-status').textContent = 'Point at the card name (top of the card), then tap the video.';
  video.onclick = snapAndOcr;
}

function stopCamera() {
  if (cameraStream) { cameraStream.getTracks().forEach(t => t.stop()); cameraStream = null; }
  const v = $('#picker-video'); v.hidden = true; v.srcObject = null;
}

async function loadTesseract() {
  if (window.Tesseract) return;
  await new Promise((ok, fail) => {
    const s = document.createElement('script');
    s.src = 'https://cdn.jsdelivr.net/npm/tesseract.js@5/dist/tesseract.min.js';
    s.onload = ok; s.onerror = () => fail(new Error('could not load tesseract.js'));
    document.head.append(s);
  });
}

async function snapAndOcr() {
  const video = $('#picker-video'), canvas = $('#picker-canvas');
  canvas.width = video.videoWidth; canvas.height = video.videoHeight;
  const ctx = canvas.getContext('2d');
  ctx.drawImage(video, 0, 0);
  // Simple contrast boost helps OCR on glossy cards.
  const img = ctx.getImageData(0, 0, canvas.width, canvas.height);
  for (let i = 0; i < img.data.length; i += 4) {
    const gray = 0.3 * img.data[i] + 0.59 * img.data[i + 1] + 0.11 * img.data[i + 2];
    const v = gray > 140 ? 255 : gray < 90 ? 0 : (gray - 90) * 255 / 50;
    img.data[i] = img.data[i + 1] = img.data[i + 2] = v;
  }
  ctx.putImageData(img, 0, 0);
  $('#picker-status').textContent = 'Reading…';
  try {
    await loadTesseract();
    const { data } = await window.Tesseract.recognize(canvas, 'eng');
    const text = (data.text || '').trim();
    $('#picker-status').textContent = text ? `Read: ${text.slice(0, 80)}` : 'Could not read anything; try again closer.';
    if (text) recognizeText(text);
  } catch (e) { $('#picker-status').textContent = 'OCR failed: ' + e.message; }
}

// ----------------------------------------------------------------------------
// 6. home screen: decks, presets, start
// ----------------------------------------------------------------------------
const DEMO_DECK = `Legend: Pyra, the Ember Legend
Champion: Pyra, Flamebrand x3
3 Ember Recruit
3 Cinder Brawler
3 Ash Vanguard
3 Flame Dancer
3 Pyre Giant
3 Blaze Rush
3 Scorch
3 Kindle
2 War Drum
3 Searing Bolt
3 Fire Bomber
3 Ember Hound
Runes: 12 Fury
Battlefield: Training Grounds
Battlefield: Beacon Hill
Battlefield: Old Quarry`;

async function loadHome() {
  const { presets } = await api('/api/presets');
  const sel = $('#ai-preset'); sel.innerHTML = '';
  for (const p of presets) sel.append(el('option', { value: p.id, disabled: p.available ? null : '' }, `${p.name} — ${p.notes}`));
  await loadDecks();
  const saved = localStorage.getItem('riftbound.deckText');
  if (saved && !$('#deck-text').value) $('#deck-text').value = saved;
}

async function loadDecks() {
  const { decks } = await api('/api/decks');
  const box = $('#deck-list'); box.innerHTML = '';
  if (!decks.length) box.append(el('div', { class: 'muted small' }, 'No saved decks yet.'));
  for (const d of decks) {
    const item = el('div', { class: `item ${localStorage.getItem('riftbound.deckSlug') === d.slug ? 'chosen' : ''}`, onclick: () => { localStorage.setItem('riftbound.deckSlug', d.slug); loadDecks(); } },
      el('span', {}, `${d.name} `, el('span', { class: 'muted' }, `${d.cards} cards`)),
      el('button', { class: 'small', onclick: async (ev) => { ev.stopPropagation(); await api(`/api/decks/${d.slug}`, 'DELETE'); loadDecks(); } }, '✕'));
    box.append(item);
  }
}

function showProblems(problems, okText) {
  const box = $('#deck-problems');
  box.className = 'problems' + (problems.length ? '' : ' ok');
  box.textContent = problems.length ? problems.join('\n') : okText;
}

async function startGame() {
  const first = $('#first').value;
  const body = {
    ai_preset: $('#ai-preset').value, difficulty: $('#difficulty').value,
    honor_mode: $('#honor-mode').checked, player_name: $('#player-name').value || 'You',
    human_first: first === '' ? null : first === 'human',
  };
  const slug = localStorage.getItem('riftbound.deckSlug');
  if ($('#deck-text').value.trim()) { body.deck_text = $('#deck-text').value; body.deck_name = $('#deck-name').value; }
  else if (slug) body.deck_slug = slug;
  else { showProblems(['Paste a deck list or pick a saved deck first.']); return; }
  try {
    const st = await api('/api/games', 'POST', body);
    state.gameId = st.id; state.lastEvent = 0; $('#log').innerHTML = '';
    applyState(st);
    showScreen('game');
    history.replaceState(null, '', `#game=${st.id}`);
  } catch (e) { showProblems([e.message]); }
}

async function resumeFromHash() {
  const m = location.hash.match(/#game=([\w-]+)/);
  if (!m) return false;
  try {
    const st = await api(`/api/games/${m[1]}`);
    state.gameId = st.id; state.lastEvent = 0; $('#log').innerHTML = '';
    applyState(st); showScreen('game'); return true;
  } catch (e) { history.replaceState(null, '', '#'); return false; }
}

// ----------------------------------------------------------------------------
// card preview on hover (desktop) / long-press (touch)
//
// Any element with data-card="<card id>" gets a floating preview. If the
// element also has data-img we show the image straight away; otherwise we
// fetch /api/cards/{id} and show the name + text (demo cards have no art).
// ----------------------------------------------------------------------------
const preview = {
  box: null, timer: null, current: null, cache: {},
  init() {
    this.box = el('div', { id: 'card-preview', hidden: '' });
    document.body.append(this.box);
    document.addEventListener('mouseover', (ev) => {
      const t = ev.target.closest('[data-card]');
      if (!t || t === this.current) return;
      this.showFor(t, ev);
    });
    document.addEventListener('mouseout', (ev) => {
      const t = ev.target.closest('[data-card]');
      if (t && !t.contains(ev.relatedTarget)) this.hide();
    });
    document.addEventListener('mousemove', (ev) => { if (!this.box.hidden) this.place(ev.clientX, ev.clientY); });
    // touch: press and hold ~400ms
    document.addEventListener('touchstart', (ev) => {
      const t = ev.target.closest('[data-card]');
      if (!t) return;
      const touch = ev.touches[0];
      this.timer = setTimeout(() => { this.showFor(t, touch); this.place(touch.clientX, touch.clientY, true); }, 400);
    }, { passive: true });
    for (const evn of ['touchend', 'touchmove', 'touchcancel']) {
      document.addEventListener(evn, () => { clearTimeout(this.timer); if (evn !== 'touchmove') setTimeout(() => this.hide(), 1200); }, { passive: true });
    }
    document.addEventListener('scroll', () => this.hide(), true);
  },
  async showFor(target, ev) {
    const id = target.dataset.card;
    if (!id) return;
    this.current = target;
    const img = target.dataset.img;
    this.box.innerHTML = '';
    if (img && target.dataset.landscape) {
      this.box.append(rotImg(img, 364, 260));
      this.box.classList.add('landscape');
    } else if (img) {
      this.box.append(el('img', { src: img, alt: '' }));
      this.box.classList.remove('landscape');
    } else {
      this.box.classList.remove('landscape');
      let c = this.cache[id];
      if (!c) { try { c = this.cache[id] = await api(`/api/cards/${encodeURIComponent(id)}`); } catch (e) { return; } }
      if (this.current !== target) return;
      this.box.append(el('div', { class: 'ptext' },
        el('b', {}, c.name), ' ', el('span', { class: 'muted' }, c.cost + (c.might !== null ? ` · ${c.might}M` : '')),
        el('div', { style: 'white-space:pre-line;margin-top:.3rem' }, c.text || '(no text)')));
    }
    this.box.hidden = false;
    if (ev) this.place(ev.clientX, ev.clientY);
  },
  place(x, y, touch = false) {
    const landscape = this.box.classList.contains('landscape');
    const w = landscape ? 364 : 260, h = landscape ? 260 : 364, pad = 16;
    let left = x + pad, top = y + pad;
    if (left + w > window.innerWidth) left = x - w - pad;
    if (top + h > window.innerHeight) top = Math.max(4, window.innerHeight - h - 4);
    if (touch) { left = Math.max(4, (window.innerWidth - w) / 2); top = Math.max(4, y - h - 24); }
    this.box.style.left = `${Math.max(4, left)}px`;
    this.box.style.top = `${top}px`;
  },
  hide() { this.box.hidden = true; this.current = null; },
};

// ----------------------------------------------------------------------------
// 6. voice control: the main way to play. The browser only turns speech into
//    text; POST /api/games/{id}/voice does the understanding (see
//    riftbound/physical/voice.py) and tells us what to say back.
// ----------------------------------------------------------------------------
const voice = {
  rec: null,            // the SpeechRecognition object while listening
  listening: false,     // the user wants us to listen (we auto-restart)
  speaking: false,      // TTS in progress: recognition is paused meanwhile
  pending: null,        // a plan waiting for "yes" / "cancel"
  choices: null,        // alternatives waiting for "first" / "second" / a label
  spokenEvent: 0,       // events before this were already narrated
  busy: false,
  armed: false,         // the user has clicked/typed: browsers allow speech output only after that
  speakTimer: null,     // watchdog so a stuck utterance can never block the microphone
  netErrors: 0,
  // --- server-side ears (OpenAI transcription, see riftbound/physical/transcribe.py) ---
  engine: 'browser',    // 'browser' = Web Speech API, 'openai' = record clips, server transcribes
  sttAvailable: false,
  tts: false,           // server-side natural voice (OpenAI TTS) is configured
  audio: null,          // the <audio> element currently playing a server-made clip
  queue: [],            // sentences waiting while one is being read out
  lastSource: 'typed',  // where the last command came from: 'browser' | 'openai' | 'typed' (for the log)
  stream: null,         // microphone MediaStream while the OpenAI engine listens
  audioCtx: null, analyser: null, vadTimer: null,
  recorder: null, chunks: [], talking: false, silentSince: 0, speechSince: 0, ptt: false,

  // --- settings (persisted) ---
  get speakOn() { return $('#vb-speak').checked; },
  get narrateOn() { return $('#vb-narrate').checked; },
  get confirmAll() { return $('#vb-confirm-all').checked; },

  init() {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    const mic = $('#vb-mic');
    if (!SR) {
      mic.disabled = true;
      mic.textContent = '🎤 n/a';
      $('#vb-transcript').textContent = 'This browser has no speech recognition (use Chrome, Edge or Safari). You can still type commands.';
    }
    mic.onclick = () => {
      this.armed = true;
      try { this.toggle(); }
      catch (e) { $('#vb-transcript').textContent = 'Voice error: ' + (e.message || e); console.error(e); }
    };
    console.log('riftbound app.js loaded; speech recognition:', !!SR, 'secure context:', window.isSecureContext);
    // which ears to use
    const sel = $('#vb-engine');
    sel.addEventListener('change', () => { localStorage.setItem('riftbound.vb-engine', sel.value); this.setEngine(sel.value); });
    api('/api/stt').then(info => {
      this.sttAvailable = !!info.available;
      this.tts = !!info.tts;
      const vsel = $('#vb-voice');
      vsel.querySelector('option[value=openai]').disabled = !this.tts;
      if (this.tts) vsel.querySelector('option[value=openai]').textContent = `OpenAI (${info.tts_voice})`;
      const savedVoice = localStorage.getItem('riftbound.vb-voice');
      vsel.value = this.tts && savedVoice !== 'browser' ? 'openai' : 'browser';
      sel.querySelector('option[value=openai]').disabled = !this.sttAvailable;
      const saved = localStorage.getItem('riftbound.vb-engine');
      this.setEngine(this.sttAvailable && saved !== 'browser' ? 'openai' : 'browser');
    }).catch(() => this.setEngine('browser'));
    // push-to-talk: hold the button or the space bar
    const ptt = $('#vb-ptt');
    const down = (ev) => { ev.preventDefault(); this.armed = true; this.pttStart(); };
    const up = (ev) => { ev.preventDefault(); this.pttStop(); };
    ptt.addEventListener('pointerdown', down); ptt.addEventListener('pointerup', up); ptt.addEventListener('pointerleave', up);
    document.addEventListener('keydown', (ev) => {
      if (ev.code === 'Space' && !ev.repeat && this.engine === 'openai' && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName) && !$('#screen-game').hidden) { ev.preventDefault(); this.armed = true; this.pttStart(); }
    });
    document.addEventListener('keyup', (ev) => { if (ev.code === 'Space' && this.ptt) { ev.preventDefault(); this.pttStop(); } });
    document.addEventListener('pointerdown', () => { this.armed = true; }, { once: true });
    document.addEventListener('keydown', () => { this.armed = true; }, { once: true });
    if (SR && !window.isSecureContext) {
      $('#vb-transcript').textContent = 'Speech recognition only works on https (or localhost). Open the site over https.';
    }
    $('#vb-voice').addEventListener('change', (ev) => localStorage.setItem('riftbound.vb-voice', ev.target.value));
    $('#vb-log').onclick = () => voiceLog.open();
    $('#vb-send').onclick = () => { const t = $('#vb-text').value.trim(); if (t) { $('#vb-text').value = ''; this.lastSource = 'typed'; this.command(t); } };
    $('#vb-text').addEventListener('keydown', (ev) => { if (ev.key === 'Enter') $('#vb-send').click(); });
    document.addEventListener('keydown', (ev) => {
      if (ev.key.toLowerCase() === 'v' && !ev.ctrlKey && !ev.metaKey && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName) && !$('#screen-game').hidden) this.toggle();
    });
    for (const id of ['vb-speak', 'vb-narrate', 'vb-confirm-all']) {
      const box = $('#' + id);
      const saved = localStorage.getItem('riftbound.' + id);
      if (saved !== null) box.checked = saved === '1';
      box.addEventListener('change', () => localStorage.setItem('riftbound.' + id, box.checked ? '1' : '0'));
    }
  },

  setEngine(engine) {
    const wasListening = this.listening;
    if (wasListening) this.stop();
    this.engine = engine;
    $('#vb-engine').value = engine;
    $('#vb-ptt').hidden = engine !== 'openai';
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    const mic = $('#vb-mic');
    mic.disabled = engine === 'browser' && !SR;
    mic.textContent = mic.disabled ? '🎤 n/a' : '🎤 Listen';
    if (engine === 'openai') $('#vb-transcript').textContent = 'OpenAI ears: press Listen for hands-free, or hold “Hold to talk” / the space bar while you speak.';
    else if (!SR) $('#vb-transcript').textContent = 'This browser has no speech recognition (use Chrome, Edge or Safari). You can still type commands.';
    else $('#vb-transcript').textContent = 'Press Listen and talk. Say “help” for what you can say.';
    if (wasListening) this.start();
  },

  toggle() { if (this.listening) this.stop(); else this.start(); },

  start() {
    if (this.engine === 'openai') return this.startRecording();
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) return;
    // Anything still being read out must not hold the microphone hostage.
    this.queue = [];
    this._stopAudio();
    this._speakDone();
    this.listening = true;
    this.netErrors = 0;
    $('#vb-mic').classList.add('listening');
    $('#vb-mic').textContent = '🎤 Listening';
    $('#vb-transcript').textContent = 'Starting the microphone…';
    this._startRec();
  },

  stop() {
    this.listening = false;
    $('#vb-mic').classList.remove('listening');
    $('#vb-mic').textContent = '🎤 Listen';
    if (this.rec) { try { this.rec.abort(); } catch (e) { /* ignore */ } this.rec = null; }
    this.stopRecording();
  },

  // ---- OpenAI engine: capture the microphone, cut it into phrases, send each ----
  async openMic() {
    if (this.stream) return true;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      $('#vb-transcript').textContent = 'This browser cannot record audio (needs https and a modern browser).';
      return false;
    }
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    } catch (e) {
      $('#vb-transcript').textContent = 'Microphone access was denied: ' + (e.message || e) + '. Allow it in the browser and try again.';
      return false;
    }
    const AC = window.AudioContext || window.webkitAudioContext;
    this.audioCtx = new AC();
    const src = this.audioCtx.createMediaStreamSource(this.stream);
    this.analyser = this.audioCtx.createAnalyser();
    this.analyser.fftSize = 1024;
    src.connect(this.analyser);
    return true;
  },

  mimeType() {
    if (!window.MediaRecorder) return '';
    for (const t of ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg;codecs=opus']) {
      if (MediaRecorder.isTypeSupported(t)) return t;
    }
    return '';
  },

  async startRecording() {
    if (!(await this.openMic())) return;
    this.listening = true;
    $('#vb-mic').classList.add('listening');
    $('#vb-mic').textContent = '🎤 Listening';
    $('#vb-transcript').textContent = 'Listening (OpenAI) — speak a command, pause, and it is sent.';
    if (this.audioCtx.state === 'suspended') this.audioCtx.resume();
    // A tiny voice-activity detector: loudness above a floor starts a clip,
    // ~0.8 s of quiet ends it. Hands-free, no button.
    const buf = new Float32Array(this.analyser.fftSize);
    let floor = 0.01;
    clearInterval(this.vadTimer);
    this.vadTimer = setInterval(() => {
      if (!this.listening || this.ptt) return;
      this.analyser.getFloatTimeDomainData(buf);
      let sum = 0; for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
      const rms = Math.sqrt(sum / buf.length);
      if (!this.talking) floor = Math.min(0.05, floor * 0.95 + rms * 0.05 + 0.002);   // adapt to room noise
      const now = performance.now();
      if (this.speaking) { if (this.talking) this.discardClip(); return; }       // don't record ourselves
      if (rms > Math.max(0.02, floor * 2.5)) {
        this.silentSince = 0;
        if (!this.talking) this.beginClip();
      } else if (this.talking) {
        if (!this.silentSince) this.silentSince = now;
        else if (now - this.silentSince > 800) this.endClip();
      }
      if (this.talking && now - this.speechSince > 12000) this.endClip();       // never record forever
    }, 50);
  },

  beginClip() {
    const type = this.mimeType();
    try { this.recorder = new MediaRecorder(this.stream, type ? { mimeType: type } : undefined); }
    catch (e) { $('#vb-transcript').textContent = 'Cannot record audio here: ' + (e.message || e); this.stop(); return; }
    this.chunks = [];
    this.recorder.ondataavailable = (ev) => { if (ev.data && ev.data.size) this.chunks.push(ev.data); };
    this.recorder.start();
    this.talking = true; this.speechSince = performance.now(); this.silentSince = 0;
    $('#vb-transcript').innerHTML = '<span class="interim">… hearing you …</span>';
  },

  endClip() {
    const rec = this.recorder; this.recorder = null; this.talking = false;
    if (!rec) return;
    const tooShort = performance.now() - this.speechSince < 350;
    rec.onstop = () => {
      const blob = new Blob(this.chunks, { type: rec.mimeType || 'audio/webm' });
      this.chunks = [];
      if (tooShort || blob.size < 1500) { $('#vb-transcript').textContent = 'Listening (OpenAI)…'; return; }
      this.sendClip(blob);
    };
    try { rec.stop(); } catch (e) { /* ignore */ }
  },

  discardClip() {
    const rec = this.recorder; this.recorder = null; this.talking = false; this.chunks = [];
    if (rec) { rec.onstop = null; try { rec.stop(); } catch (e) { /* ignore */ } }
  },

  stopRecording() {
    clearInterval(this.vadTimer); this.vadTimer = null;
    this.discardClip();
    if (this.stream) { this.stream.getTracks().forEach(t => t.stop()); this.stream = null; }
    if (this.audioCtx) { try { this.audioCtx.close(); } catch (e) { /* ignore */ } this.audioCtx = null; this.analyser = null; }
  },

  async pttStart() {
    if (this.ptt) return;
    if (this.engine !== 'openai') { $('#vb-transcript').textContent = 'Hold-to-talk needs the OpenAI ears.'; return; }
    if (!(await this.openMic())) return;
    this.ptt = true;
    $('#vb-ptt').classList.add('listening');
    this.beginClip();
  },

  pttStop() {
    if (!this.ptt) return;
    this.ptt = false;
    $('#vb-ptt').classList.remove('listening');
    this.endClip();
    if (!this.listening) setTimeout(() => { if (!this.listening && !this.ptt && !this.talking) this.stopRecording(); }, 500);
  },

  async sendClip(blob, run = true) {
    const ext = (blob.type || 'audio/webm').includes('mp4') ? 'm4a' : (blob.type || '').includes('ogg') ? 'ogg' : 'webm';
    const fd = new FormData();
    fd.append('file', blob, `clip.${ext}`);
    fd.append('run', run ? 'true' : 'false');
    fd.append('execute', this.confirmAll ? 'false' : 'true');
    $('#vb-transcript').innerHTML = '<span class="interim">… transcribing …</span>';
    this.busy = true;
    try {
      const r = await fetch(`/api/games/${state.gameId}/transcribe`, { method: 'POST', body: fd });
      const res = await r.json();
      if (!r.ok) throw new Error(res.detail || r.statusText);
      if (!res.text) { $('#vb-transcript').textContent = 'Heard nothing in that clip.'; return null; }
      $('#vb-transcript').textContent = `Heard: “${res.text}”`;
      if (!run) return res.text;
      // confirmations / picks are handled like a typed command
      if (this.pending || this.choices) { this.busy = false; this.lastSource = 'openai'; return this.command(res.text); }
      this.handle(res);
      return res.text;
    } catch (e) {
      this.speak('Transcription failed: ' + (e.message || e), true);
      return null;
    } finally { this.busy = false; }
  },

  _startRec() {
    if (!this.listening || this.speaking || this.rec) return;
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    const rec = new SR();
    rec.lang = 'en-US'; rec.continuous = true; rec.interimResults = true; rec.maxAlternatives = 5;
    rec.onstart = () => { $('#vb-transcript').textContent = 'Listening — say a command (or “help”).'; };
    rec.onresult = (ev) => {
      let interim = '';
      for (let i = ev.resultIndex; i < ev.results.length; i++) {
        const r = ev.results[i];
        // all the browser's guesses, best first; the server uses the first one it understands
        if (r.isFinal) { this.lastSource = 'browser'; this.command([...r].map(a => a.transcript.trim()).filter(Boolean).join('\n')); }
        else interim += r[0].transcript;
      }
      if (interim) $('#vb-transcript').innerHTML = `<span class="interim">${escapeHtml(interim)}</span>`;
    };
    rec.onerror = (ev) => {
      const msg = {
        'not-allowed': 'Microphone access was denied. Click the padlock/site settings in the address bar, allow the microphone, then press Listen again.',
        'service-not-allowed': 'The browser blocked the speech service. Allow the microphone for this site and try again.',
        'audio-capture': 'No microphone was found. Plug one in or check the browser’s microphone setting.',
        'network': 'The speech service could not be reached. Chrome/Edge send audio to their speech servers, so this needs internet access (and does not work in some privacy browsers).',
        'language-not-supported': 'Speech recognition for English is not available in this browser.',
      }[ev.error];
      if (ev.error === 'network') this.netErrors++;
      if (msg && (ev.error !== 'network' || this.netErrors >= 2)) {
        this.stop();
        $('#vb-transcript').textContent = msg;
        return;
      }
      if (ev.error === 'no-speech') $('#vb-transcript').textContent = 'Listening… (heard nothing yet)';
      // 'no-speech', 'aborted', first 'network': onend restarts us
    };
    rec.onend = () => { this.rec = null; if (this.listening && !this.speaking) setTimeout(() => this._startRec(), 250); };
    try { rec.start(); this.rec = rec; } catch (e) {
      this.rec = null;
      $('#vb-transcript').textContent = 'Could not start the microphone: ' + (e.message || e);
    }
  },

  // Say something out loud (and show it). Recognition pauses while we talk so
  // we don't hear ourselves.
  get useTts() { return this.tts && $('#vb-voice').value === 'openai'; },

  speak(text, isError = false) {
    const reply = $('#vb-reply');
    reply.textContent = text || '';
    reply.classList.toggle('err', isError);
    // Browsers refuse to play sound until the user has interacted with the page;
    // trying earlier leaves an utterance that never ends, so just show the text then.
    if (!text || !this.speakOn || !this.armed) return;
    this.queue = [];                       // a new reply replaces anything still waiting
    this._stopAudio();
    this._utter(text);
  },

  // Add a sentence after whatever is being said now (narration behind a reply).
  speakLater(text) {
    $('#vb-reply').textContent += ' ' + text;
    if (!this.speakOn || !this.armed) return;
    if (this.speaking) this.queue.push(text); else this._utter(text);
  },

  // Light clean-up for the browser voice (the server does a fuller job for OpenAI).
  humanize(text) {
    return text.replace(/\s*\((?:AI|manual|honor mode)\)/g, '')
      .replace(/\[E\]/g, 'exhaust').replace(/\[M\]/g, 'might').replace(/\[(\d+)\]/g, '$1 energy')
      .replace(/\[R\]/g, 'fury power').replace(/\[G\]/g, 'calm power').replace(/\[B\]/g, 'mind power')
      .replace(/\[O\]/g, 'body power').replace(/\[P\]/g, 'chaos power').replace(/\[Y\]/g, 'order power').replace(/\[A\]/g, 'any power')
      .replace(/\[([A-Za-z\- ]+)\]/g, '$1')
      .replace(/\bYou (draws|plays|moves|hides|channels|scores|gains|holds|takes|attacks|conquers|wins|passes|discards|has|is|loses|puts|deals|equips|controls|ends|pays|exhausts|readies|chooses|keeps)\b/g,
        (m, v) => 'You ' + ({ has: 'have', is: 'are' }[v] || v.replace(/s$/, '')))
      .replace(/(\d+)\/(\d+)/g, '$1 of $2')
      .replace(/(\d+) (\w+)\(s\)/g, (m, n, w) => `${n} ${w}${n === '1' ? '' : 's'}`);
  },

  _beginSpeaking(len) {
    this.speaking = true;
    if (this.rec) { try { this.rec.abort(); } catch (e) { /* ignore */ } this.rec = null; }
    // Watchdog: if the end of the clip is never reported, the mic comes back anyway
    // after about the time the sentence takes to say.
    clearTimeout(this.speakTimer);
    this.speakTimer = setTimeout(() => this._speakDone(), 2500 + len * 70);
  },

  _utter(text) {
    const spoken = this.humanize(text).slice(0, 600);
    if (this.useTts) return this._utterTts(spoken);
    this._utterBrowser(spoken);
  },

  _utterBrowser(spoken) {
    if (!window.speechSynthesis) return;
    try {
      window.speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(spoken);
      u.rate = 1.05;
      this._beginSpeaking(spoken.length);
      u.onend = () => this._speakDone(); u.onerror = () => this._speakDone();
      window.speechSynthesis.speak(u);
    } catch (e) { this._speakDone(); }
  },

  // Natural voice: the server turns the text into an mp3 (riftbound/physical/speech.py).
  async _utterTts(spoken) {
    this._beginSpeaking(spoken.length);
    try {
      const r = await fetch('/api/speak', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text: spoken }) });
      if (!r.ok) throw new Error('speak ' + r.status);
      const blob = await r.blob();
      if (!this.speaking) return;          // cancelled while we waited
      const audio = new Audio(URL.createObjectURL(blob));
      this.audio = audio;
      audio.onended = () => { URL.revokeObjectURL(audio.src); if (this.audio === audio) this.audio = null; this._speakDone(); };
      audio.onerror = () => { if (this.audio === audio) this.audio = null; this._speakDone(); };
      await audio.play();
    } catch (e) {
      // Fall back to the browser's own voice rather than go quiet.
      console.warn('server voice failed, using the browser voice', e);
      this.audio = null;
      this._utterBrowser(spoken);
    }
  },

  _stopAudio() {
    if (this.audio) { try { this.audio.pause(); } catch (e) { /* ignore */ } this.audio = null; }
    if (window.speechSynthesis) window.speechSynthesis.cancel();
  },

  _speakDone() {
    clearTimeout(this.speakTimer); this.speakTimer = null;
    if (!this.speaking) return;
    this.speaking = false;
    if (this.queue.length) { this._utter(this.queue.shift()); return; }
    if (this.listening) setTimeout(() => this._startRec(), 150);
  },

  // A final transcript (or typed command) arrives here.
  async command(text) {
    if (!text || !state.gameId) return;
    const first = text.split('\n')[0];
    $('#vb-transcript').textContent = `Heard: “${first}”`;
    const t = first.toLowerCase().replace(/[^a-z0-9 ']/g, ' ').replace(/\s+/g, ' ').trim();

    // 1. answering a confirmation we are showing
    if (this.pending) {
      if (/^(yes|yeah|yep|yup|sure|do it|confirm|go|go ahead|ok|okay|correct|right|proceed)( .*)?$/.test(t)) { const p = this.pending; this.clearPending(); return this.execute(p); }
      if (/^(no|nope|cancel|never mind|nevermind|stop|abort|don't|dont|wait|undo|back)( .*)?$/.test(t)) { this.clearPending(); return this.speak('Cancelled.'); }
      this.clearPending(); // anything else is a new command
    }
    // 2. picking between alternatives we are showing
    if (this.choices) {
      const pick = this.matchChoice(t);
      if (pick) { this.clearPending(); return this.execute(pick.plan); }
      if (/^(no|cancel|never mind|nevermind|none|neither|stop)( .*)?$/.test(t)) { this.clearPending(); return this.speak('Cancelled.'); }
      this.clearPending();
    }
    if (this.busy) return;
    this.busy = true;
    try {
      const res = await api(`/api/games/${state.gameId}/voice`, 'POST', { text, execute: !this.confirmAll, force: false, source: this.lastSource });
      this.handle(res);
    } catch (e) {
      this.speak('Error: ' + e.message, true);
    } finally { this.busy = false; }
  },

  handle(res) {
    const plan = res.plan || {};
    if (res.heard) $('#vb-transcript').textContent = `Heard: “${res.heard}”`;
    const errs = (res.errors || []).join(' ');
    if (res.applied) {
      // Say what we did first; the new state's narration queues up behind it.
      this.speak(res.say, !!errs);
      if (res.state) applyState(res.state);
      return;
    }
    if (res.state) applyState(res.state);
    if (errs) { this.speak(res.say || errs, true); return; }   // the engine refused it
    if (plan.choices && plan.choices.length) {
      this.showChoices(plan.say, plan.choices);
      return;
    }
    if (plan.kind === 'ui') {
      const ui = plan.ui || {};
      if (ui.show) showCard(ui.show);
      if (ui.select !== undefined) { state.selected.add(ui.select); renderBoard(); }
      this.speak(plan.say);
      return;
    }
    if (plan.kind === 'answer' || plan.kind === 'manual') {
      this.showConfirm(plan);
      return;
    }
    this.speak(res.say || plan.say || "I didn't understand that.", true);
  },

  async execute(plan) {
    this.busy = true;
    try {
      const res = await api(`/api/games/${state.gameId}/voice/execute`, 'POST', { plan });
      this.speak(res.say, (res.errors || []).length > 0 || !res.applied);
      if (res.state) applyState(res.state);
    } catch (e) { this.speak('Error: ' + e.message, true); }
    finally { this.busy = false; }
  },

  showConfirm(plan) {
    this.pending = plan;
    const box = $('#vb-confirm'); box.innerHTML = ''; box.hidden = false;
    box.append(el('div', {}, `${plan.say} — say “yes” or “cancel”.`),
      el('div', { class: 'row' },
        el('button', { class: 'primary', onclick: () => { this.clearPending(); this.execute(plan); } }, 'Yes, do it'),
        el('button', { onclick: () => { this.clearPending(); this.speak('Cancelled.'); } }, 'Cancel')));
    this.speak(`${plan.say} Yes or cancel?`);
  },

  showChoices(question, choices) {
    this.choices = choices;
    const box = $('#vb-confirm'); box.innerHTML = ''; box.hidden = false;
    box.append(el('div', {}, question + ' Say the name, or “first”, “second”…'));
    const row = el('div', { class: 'row wrap' });
    choices.forEach((c, i) => row.append(el('button', { onclick: () => { this.clearPending(); this.execute(c.plan); } }, `${i + 1}. ${c.label}`)));
    row.append(el('button', { onclick: () => { this.clearPending(); this.speak('Cancelled.'); } }, 'Cancel'));
    box.append(row);
    this.speak(`${question} ${choices.map((c, i) => `${i + 1}: ${c.label}`).join('. ')}`);
  },

  matchChoice(t) {
    const ords = { first: 0, one: 0, '1': 0, second: 1, two: 1, '2': 1, third: 2, three: 2, '3': 2, fourth: 3, four: 3, '4': 3, last: this.choices.length - 1 };
    const m = t.match(/^(?:the |number |option )?(first|second|third|fourth|last|one|two|three|four|\d)(?: one)?$/);
    if (m && ords[m[1]] !== undefined) return this.choices[ords[m[1]]] || null;
    // word overlap with the labels
    const words = t.split(' ').filter(w => w.length > 2);
    let best = null, bestN = 0;
    for (const c of this.choices) {
      const label = c.label.toLowerCase();
      const n = words.filter(w => label.includes(w)).length;
      if (n > bestN) { best = c; bestN = n; }
    }
    return bestN ? best : null;
  },

  clearPending() { this.pending = null; this.choices = null; const box = $('#vb-confirm'); box.hidden = true; box.innerHTML = ''; },

  // Called on every new game state: narrate what the AI did and read out the
  // question the game is asking us, so the whole game works without looking.
  onState(st) {
    try { this._onState(st); } catch (e) { console.error('voice narration failed', e); }
  },

  // The log says "Garen (AI) plays One-Two Punch." The opponent says "I play One-Two
  // Punch." Rewrites a log line so the AI speaks as the other player at the table.
  firstPerson(text, st, opts = {}) {
    // Names are matched whole ("Jinx (AI)", not the "Jinx" inside a card name).
    const ai = st.players[st.ai].name;
    const me = st.players[st.human].name;
    const esc = (x) => x.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const whole = (name, tail = '') => new RegExp(`(^|[^A-Za-z0-9])${esc(name)}${tail}(?=$|[^A-Za-z0-9])`, 'g');
    const conj = (subj, v) => {
      // third person -> first/second person for the verb right after the name
      const irregular = subj === 'I' ? { has: 'have', is: 'am', does: 'do', goes: 'go', was: 'was' } : { has: 'have', is: 'are', does: 'do', goes: 'go', was: 'were' };
      if (irregular[v]) return irregular[v];
      if (/ies$/.test(v)) return v.replace(/ies$/, 'y');
      if (/(ss|sh|ch|x|z|o)es$/.test(v)) return v.replace(/es$/, '');
      if (/[^s]s$/.test(v)) return v.replace(/s$/, '');
      return v;
    };
    let t = text;
    if (!opts.you_only) {
      t = t.replace(whole(ai, "'s"), (m, pre) => pre + (pre === '' ? 'My' : 'my'));
      t = t.replace(new RegExp(`^${esc(ai)} (\\w+)`), (m, v) => 'I ' + conj('I', v));
      t = t.replace(whole(ai), (m, pre) => pre + 'me');
    }
    t = t.replace(whole(me, "'s"), (m, pre) => pre + (pre === '' ? 'Your' : 'your'));
    t = t.replace(new RegExp(`^${esc(me)} (\\w+)`), (m, v) => 'You ' + conj('you', v));
    if (opts.you_only) return t.replace(new RegExp(`^--- Turn (\\d+): You \\w+ ---$`), '--- Turn $1: You ---');
    t = t.replace(whole(me), (m, pre) => pre + 'you');
    t = t.replace(/\s*\(AI\)/g, '');
    t = t.replace(/^--- Turn \d+: me ---$/, 'My turn.').replace(/^--- Turn \d+: you ---$/i, 'Your turn.');
    return t;
  },

  // Card text read out after "I play X": no reminder text, not too long.
  cardLine(e) {
    if (!e.card_text) return '';
    const t = e.card_text.replace(/\([^)]*\)/g, '').replace(/\s+/g, ' ').trim();
    return t ? ' ' + t.slice(0, 220) : '';
  },

  _onState(st) {
    if (!st) return;
    const bits = [];
    if (this.narrateOn) {
      const interesting = new Set(['turn', 'play', 'move', 'combat_damage', 'combat_result', 'control', 'points', 'kill', 'showdown', 'win', 'burnout', 'ability', 'attach', 'equip', 'recall', 'counter', 'hide', 'channel', 'draw']);
      for (const e of st.events) {
        if (e.n < this.spokenEvent) continue;
        if (!interesting.has(e.kind)) continue;
        if (e.kind === 'turn') { if (e.player !== st.human) bits.push('My turn.'); continue; }
        if (e.player === st.human && !['combat_result', 'control', 'points', 'win'].includes(e.kind)) continue;
        let line = this.firstPerson(e.text, st);
        if (e.kind === 'play' && e.player !== st.human) line = line.replace(/\.$/, '') + ':' + this.cardLine(e);
        bits.push(line);
      }
    }
    this.spokenEvent = st.events.length ? st.events[st.events.length - 1].n + 1 : this.spokenEvent;
    const p = st.pending;
    if (st.winner !== null) bits.push(st.winner === st.human ? 'You win! Well played.' : 'That is the game: I win this one.');
    else if (p && p.player === st.human && p.kind !== 'main_action') {
      let q = this.firstPerson(p.text, st);
      if (p.kind === 'choose' || p.kind === 'choose_battlefield') {
        q += ' Options: ' + p.options.slice(0, 8).map(o => (o.name || o.id) + (o.controller === undefined ? '' : (o.controller === st.human ? ' (yours)' : ' (mine)'))).join(', ') + '.';
      } else if (p.kind === 'reaction' || p.kind === 'showdown') {
        const top = st.chain[st.chain.length - 1];
        q = top && top.controller !== st.human && top.source
          ? `${top.source.name} is on the chain. Any response, or pass?`
          : q.replace(/React\?$/, 'Do you respond?') + ' Say pass, or play a card.';
      } else if (p.kind === 'yes_no') q += ' Yes or no?';
      else if (p.kind === 'assign_damage') q += ' ' + p.options.map(o => `${o.name} needs ${o.needed}`).join(', ') + '.';
      bits.push(q);
    } else if (p && p.player === st.human && p.kind === 'main_action' && bits.length) {
      bits.push('Your turn.');
    }
    if (bits.length && (this.speakOn || this.listening)) {
      const text = bits.join(' ');
      // A reply may still be being read out: the narration queues up behind it.
      if (this.speaking) this.speakLater(text); else this.speak(text);
    }
  },
};

// ----------------------------------------------------------------------------
// Voice log: everything that was heard and what came of it (server keeps it in
// var/voice_log.jsonl). Review it, mark what you meant, download it.
// ----------------------------------------------------------------------------
const voiceLog = {
  problemsOnly: false,
  thisGame: true,

  async open() {
    showScreen('voicelog');
    await this.refresh();
  },

  async refresh() {
    const box = $('#vl-table'); box.innerHTML = 'Loading…';
    const q = new URLSearchParams({ limit: 300, problems: this.problemsOnly ? 'true' : 'false' });
    if (this.thisGame && state.gameId) q.set('game', state.gameId);
    let data;
    try { data = await api('/api/voicelog?' + q); } catch (e) { box.textContent = 'Could not load the log: ' + e.message; return; }
    const s = data.summary;
    const r = s.by_result || {};
    $('#vl-summary').innerHTML = '';
    $('#vl-summary').append(
      el('div', {}, `${s.total} commands · applied ${r.applied || 0} · refused ${r.refused || 0} · not understood ${r.unknown || 0} · needed a pick ${r.ambiguous || 0} · info ${r.info || 0}`),
      el('div', { class: 'small muted' }, 'By ears: ' + Object.entries(s.by_source || {}).map(([k, v]) => `${k} ${v}`).join(', ')),
      el('div', { class: 'small' }, s.problem_words.length ? 'Words in failed commands: ' + s.problem_words.map(([w, n]) => `${w} (${n})`).join(', ') : 'No failed commands yet.'),
    );
    box.innerHTML = '';
    if (!data.entries.length) { box.textContent = 'Nothing logged yet. Speak or type a command in a game.'; return; }
    const table = el('table', { class: 'vl' });
    table.append(el('tr', {}, el('th', {}, 'when'), el('th', {}, 'ears'), el('th', {}, 'heard'), el('th', {}, 'understood as'), el('th', {}, 'result'), el('th', {}, 'what I meant')));
    for (const e of data.entries) {
      const when = (e.ts || '').replace('T', ' ').slice(5, 16);
      const heard = el('td', { title: (e.alternatives || []).length ? 'other guesses: ' + e.alternatives.join(' | ') : '' }, e.heard || '(nothing)');
      const understood = el('td', {}, (e.action ? `${e.action}: ` : '') + (e.say || ''));
      const result = el('td', { class: 'vl-' + e.result }, e.result + (e.errors && e.errors.length ? ': ' + e.errors.join('; ') : ''));
      const note = el('input', { value: e.meant || '', placeholder: 'type what you meant…' });
      note.addEventListener('change', async () => {
        await api('/api/voicelog/note', 'POST', { id: e.id, meant: note.value, ok: note.value ? false : null });
        note.classList.add('saved');
      });
      table.append(el('tr', {}, el('td', { class: 'small muted' }, when), el('td', { class: 'small' }, e.source || ''), heard, understood, result, el('td', {}, note)));
    }
    box.append(table);
  },

  init() {
    $('#vl-refresh').onclick = () => this.refresh();
    $('#vl-problems').addEventListener('change', (ev) => { this.problemsOnly = ev.target.checked; this.refresh(); });
    $('#vl-thisgame').addEventListener('change', (ev) => { this.thisGame = ev.target.checked; this.refresh(); });
    $('#vl-clear').onclick = async () => {
      if (!confirm('Delete the whole voice log?')) return;
      await api('/api/voicelog', 'DELETE');
      this.refresh();
    };
  },
};

function escapeHtml(s) { return s.replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }

// ----------------------------------------------------------------------------
// wiring
// ----------------------------------------------------------------------------
document.addEventListener('DOMContentLoaded', async () => {
  preview.init();
  voice.init();
  for (const b of document.querySelectorAll('[data-nav]')) b.addEventListener('click', () => showScreen(b.dataset.nav));
  voiceLog.init();
  $('#deck-demo').onclick = () => { $('#deck-text').value = DEMO_DECK; $('#deck-name').value = 'Ember Legion (demo)'; };
  $('#deck-preview').onclick = async () => {
    const r = await api('/api/decks/preview', 'POST', { text: $('#deck-text').value, name: $('#deck-name').value });
    const n = r.cards.reduce((a, c) => a + c.copies, 0);
    showProblems(r.problems, `Looks good: legend ${r.deck.legend_id}, chosen champion ${r.deck.champion_id}, ${n + 1} main deck cards (champion included), ${Object.values(r.deck.runes).reduce((a, b) => a + b, 0)} runes, ${r.deck.battlefield_ids.length} battlefields.`);
    localStorage.setItem('riftbound.deckText', $('#deck-text').value);
  };
  $('#deck-save').onclick = async () => {
    const r = await api('/api/decks', 'POST', { text: $('#deck-text').value, name: $('#deck-name').value });
    showProblems(r.problems, r.slug ? `Saved as "${r.slug}".` : 'Saved.');
    if (r.slug) localStorage.setItem('riftbound.deckSlug', r.slug);
    localStorage.setItem('riftbound.deckText', $('#deck-text').value);
    loadDecks();
  };
  $('#start').onclick = startGame;

  // picker
  buildKeypad();
  $('#picker-input').addEventListener('input', (ev) => { clearTimeout(recognizeTimer); recognizeTimer = setTimeout(() => recognizeText(ev.target.value), 200); });
  $('#picker-input').addEventListener('keydown', (ev) => { if (ev.key === 'Enter') { const f = $('#picker-matches .item'); if (f) f.click(); } });
  $('#picker-cancel').onclick = () => closePicker(null);
  $('#picker-voice').onclick = startVoice;
  $('#picker-scan').onclick = startCamera;
  $('#picker').addEventListener('close', () => { if (state.pickerResolve) closePicker(null); });

  // manual corrections
  for (const b of document.querySelectorAll('[data-manual]')) {
    b.addEventListener('click', async () => {
      const body = { action: b.dataset.manual, amount: Number(b.dataset.amount || 1) };
      if (!b.dataset.noobj) {
        const id = [...state.selected][0];
        if (id === undefined) { alert('Tap a unit on the board first.'); return; }
        body.object = id;
      }
      if (body.action === 'hand_size') body.amount = Number($('#fix-hand').value);
      if (body.action === 'deck_size') body.amount = Number($('#fix-deck').value);
      if (body.action === 'token') body.name = 'Recruit';
      try { applyState(await api(`/api/games/${state.gameId}/manual`, 'POST', body)); }
      catch (e) { alert(e.message); }
    });
  }

  // card browser
  let t = null;
  $('#card-q').addEventListener('input', (ev) => {
    clearTimeout(t);
    t = setTimeout(async () => {
      const { cards } = await api(`/api/cards?q=${encodeURIComponent(ev.target.value)}`);
      const box = $('#card-results'); box.innerHTML = '';
      for (const c of cards) box.append(el('div', { class: 'item', 'data-card': c.id, 'data-img': c.image || '', 'data-landscape': c.type === 'battlefield' ? '1' : null, onclick: () => showCard(c.id) },
        el('span', { class: 'withthumb' }, cardArt(c, c.type === 'battlefield' ? 31 : 22, c.type === 'battlefield' ? 22 : 31, 'thumb') || '', `${c.name} `, el('span', { class: 'muted' }, `${c.cost}${c.might !== null ? ` ${c.might}M` : ''} · ${c.type}`)),
        el('span', { class: 'score' }, (c.id) + (c.ai_playable ? '' : ' · manual'))));
    }, 200);
  });

  await loadHome();
  if (!(await resumeFromHash())) showScreen('home');
});
