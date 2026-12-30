'use strict';
// Web UI。状態は持たず、表示はすべてサービスの API から取る。
// サーバーのデータは textContent でのみ描画する（innerHTML に入れない）。

const $main = document.getElementById('view');   // 表示中のページを入れる場所（各画面は自分のページ要素に描く）
const $modal = document.getElementById('modal');
const $modalBody = document.getElementById('modal-body');
let META = null;
let STATIONS = null;

// ---------- 基本 ----------
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'class') el.className = v;
    else if (k === 'value') el.value = v;
    else if (k === 'checked') el.checked = !!v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

function fill(el, ...children) {
  // 配列は平坦化し、null / false は描画しない
  el.replaceChildren(...children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false)
    .map((c) => (c instanceof Node ? c : document.createTextNode(String(c)))));
}

function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.remove('hidden');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.add('hidden'), 4000);
}

async function api(path, opts = {}) {
  const headers = { 'Content-Type': 'application/json' };
  const token = localStorage.getItem('api_token');
  if (token) headers.Authorization = 'Bearer ' + token;
  const res = await fetch(path, { ...opts, headers, body: opts.body ? JSON.stringify(opts.body) : undefined });
  if (res.status === 401) {
    const t = prompt('API トークンを入力');
    if (t) { localStorage.setItem('api_token', t); return api(path, opts); }
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail ? (typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)) : res.statusText);
  return data;
}

const WD = ['日', '月', '火', '水', '木', '金', '土'];
function dt(s) { return new Date(+s.slice(0, 4), +s.slice(4, 6) - 1, +s.slice(6, 8), +s.slice(8, 10), +s.slice(10, 12)); }
function hm(s) { return s.slice(8, 10) + ':' + s.slice(10, 12); }
function md(s) { const d = dt(s); return `${d.getMonth() + 1}/${d.getDate()}(${WD[d.getDay()]})`; }
function when(s, e) { return `${md(s)} ${hm(s)}` + (e ? `-${hm(e)}` : ''); }
function stamp(d) {
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}${p(d.getHours())}${p(d.getMinutes())}00`;
}
const BUNDLE_JA = { same_episode: '同じ放送回', overlap: '時間が重なる' };
// 束ねた元の一覧（1つの録音で代わりに録る放送）。件数だけを見せ、内訳は押すと開く（全国ネットでは数十件になる）
function bundledList(list, label) {
  if (!list || !list.length) return null;
  return h('details', { class: 'muted bundled' }, h('summary', {}, badge('bundled', `${list.length}件を束ねた`), ` ${label || 'この録音1件で次の放送の分も録る'}`),
    h('ul', {}, list.map((b) => h('li', {}, `${when(b.start, b.end)} ${stationName(b.station)} ${b.title}`, h('span', { class: 'muted' }, `（${BUNDLE_JA[b.reason] || b.reason}）`)))));
}
function bundledInto(b) {
  return b ? h('div', { class: 'muted' }, badge('bundled', '束ねて録音'), ` ${when(b.start, b.end)} ${stationName(b.station)} ${b.title} の録音にまとめた`) : null;
}
function stationName(id) { const s = (STATIONS || []).find((x) => x.id === id); return s ? s.name : id; }

// 局の検索付き選択。検索欄（局名・局コード・地域・都道府県。全角半角・大文字小文字は区別しない。絞り込みは stations.js）と
// 候補リストからクリック（または ↑↓ と Enter）で選ぶ。選ぶと onPick(局コード) を呼び、検索欄を空に戻す。
// exclude() が返す局コードは候補に出さない（すでに選んだ局など）。
function stationPicker({ onPick, exclude = () => [], placeholder = '局を検索（局名・コード・地域）' }) {
  const input = h('input', { type: 'search', class: 'station-q', placeholder, autocomplete: 'off', 'aria-label': placeholder });
  const list = h('div', { class: 'station-cands hidden', role: 'listbox' });
  let cands = [];
  let cur = -1;
  const pick = (st) => { input.value = ''; close(); onPick(st.id); };
  const mark = () => [...list.querySelectorAll('.cand')].forEach((el, i) => {
    el.classList.toggle('cur', i === cur);
    if (i === cur) el.scrollIntoView({ block: 'nearest' });
  });
  const draw = () => {
    cands = filterStations(STATIONS || [], input.value, exclude());
    cur = input.value.trim() && cands.length ? 0 : -1;
    fill(list, h('div', { class: 'muted cand-count' }, cands.length ? `${cands.length} 局` : '一致する局はない'),
      cands.map((st) => h('div', { class: 'cand', role: 'option', onmousedown: (e) => { e.preventDefault(); pick(st); } },
        h('span', {}, stationLabel(st)), h('span', { class: 'muted' }, stationPlace(st)))));
    list.classList.remove('hidden');
    mark();
  };
  const close = () => { list.classList.add('hidden'); cur = -1; };
  input.addEventListener('input', draw);
  input.addEventListener('focus', draw);
  input.addEventListener('blur', close);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (list.classList.contains('hidden')) draw();
      if (!cands.length) return;
      cur = (cur + (e.key === 'ArrowDown' ? 1 : -1) + cands.length) % cands.length;
      mark();
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (cur >= 0 && cands[cur]) pick(cands[cur]);
    } else if (e.key === 'Escape') { input.value = ''; close(); }
  });
  return h('div', { class: 'station-picker' }, input, list);
}

// 局コードのリストを編集する（並び順に意味がある: お気に入りは番組表の列の順、優先局は優先の順）。
// 今の局を番号付きで「局名（コード）」と並べ、↑↓ で並べ替え・削除。追加は検索付き選択で選んで末尾に足す。
// list はその場で書き換え、変わるたびに onChange() を呼ぶ。局一覧にない局コードもそのまま残して表示する。
function stationListEditor(list, onChange, emptyText) {
  const items = h('div', {});
  const changed = () => { draw(); onChange(); };
  const move = (i, j) => { [list[i], list[j]] = [list[j], list[i]]; changed(); };
  const known = () => new Set((STATIONS || []).map((s) => s.id));
  const draw = () => {
    const k = known();
    fill(items, list.length ? list.map((id, i) => h('div', { class: 'row fav' },
      h('span', { class: 'muted' }, `${i + 1}.`), h('span', {}, `${stationName(id)}（${id}）`),
      k.has(id) ? null : badge('warn', '局一覧にない局'),
      h('button', { type: 'button', title: '上へ', disabled: i === 0, onclick: () => move(i - 1, i) }, '↑'),
      h('button', { type: 'button', title: '下へ', disabled: i === list.length - 1, onclick: () => move(i, i + 1) }, '↓'),
      h('button', { type: 'button', class: 'danger', onclick: () => { list.splice(i, 1); changed(); } }, '削除')))
      : h('div', { class: 'muted' }, emptyText));
  };
  draw();
  const picker = stationPicker({ placeholder: '追加する局を検索（局名・コード・地域）', exclude: () => list,
    onPick: (id) => { if (!list.includes(id)) { list.push(id); changed(); } } });
  return h('div', { class: 'station-list' }, items, picker);
}
function badge(cls, text) { return h('span', { class: 'badge ' + cls }, text || cls); }
const STATE_JA = { scheduled: '予約中', recording: '録音中', done: '録音済み', failed: '失敗', cancelled: '取消' };
function params() { const q = location.hash.split('?')[1] || ''; return Object.fromEntries(new URLSearchParams(q)); }
function currentPath() { return location.hash.replace(/^#/, '').split('?')[0] || '/guide'; }
// 画面を移る。移り終わる（新しい画面に切り替わる）と解決する。すでにその画面なら描き直す
function go(hash) {
  if (location.hash === hash) return render();
  return new Promise((done) => { window.addEventListener('hashchange', done, { once: true }); location.hash = hash; });
}
// 今も path の画面なら描き直す（操作のあいだに別の画面へ移っていれば何もしない。入力中の画面を消さない）
function refreshPage(path) { return currentPath() === path ? render() : undefined; }

// ---------- 操作（サーバーの状態を変えるボタン） ----------
// 定義: 実行中の操作の対象には、終わるまで別の操作も同じ操作も始められない。
// 実行中かどうかはボタン（要素）ではなく対象ごとに持つ。選択の変更・ダイアログの開き直し・再描画でボタンが
// 変わっても、同じ対象のボタンは同じ状態になる。操作が終わるのは、サーバーの応答の後、画面を描き直し終えたとき。
// サーバーの状態を変えるボタンは、確認ダイアログを開くボタンも確定のボタンも、すべて opButton で作る。
const RUNNING = new Map();      // 対象 → 実行中の操作の名前
const OP_BUTTONS = new WeakMap();
// op: 操作の名前（開くボタンと確定のボタンで同じ） / targets: 対象のリスト / enabled: 実行中でないとき押せる条件（変わったら paintOp）
// refresh: 成否にかかわらず、終わったら操作を始めた画面を描き直す（一覧の画面。失敗の原因が古い表示でも今の状態になる）
function opButton(op, targets, label, fn, { enabled = () => true, refresh = false, ...attrs } = {}) {
  const btn = h('button', attrs);
  OP_BUTTONS.set(btn, { op, targets, label, enabled, title: attrs.title || '' });
  btn.setAttribute('data-op', op);
  btn.addEventListener('click', () => runOp(op, targets, () => fn(btn), refresh));
  paintOp(btn);
  return btn;
}
function paintOp(btn) {
  const b = OP_BUTTONS.get(btn);
  const on = b.targets.filter((t) => RUNNING.has(t));
  const mine = on.some((t) => RUNNING.get(t) === b.op);
  btn.disabled = on.length > 0 || !b.enabled();
  btn.classList.toggle('running', mine);
  btn.textContent = mine ? `${b.label}（実行中…）` : b.label;
  btn.title = on.length && !mine ? '同じ対象の別の操作を実行中' : b.title;
}
function paintOps() {
  document.querySelectorAll('button[data-op]').forEach(paintOp);
  // ダイアログを閉じても操作は止まらないので、実行中は「やめる」と書かない
  const going = !!$modalBody.querySelector('button.running');
  $modalBody.querySelectorAll('button.dismiss').forEach((b) => { b.textContent = going ? '閉じる（実行は続く）' : b.dataset.label; });
}
async function runOp(op, targets, fn, refresh) {
  if (targets.some((t) => RUNNING.has(t))) return;
  const path = currentPath();
  targets.forEach((t) => RUNNING.set(t, op));
  paintOps();
  try {
    try { await fn(); } catch (e) { toast('エラー: ' + e.message); }
    if (refresh) await refreshPage(path);
  } finally {
    targets.forEach((t) => RUNNING.delete(t));
    paintOps();
  }
}

let modalClosed = null;   // 開いているダイアログが閉じた（別のダイアログに替わった）ときに呼ぶ
function openModal(...children) {
  const f = modalClosed; modalClosed = null; if (f) f();
  fill($modalBody, ...children); $modal.classList.remove('hidden'); paintOps();
}
// from: 操作の確定ボタン。そのボタンのあるダイアログだけを閉じる（実行中に閉じて別のダイアログを開いていれば、それは閉じない）
function closeModal(from) {
  if (from instanceof HTMLElement && !$modalBody.contains(from)) return;
  const f = modalClosed; modalClosed = null;
  $modal.classList.add('hidden'); fill($modalBody);
  if (f) f();
}
function dismissButton(label = 'やめる') { return h('button', { class: 'dismiss', 'data-label': label, onclick: () => closeModal() }, label); }
// 枠の外を押したら閉じる。枠の中から外へドラッグして離したとき（つまみの操作など）は閉じない
let modalDown = null;
$modal.addEventListener('pointerdown', (e) => { modalDown = e.target; });
$modal.addEventListener('click', (e) => { if (e.target === $modal && modalDown === $modal) closeModal(); });

// ---------- 番組 ----------
function progCard(p) {
  const r = p.reservation;
  const reserved = r && ['scheduled', 'recording', 'done'].includes(r.state);
  return h('div', { class: 'prog' + (reserved ? ' reserved' : '') + (p.end <= META.now ? ' past' : ''), onclick: () => showProgram(p) },
    h('div', { class: 'time' }, when(p.start, p.end), ' ', stationName(p.station), r ? badge(r.state, STATE_JA[r.state]) : null,
      !r && p.bundled_into ? badge('bundled', '束ねて録音') : null, r && r.bundled && r.bundled.length ? badge('bundled', `${r.bundled.length}件を束ねた`) : null),
    h('div', { class: 't' }, p.title),
    p.pfm ? h('div', { class: 'pfm' }, p.pfm) : null);
}

// 「この回だけ録音」（番組の詳細とおすすめ）
function onceButton(p) {
  return opButton('once', [`broadcast:${p.station}/${p.start}/${p.end}`], 'この回だけ録音', async (btn) => {
    await api('/api/reservations/once', { method: 'POST', body: { station: p.station, start: p.start, end: p.end } });
    toast('予約した'); closeModal(btn);
  }, { class: 'primary', refresh: true });
}

async function showProgram(p0) {
  const p = await api(`/api/program?station=${p0.station}&start=${p0.start}&end=${p0.end}`);
  const r = p.reservation;
  const actions = h('div', { class: 'row' });
  if (!r || r.state === 'cancelled') {
    if (p.recordable) {
      actions.append(onceButton(p));
    }
  } else if (r.state === 'scheduled') {
    actions.append(opButton('cancel', [`reservation:${r.id}`], 'この回の予約を取り消す', async (btn) => {
      await api(`/api/reservations/${r.id}/cancel`, { method: 'POST' }); toast('取り消した'); closeModal(btn);
    }, { class: 'danger', refresh: true }));
  }
  actions.append(h('button', { onclick: () => { closeModal(); go(`#/rules/new?station=${p.station}&start=${p.start}&end=${p.end}`); } }, '毎回録音（ルールを作る）'));
  actions.append(dismissButton('閉じる'));
  openModal(
    p.img ? h('img', { src: p.img, alt: '' }) : null,
    h('h2', {}, p.title),
    h('div', { class: 'muted' }, `${p.station_name}（${p.station}） ${when(p.start, p.end)}`, p.genre ? ` / ${p.genre}` : ''),
    r ? h('div', { class: 'row' }, badge(r.state, STATE_JA[r.state]), r.adopted_rule_name ? `ルール: ${r.adopted_rule_name}` : '', r.detached ? badge('warn', 'ルールの写しで録音') : null) : null,
    r ? bundledList(r.bundled) : bundledInto(p.bundled_into),
    !p.recordable ? h('div', { class: 'muted' }, 'タイムフリーの期限を過ぎているため録音できない') : null,
    p.ts_ng ? h('div', { class: 'muted' }, '注意: radiko 上でタイムフリー不可の可能性がある番組') : null,
    p.pfm ? h('p', {}, h('b', {}, '出演: '), p.pfm) : null,
    h('p', { class: 'pre' }, p.desc_text),
    p.info_text ? h('p', { class: 'pre muted' }, p.info_text) : null,
    actions);
}

// ---------- 番組表 ----------
function radikoDays() {
  const now = dt(META.now);
  const base = new Date(now); if (base.getHours() < 5) base.setDate(base.getDate() - 1);
  const out = [];
  for (let i = -META.timefree_days; i <= 7; i++) { const d = new Date(base); d.setDate(d.getDate() + i); out.push(stamp(d).slice(0, 8)); }
  return { today: stamp(base).slice(0, 8), days: out };
}

async function viewGuide($view) {
  const q = params();
  const { today, days } = radikoDays();
  const date = q.date || today;
  // 表示する局: 局の指定 > 地域の局すべて > お気に入り
  const region = q.region || '';
  const regionStations = STATIONS.filter((s) => s.region_name === region).map((s) => s.id);
  const stations = (q.stations ? q.stations.split(',') : region ? regionStations : META.favorites).filter(Boolean);
  if (!stations.length && STATIONS.length) stations.push(STATIONS[0].id);
  // 地域は局を選び直すまで引き継ぐ（地域の中で局を絞れるように）
  const link = (o) => '#/guide?' + new URLSearchParams({ ...(region ? { region } : {}), stations: stations.join(','), date, ...o }).toString();

  const dateSel = h('select', { onchange: (e) => go(link({ date: e.target.value })) },
    days.map((d) => h('option', { value: d, selected: d === date }, md(d + '000000') + (d === today ? ' 今日' : ''))));
  const favChips = h('div', { class: 'chips' }, META.favorites.map((id) =>
    h('span', { class: 'chip' + (stations.includes(id) ? ' on' : ''), onclick: () => {
      const s = stations.includes(id) ? stations.filter((x) => x !== id) : [...stations, id];
      go('#/guide?' + new URLSearchParams({ stations: s.join(','), date }).toString());
    } }, stationName(id))));
  const regions = [...new Set(STATIONS.map((s) => s.region_name))];
  // 地域を選ぶとその地域の局の番組表を出す。局を選ぶとその地域の中で1局に絞る
  const regionSel = h('select', { onchange: (e) => go(e.target.value
    ? '#/guide?' + new URLSearchParams({ region: e.target.value, date }).toString()
    : '#/guide?' + new URLSearchParams({ stations: META.favorites.join(','), date }).toString()) },
  h('option', { value: '' }, '地域から局を探す'), regions.map((r) => h('option', { value: r, selected: r === region }, r)));
  const stationSel = region ? h('select', { onchange: (e) => go(e.target.value ? link({ stations: e.target.value }) : '#/guide?' + new URLSearchParams({ region, date }).toString()) },
    h('option', { value: '' }, `${region}の全局（${regionStations.length}局）`),
    STATIONS.filter((s) => s.region_name === region).map((s) => h('option', { value: s.id, selected: q.stations === s.id }, `${s.name}（${s.id}）`))) : null;

  const cols = h('div', { class: 'guide' }, stations.map((id) => h('div', { class: 'col' }, h('h3', {}, stationName(id)), h('div', { class: 'muted' }, '読み込み中…'))));
  fill($view, h('h2', {}, '番組表'),
    h('div', { class: 'row' }, dateSel, regionSel, stationSel, h('button', { onclick: () => go('#/guide?' + new URLSearchParams({ stations: META.favorites.join(','), date }).toString()) }, 'お気に入りに戻す')),
    h('div', { class: 'row' }, h('span', { class: 'muted' }, 'お気に入り:'), favChips, h('a', { href: '#/settings' }, 'お気に入りを編集')),
    cols);
  await Promise.all(stations.map(async (id, i) => {
    const progs = await api(`/api/guide?station=${id}&date=${date}`);
    fill(cols.children[i], h('h3', {}, stationName(id)), progs.length ? progs.map(progCard) : h('div', { class: 'muted' }, '番組表がない（取得対象外か未取得）'));
  }));
}

// ---------- 検索 ----------
async function viewSearch($view) {
  const q = params();
  const input = h('input', { placeholder: '番組名・出演者', value: q.q || '', style: 'flex:1 1 240px' });
  const desc = h('input', { type: 'checkbox', checked: q.desc === '1' });
  const results = h('div', { class: 'list' });
  const run = () => go('#/search?' + new URLSearchParams({ q: input.value, desc: desc.checked ? '1' : '0' }));
  input.addEventListener('keydown', (e) => { if (e.key === 'Enter') run(); });
  fill($view, h('h2', {}, '全局横断検索'),
    h('div', { class: 'row' }, input, h('label', {}, desc, ' 説明文も'), h('button', { class: 'primary', onclick: run }, '検索')),
    results);
  if (!q.q) return;
  const fields = desc.checked ? 'title,pfm,desc' : 'title,pfm';
  const list = await api(`/api/programs/search?q=${encodeURIComponent(q.q)}&fields=${fields}`);
  fill(results, h('div', { class: 'muted' }, `${list.length} 件（放送前を先に表示）`), list.map(progCard));
}

// ---------- 予約予定 ----------
async function viewUpcoming($view) {
  const q = params();
  const all = q.cancelled === '1';
  const list = await api('/api/upcoming' + (all ? '?include_cancelled=true' : ''));
  const items = list.map((u) => {
    const ids = u.parts.map((p) => p.id);
    const change = (op, label, attrs) => opButton(op, ids.map((id) => `reservation:${id}`), label, async () => {
      for (const id of ids) await api(`/api/reservations/${id}/${op}`, { method: 'POST' });
    }, { ...attrs, refresh: true });
    const btn = u.state === 'cancelled' ? change('restore', '戻す') : u.state === 'scheduled' ? change('cancel', '取り消す', { class: 'danger' }) : null;
    return h('div', { class: 'card' },
      h('div', { class: 'row' }, h('b', {}, when(u.start, u.end)), stationName(u.station), badge(u.state, STATE_JA[u.state]),
        u.detached ? badge('warn', 'ルールの写し') : null, u.parts.length > 1 ? badge('changed', `${u.parts.length}枠を連結`) : null,
        u.bundled.length ? badge('bundled', `${u.bundled.length}件を束ねた`) : null),
      h('div', {}, u.title),
      h('div', { class: 'muted' }, `ルール: ${u.rule.name} / 録音: ${when(u.record_at)}以降 / 期限: ${when(u.deadline)}`),
      h('div', { class: 'muted' }, '保存先: ', u.output.path),
      tagLine(u.output, 'タグ'),
      keepRangeLine(u.keep_range),
      u.parts.length > 1 ? h('ul', { class: 'muted' }, u.parts.map((p) => h('li', {}, `${hm(p.start)}-${hm(p.end)} ${p.title}`))) : null,
      bundledList(u.bundled),
      u.last_error ? h('div', { class: 'muted' }, badge('failed', `${u.attempts}回失敗`), ' ', u.last_error, u.next_attempt_at ? ` / 次回 ${when(u.next_attempt_at)}` : '') : null,
      btn ? h('div', { class: 'row' }, btn) : null);
  });
  fill($view, h('h2', {}, `予約予定（${list.length}件）`),
    h('div', { class: 'row' }, h('label', {}, h('input', { type: 'checkbox', checked: all, onchange: (e) => go('#/upcoming?cancelled=' + (e.target.checked ? '1' : '0')) }), ' 取り消したものも表示')),
    items.length ? items : h('p', { class: 'muted' }, '予約はない'));
}

// 残す範囲（ルールの keep_range）。warning は切り出せない見込みの理由（dry-run・予約予定でサーバーが付ける）
function rangeText(r) { return `${r.start}分〜${r.end}分`; }
function keepRangeLine(r) {
  if (!r) return null;
  return h('div', { class: 'muted keep-range' }, badge('changed', `残す範囲 ${rangeText(r)}`), ' 録音後にこの範囲だけ切り出す（元の録音は重複置き場へ）',
    r.warning ? h('div', {}, badge('warn', '切り出せない見込み'), ` ${r.warning}。このままなら切り出さずに全部残す`) : null);
}

// ---------- ルール一覧 ----------
async function viewRules($view) {
  const rules = await api('/api/rules');
  const staleDays = 14;
  fill($view, h('h2', {}, 'ルール'), h('div', { class: 'row' }, h('button', { class: 'primary', onclick: () => go('#/rules/new') }, '新しいルール')),
    rules.map((r) => {
      const last = r.last_recorded_at;
      const stale = last && (dt(META.now) - dt(last)) / 86400000 > staleDays;
      return h('div', { class: 'card item', onclick: () => go(`#/rules/${r.id}`) },
        h('div', { class: 'row' }, h('b', {}, r.name), r.enabled ? null : badge('cancelled', '無効'), r.priority ? badge('', `優先度 ${r.priority}`) : null, r.keep_range ? badge('changed', `残す範囲 ${rangeText(r.keep_range)}`) : null),
        h('div', { class: 'muted' }, r.description),
        h('div', { class: 'row muted' },
          `予約 ${r.upcoming_count}件`, r.next_start ? ` / 次回 ${when(r.next_start)}` : '',
          ' / 最終録音 ', last ? when(last) : 'なし', stale ? badge('warn', `${staleDays}日以上録音なし`) : null));
    }));
}

// ---------- ルール編集 ----------
const FIELD_JA = { title: '番組名', pfm: '出演者', desc: '説明文', station: '局', weekday: '曜日', time: '時間帯(HH:MM-HH:MM)' };
const OP_JA = { exact: '完全一致', contains: '部分一致', prefix: '前方一致', regex: '正規表現' };

function treeEditor(getRoot, setRoot, onChange) {
  // 条件木を編集する。条件（葉）・グループ・NOT はそれぞれ枠で囲み、削除ボタンは消える枠の中に置く。
  // 変更はすべて edit() を通し、変更前の条件木を履歴に積む（元に戻す / やり直す）。
  const wrap = h('div');
  const tools = h('div', { class: 'row tree-tools' });
  const body = h('div');
  wrap.append(tools, body);
  const leaf = () => ({ field: 'title', op: 'contains', value: '' });
  const undo = [];
  const redo = [];
  const snap = () => JSON.stringify(getRoot());
  function record() { undo.push(snap()); redo.length = 0; }
  function edit(fn) { record(); fn(); redraw(); }
  function travel(from, to) {
    if (!from.length) return;
    to.push(snap());
    setRoot(JSON.parse(from.pop()));
    redraw();
  }
  // 文字入力は、入力欄に入ってから出るまでを1回の変更として履歴に積む
  function typing(el, apply) {
    let recorded = false;
    el.addEventListener('focus', () => { recorded = false; });
    el.addEventListener('input', (e) => {
      if (!recorded) { record(); recorded = true; drawTools(); }
      apply(e.target.value);
      onChange();
    });
    return el;
  }
  // 局の条件の値（正規表現以外）は局コード1つ。検索付き選択で選び、選んだ局を「局名（コード）」で出す。
  // 局一覧にない値（以前に手で入れた部分文字列など）はそのまま表示して残し、選び直すまで変えない。
  function stationValue(node) {
    const known = (STATIONS || []).some((s) => s.id === node.value);
    return h('span', { class: 'station-value' },
      node.value ? h('span', { class: 'station-chosen' }, known ? `${stationName(node.value)}（${node.value}）` : node.value, known ? null : badge('warn', '局一覧にない値'))
        : h('span', { class: 'muted' }, '局を選ぶ'),
      stationPicker({ placeholder: node.value ? '局を変える（局名・コード・地域で検索）' : '局を検索（局名・コード・地域）',
        onPick: (id) => edit(() => { node.value = id; }) }));
  }
  const delBtn = (label, title, replace) => (replace.removable
    ? h('button', { class: 'danger del', title, onclick: () => edit(() => replace(null)) }, label) : null);
  function nodeEl(node, replace) {
    if (node.and || node.or) {
      const kind = node.and ? 'and' : 'or';
      const kids = node[kind];
      const sel = h('select', { onchange: (e) => edit(() => { const k = e.target.value; const c = node[kind]; delete node[kind]; node[k] = c; }) },
        h('option', { value: 'and', selected: kind === 'and' }, 'すべて満たす (AND)'), h('option', { value: 'or', selected: kind === 'or' }, 'どれか満たす (OR)'));
      return h('div', { class: 'cond tree ' + kind },
        h('div', { class: 'row cond-head' }, h('span', { class: 'cond-kind' }, 'グループ'), sel,
          h('button', { onclick: () => edit(() => kids.push(leaf())) }, '+条件'),
          h('button', { onclick: () => edit(() => kids.push({ or: [leaf()] })) }, '+グループ'),
          h('button', { title: 'このグループに一致する番組を除外する条件に変える', onclick: () => edit(() => replace({ not: node })) }, 'NOTにする'),
          // 子が1つのグループは意味を持たない（AND/OR どちらでも子そのもの）。どの階層でも、最上位でも、枠を外して子だけ残せる。
          kids.length === 1 ? h('button', { class: 'unwrap', title: 'このグループの枠を外し、中の条件だけ残す（条件の意味は変わらない）', onclick: () => edit(() => replace(kids[0])) }, 'グループを解除') : null,
          delBtn('× グループを削除', 'この枠のグループ（中の条件ごと）を削除する', replace)),
        kids.map((c, i) => {
          const r = (n) => { if (n === null) kids.splice(i, 1); else kids[i] = n; if (!kids.length) kids.push(leaf()); };
          r.removable = kids.length > 1;
          return nodeEl(c, r);
        }));
    }
    if (node.not) {
      const r = (n) => { node.not = n === null ? leaf() : n; };
      return h('div', { class: 'cond tree not' },
        h('div', { class: 'row cond-head not-head' }, h('span', { class: 'not-on' }, 'NOT 適用中'), h('span', {}, '以下に一致する番組を除外する'),
          h('button', { onclick: () => edit(() => replace(node.not)) }, 'NOT を外す'),
          delBtn('× NOT ごと削除', 'この枠の NOT（中の条件ごと）を削除する', replace)),
        nodeEl(node.not, r));
    }
    const val = node.field === 'weekday'
      ? h('select', { onchange: (e) => edit(() => { node.value = e.target.value; }) }, h('option', { value: '' }, '曜日'), META.weekdays.map((w) => h('option', { value: w, selected: node.value === w }, w)))
      : node.field === 'station' && node.op !== 'regex' ? stationValue(node)
        : typing(h('input', { value: node.value, placeholder: node.field === 'station' ? '正規表現 (例: ^(LFR|QRR)$)' : '値' }), (v) => { node.value = v; });
    return h('div', { class: 'cond leaf' },
      h('select', { onchange: (e) => edit(() => { node.field = e.target.value; }) }, META.fields.map((f) => h('option', { value: f, selected: node.field === f }, FIELD_JA[f]))),
      h('select', { onchange: (e) => edit(() => { node.op = e.target.value; }) }, META.ops.map((o) => h('option', { value: o, selected: node.op === o }, OP_JA[o]))),
      val,
      h('button', { title: 'この条件をグループにする', onclick: () => edit(() => replace({ and: [node] })) }, '⊕'),
      h('button', { title: 'この条件に一致する番組を除外する条件に変える', onclick: () => edit(() => replace({ not: node })) }, 'NOTにする'),
      delBtn('×', 'この枠の条件を削除する', replace));
  }
  function drawTools() {
    fill(tools,
      h('button', { class: 'undo', disabled: !undo.length, onclick: () => travel(undo, redo) }, `↶ 元に戻す${undo.length ? ` (${undo.length})` : ''}`),
      h('button', { class: 'redo', disabled: !redo.length, onclick: () => travel(redo, undo) }, `↷ やり直す${redo.length ? ` (${redo.length})` : ''}`));
  }
  function redraw() {
    const rootReplace = (n) => setRoot(n === null ? leaf() : n);
    fill(body, nodeEl(getRoot(), rootReplace));
    drawTools();
    onChange();
  }
  wrap.redraw = redraw;
  wrap.edit = edit;
  return wrap;
}

async function viewRuleEdit(id, $view) {
  const q = params();
  const isNew = id === 'new';
  let rule;
  if (!isNew) rule = await api(`/api/rules/${id}`);
  else if (q.station) rule = await api('/api/rules/propose', { method: 'POST', body: { station: q.station, start: q.start, end: q.end } });
  else rule = { name: '', condition: { and: [{ field: 'title', op: 'contains', value: '' }] }, template: {}, series_key: '', preferred_stations: [], priority: 0, bundle_overlaps: false, keep_range: null, enabled: true, active_from: stamp(dt(META.now)) };
  delete rule.id; delete rule.created_at; delete rule.updated_at;
  rule.preferred_stations = rule.preferred_stations || [];

  // dry-run の欄は「最後に変えたルール」の dry-run の状態（実行中 / 結果 / エラー）を出す。
  // 画面を開いた時点のルールも変更の1つとして同じく dry-run する。結果が届くまでは実行中と出し、
  // 前の結果は残す（ちらつかせない）。追い越された dry-run の応答は捨てる。
  const dryState = h('div', {});
  const result = h('div', {});
  let timer = null;
  let drySeq = 0;
  let lastDry = null;   // 今のルールの dry-run 結果（実行中・エラーなら null）
  const json = h('textarea', { rows: 8 });
  const changed = () => {
    json.value = JSON.stringify(rule.condition, null, 1);
    const seq = ++drySeq;
    lastDry = null;
    fill(dryState, h('div', { class: 'loading' }, h('span', { class: 'spinner' }), 'dry-run 中…'));
    clearTimeout(timer);
    timer = setTimeout(() => dryRun(seq), 350);
  };
  const tree = treeEditor(() => rule.condition, (n) => { rule.condition = n; }, changed);
  json.addEventListener('change', () => {
    let c;
    try { c = JSON.parse(json.value); } catch (e) { toast('JSON が不正: ' + e.message); return; }
    tree.edit(() => { rule.condition = c; });
  });

  // チェックボックスはどれも「チェックボックスの右にラベル」の1行にそろえる
  const check = (box, label) => h('label', { class: 'check' }, box, h('span', {}, label));
  const inp = (label, get, set, attrs = {}) => h('label', {}, label, h('input', { value: get() ?? '', oninput: (e) => { set(e.target.value); changed(); }, ...attrs }));
  rule.template = rule.template || {};
  const tmpl = (k, ph) => inp(k, () => rule.template[k], (v) => { if (v) rule.template[k] = v; else delete rule.template[k]; }, { placeholder: ph });
  // 残す範囲: 両方空なら指定なし（全部残す）。片方だけ・開始 >= 終了などの不正はサーバーが dry-run でエラーにし、保存できない
  const rangeInput = (k, label) => h('input', { type: 'number', min: 0, step: 'any', name: `keep_${k}`, 'aria-label': `残す範囲の${label}（分）`,
    value: (rule.keep_range || {})[k] ?? '', oninput: () => {
      const [start, end] = [keepStart, keepEnd].map((i) => (i.value === '' && !i.validity.badInput ? null : i.valueAsNumber));
      rule.keep_range = start === null && end === null ? null : { start, end };
      changed();
    } });
  const keepStart = rangeInput('start', '開始');
  const keepEnd = rangeInput('end', '終了');
  const past = h('input', { type: 'checkbox', checked: !rule.active_from, onchange: (e) => { rule.active_from = e.target.checked ? '' : (isNew ? stamp(dt(META.now)) : rule.active_from || stamp(dt(META.now))); af.value = rule.active_from; changed(); } });
  const af = h('input', { value: rule.active_from || '', placeholder: 'YYYYMMDDHHMMSS', oninput: (e) => { rule.active_from = e.target.value; past.checked = !e.target.value; changed(); } });

  async function dryRun(seq) {
    let d = null;
    let err = null;
    try { d = await api('/api/rules/dry-run', { method: 'POST', body: { rule, replace_id: isNew ? null : +id } }); } catch (e) { err = e; }
    if (seq !== drySeq) return;   // この後にルールが変わった
    fill(dryState);
    if (err) { fill(result, h('div', { class: 'card' }, badge('failed', 'エラー'), ' ', err.message)); return; }
    lastDry = d;
    renderDry(d);
  }
  function renderDry(d) {
    const st = { adopted: '採用', other_rule_adopted: '他ルールで録音', station_not_selected: '別局で録音', bundled: '束ねた' };
    const im = d.impact;
    fill(result, 
      h('h3', {}, '影響範囲'),
      h('div', { class: 'row' }, badge('added', `増える ${im.added.length}`), badge('removed', `消える ${im.removed.length}`), badge('changed', `採用ルールが変わる ${im.adopted_changed.length}`), badge('changed', `採用局が変わる ${im.station_changed.length}`)),
      im.removed.length ? h('div', { class: 'card' }, h('b', {}, '消える予約'), im.removed.map((x) => h('div', { class: 'muted' }, `${when(x.start, x.end)} [${x.station}] ${x.title}`))) : null,
      im.station_changed.length ? h('div', { class: 'card' }, h('b', {}, '同じ放送回で採用局が変わる予約'), im.station_changed.map((x) => h('div', { class: 'muted' },
        `${when(x.start, x.end)} ${stationName(x.station_before)} → ${stationName(x.station_after)} ${x.title}` + (x.before.title !== x.title ? `（変更前: ${x.before.title}）` : '')))) : null,
      im.adopted_changed.length ? h('div', { class: 'card' }, h('b', {}, '採用ルールが変わる予約'), im.adopted_changed.map((x) => h('div', { class: 'muted' }, `${when(x.start, x.end)} [${x.station}] ${x.title}: ${x.adopted_before.name} → ${x.adopted_after.name}`))) : null,
      d.duplicates.length ? h('div', { class: 'card' }, h('b', {}, '同じ放送回を複数局で録る（ルール間の競合）'), d.duplicates.map((x) => h('div', { class: 'muted' }, `${when(x.start, x.end)} ${x.title}: ` + x.stations.map((s) => `${s.station}(${s.adopted_rule})`).join(', ')))) : null,
      h('h3', {}, `一致する放送 ${d.matches.length}件`),
      d.matches.map((m) => h('div', { class: 'card' },
        h('div', { class: 'row' }, h('b', {}, when(m.start, m.end)), stationName(m.station), badge(m.status, st[m.status]),
          m.past ? badge('warn', '放送済み（タイムフリー）') : null, m.state ? badge(m.state, STATE_JA[m.state]) : null, m.ts_ng ? badge('warn', 'タイムフリー不可の可能性') : null),
        h('div', {}, m.title, m.pfm ? h('span', { class: 'muted' }, ` / ${m.pfm}`) : null),
        h('div', { class: 'muted' }, '一致: ', m.matched_by.join(', ') || '（NOT のみ）'),
        m.adopted_rule && m.status !== 'adopted' ? h('div', { class: 'muted' }, `採用: ${m.adopted_rule.name}`) : null,
        m.bundled_into ? h('div', { class: 'muted' }, `${m.status === 'bundled' ? '束ね先' : '録る局'}: ${when(m.bundled_into.start, m.bundled_into.end)} ${stationName(m.bundled_into.station)} ${m.bundled_into.title}`,
          m.reserved_by ? `（この放送も「${m.reserved_by.name}」で予約される）` : '') : null,
        bundledList(m.bundled, 'この放送1件に束ねる'),
        m.also_matched_by && m.also_matched_by.length ? h('div', { class: 'muted' }, '他の由来: ', m.also_matched_by.map((x) => x.name).join(', ')) : null,
        m.output && m.concat_head !== false ? h('div', { class: 'muted' }, '保存先: ', m.output.path, ` / artist: ${m.output.artist} / album: ${m.output.album} / title: ${m.output.title}`) : null,
        m.concat_head !== false ? keepRangeLine(m.keep_range) : null,
        m.concat ? h('div', { class: 'muted' }, m.concat_head ? `${m.concat.length}枠を連結: ` : '前の枠と連結: ', m.concat.map((c) => `${hm(c.start)}-${hm(c.end)}`).join(', ')) : null)));
  }

  const target = [`rule:${id}`];
  const save = opButton('save', target, isNew ? '確定して追加' : '確定して変更', async () => {
    if (!lastDry) throw new Error(dryState.childNodes.length ? 'dry-run の結果を待っている' : 'dry-run が通っていない');
    if (isNew) {
      await api('/api/rules', { method: 'POST', body: { rule } });
      toast('ルールを追加した'); await go('#/rules'); return;
    }
    const keep = await askKeep(lastDry.impact.removed);
    if (keep === null) return;
    await api(`/api/rules/${id}`, { method: 'PUT', body: { rule, keep } });
    toast('ルールを変更した'); await go('#/rules');
  }, { class: 'primary' });
  const del = isNew ? null : opButton('delete', target, 'ルールを削除', async () => {
    const d = await api('/api/rules/dry-run', { method: 'POST', body: { replace_id: +id, remove: true } });
    const keep = await askKeep(d.impact.removed, true);
    if (keep === null) return;
    await api(`/api/rules/${id}?keep=${keep.join(',')}`, { method: 'DELETE' });
    toast('ルールを削除した'); await go('#/rules');
  }, { class: 'danger' });

  fill($view, 
    h('h2', {}, isNew ? '新しいルール' : `ルールの編集: ${rule.name}`),
    h('div', { class: 'editor' },
      h('div', {},
        h('div', { class: 'grid2' }, inp('名前', () => rule.name, (v) => { rule.name = v; })),
        h('h3', {}, '条件'), tree,
        h('details', {}, h('summary', { class: 'muted' }, '条件を JSON で編集'), json),
        h('h3', {}, '保存先とタグ'),
        h('div', { class: 'muted' }, 'artist は放送ごとの出演者で決まる（ルールでは設定しない）。strftime 書式と {pfm} {radiko_title} {title_key} {station} {artist}（その放送の出演者） {album} {title} が使える。空欄は既定値。'),
        h('div', { class: 'grid2' }, tmpl('album', '{title_key}'), tmpl('title', '{title_key}'), tmpl('filename', '{title_key}_%Y%m%d'), tmpl('storage_dir', '{title_key}')),
        h('h3', {}, '残す範囲'),
        h('div', { class: 'muted' }, '録音した後、この範囲だけを切り出して保存する（番組の中のコーナーだけ残すときなど）。放送開始からの分で、枠を連結して録るときは連結した全体の先頭から数える。空欄なら全部残す。切り出す前の録音は重複置き場へ移し、保存期間のあいだは録音履歴から元に戻せる。'),
        h('div', { class: 'row keep-range-edit' }, '開始', keepStart, '分 〜 終了', keepEnd, '分'),
        h('h3', {}, '詳細'),
        h('div', { class: 'grid2' },
          inp('連結キー (series_key)', () => rule.series_key, (v) => { rule.series_key = v; }, { placeholder: '空なら番組名から' }),
          h('div', { class: 'field' }, '優先局（同じ放送回が複数局にあるとき、上から順に優先）',
            stationListEditor(rule.preferred_stations, changed, '優先局なし（設定の station_priority の順）')),
          inp('優先度（複数ルールが一致したとき大きい方を採用）', () => rule.priority, (v) => { rule.priority = parseInt(v || '0', 10) || 0; }, { type: 'number' }),
          check(h('input', { type: 'checkbox', checked: rule.enabled, onchange: (e) => { rule.enabled = e.target.checked; changed(); } }), '有効'),
          check(h('input', { type: 'checkbox', checked: !!rule.bundle_overlaps, onchange: (e) => { rule.bundle_overlaps = e.target.checked; changed(); } }),
            '時間が重なり同じ語に一致した放送は最長の1件に束ねる'),
          check(past, '放送済み（タイムフリー期間内）の回も録る'),
          h('label', {}, 'この時刻以降に始まる放送だけ (active_from)', af)),
        h('div', { class: 'row', style: 'margin-top:12px' }, save, del, h('button', { onclick: () => history.back() }, '戻る'))),
      h('div', {}, h('h3', {}, 'dry-run'), dryState, result)));
  tree.redraw();
}

function askKeep(removed, isDelete) {
  // 由来がなくなる予約を残すか選ぶ。null なら中止（「やめる」でも、枠の外を押して閉じても）。
  return new Promise((resolve) => {
    if (!removed.length && !isDelete) { resolve([]); return; }
    const boxes = removed.map((x) => ({ x, cb: h('input', { type: 'checkbox' }) }));
    openModal(
      h('h2', {}, isDelete ? 'ルールを削除する' : 'ルールを変更する'),
      removed.length ? h('p', {}, 'この変更で消える予約がある。残すものに印を付ける（変更前のルールを予約側に記録して残す）。') : h('p', {}, '消える予約はない。'),
      boxes.map(({ x, cb }) => h('label', { class: 'row' }, cb, `${when(x.start, x.end)} [${x.station}] ${x.title}`)),
      h('div', { class: 'row' },
        h('button', { class: 'primary', onclick: () => { resolve(boxes.filter((b) => b.cb.checked).map((b) => b.x.reservation_id).filter(Boolean)); closeModal(); } }, '確定'),
        dismissButton()));
    modalClosed = () => resolve(null);
  });
}

// ---------- おすすめ ----------
async function viewRecommend($view) {
  const list = await api('/api/recommendations');
  const KIND = { special: '特番', performer: 'よく録る出演者', genre_new: '同ジャンルの新番組' };
  fill($view, h('h2', {}, 'おすすめ'),
    h('p', { class: 'muted' }, '録音履歴から、まだ予約していない番組を提案する。'),
    list.length ? list.map((r) => {
      const p = r.program;
      return h('div', { class: 'card' },
        h('div', { class: 'row' }, badge('changed', KIND[r.kind]), h('b', {}, when(p.start, p.end)), stationName(p.station)),
        h('div', { class: 'item', onclick: () => showProgram(p) }, p.title, p.pfm ? h('span', { class: 'muted' }, ` / ${p.pfm}`) : null),
        r.other_stations.length ? h('div', { class: 'muted' }, '同じ放送回: ', r.other_stations.map((o) => `${stationName(o.station)} ${when(o.start, o.end)}`).join(' / ')) : null,
        h('div', { class: 'muted' }, '根拠: ', r.reason),
        h('ul', { class: 'muted' }, r.evidence.map((e) => h('li', {}, `${when(e.start)} ${e.title}`))),
        h('div', { class: 'row' }, onceButton(p), h('button', { onclick: () => go(`#/rules/new?station=${p.station}&start=${p.start}&end=${p.end}`) }, '毎回録音（ルールを作る）')));
    }) : h('p', { class: 'muted' }, '提案はない（録音履歴がたまると出る）'));
}

// ---------- 履歴 ----------
function tagLine(t, label) {
  // 設定したタグ（以前の履歴には記録がない）
  if (!t || !Object.keys(t).length) return null;
  return h('div', { class: 'muted' }, `${label}: ` + ['artist', 'album', 'title'].map((k) => `${k}: ${t[k] || '（空）'}`).join(' / '));
}

// 録音履歴の操作の対象（録音ごと）
function recTargets(items) { return items.map((x) => `rec:${x.id}`); }

// 内容による集約の記録（history.dedupe）
function dedupeInfo(x) {
  const d = x.dedupe || {};
  const pct = (v) => (v == null ? '-' : `${Math.round(v * 1000) / 10}%`);
  const why = (e) => e && e.method === 'manual' ? `根拠: 録音履歴から手動で集約（選んだ録音 ${(e.selected || []).map((i) => '#' + i).join(', ')}）`
    : e ? `根拠: 先頭${e.thresholds ? e.thresholds.compare_seconds : '?'}秒の音声指紋 ビット誤り率 ${pct(e.ber)}（しきい値 ${pct(e.thresholds && e.thresholds.max_ber)}）、一致ブロック ${pct(e.match_ratio)}（${e.blocks}ブロック）、ずれ ${e.offset_seconds}秒、長さ ${(e.durations_seconds || []).join(' / ')}秒` : '';
  if (d.state === 'merged' || d.state === 'duplicate') {
    const deleted = d.state === 'merged' && x.deleted && x.deleted.at;
    const undo = opButton('unmerge', recTargets([x]), '集約を取り消す', async () => {
      await api(`/api/history/${x.id}/restore-duplicate`, { method: 'POST' }); toast('元に戻した');
    }, { refresh: true });
    return h('div', { class: 'card' },
      h('div', {}, badge('changed', '重複として集約'), ` 履歴 #${d.into}（${stationName(d.into_station)} ${when(d.into_start)}）に残した`),
      h('div', { class: 'muted' }, why(d.evidence)),
      h('div', { class: 'muted' }, `残す方の決め方: ${d.keep_order}`),
      h('div', { class: 'muted' }, d.state === 'merged' ? `ファイル: ${d.original_path} → ${d.moved_to}` : 'ファイルは動かしていない（action: report）'),
      deleted ? h('div', { class: 'muted' }, '重複ファイルを削除したので、集約は取り消せない。') : h('div', { class: 'row' }, undo));
  }
  const parts = [];
  if (d.state === 'kept') parts.push(h('div', {}, badge('ok', '重複を集約して残した'), ' ', d.merged.map((m) => `#${m.id} ${stationName(m.station)} ${when(m.start)}`).join(' / ')));
  if (d.state === 'restored') parts.push(h('div', { class: 'muted' }, `集約を取り消した（${when(d.restored_at)}）`));
  const diff = (d.comparisons || []).filter((c) => !c.same);
  if (diff.length) parts.push(h('div', { class: 'muted' }, '内容が別と判定: ', diff.map((c) => `#${c.with} ${stationName(c.station)}（${c.error ? '比較できない' : `${c.reason}、誤り率 ${pct(c.ber)}`}）`).join(' / ')));
  if (d.error) parts.push(h('div', { class: 'muted' }, '集約の判定でエラー: ', d.error));
  return parts.length ? parts : null;
}

// 再録音（タイムフリーの聴取期限内）。予約を予約中に戻すだけで、録音は通常の予約と同じに行われる
function rerecordInfo(x) {
  const r = x.rerecord || {};
  if (r.pending) {
    return h('div', { class: 'row' }, badge('scheduled', '再録音を予約済み'),
      h('span', { class: 'muted' }, `${(() => { const t = r.next_attempt_at || r.record_at; return META && t <= META.now ? '次の確認で録音' : `録音 ${when(t)} 以降`; })()} / 期限 ${when(r.deadline)}`));
  }
  if (!r.available) return r.reason && !r.reason.includes('期限') ? h('div', { class: 'muted' }, r.reason) : null;
  const b = opButton('rerecord', recTargets([x]), '再録音', () => openModal(
    h('h2', {}, '再録音する'),
    h('p', {}, `${when(x.start, x.end)} ${stationName(x.station)} ${x.title}`),
    h('p', { class: 'muted' }, `タイムフリーの聴取期限（${when(r.deadline)}）までに録音する。失敗したら期限まで通常の予約と同じく再試行する。`),
    h('p', { class: 'muted' }, x.status === 'success' && x.filepath && !(x.deleted || {}).at ? `前の録音（${x.filepath}）は消さずに残す。同じ名前のファイルがあれば別の名前で保存する。` : '保存先は前回と同じ（一致するルールがあればそのルールの設定）。'),
    h('div', { class: 'row' },
      opButton('rerecord', recTargets([x]), '再録音を予約', async (btn) => {
        await api(`/api/history/${x.id}/rerecord`, { method: 'POST' }); closeModal(btn); toast('再録音を予約した');
      }, { class: 'primary', refresh: true }),
      dismissButton())));
  return h('div', { class: 'row' }, b, h('span', { class: 'muted' }, `期限 ${when(r.deadline)}`));
}

// 録音ファイルの削除の記録（history.deleted）。削除した録音は履歴に残し、削除したことを表示する
function deletedInfo(x) {
  const del = x.deleted || {};
  if (!del.at) return null;
  const byWhom = del.by === 'user' ? '手動で削除' : del.by === 'concat_undo' ? '連結を取り消して削除' : `重複の保存期間（${META && META.quarantine_days != null ? META.quarantine_days + '日' : 'quarantine_days'}）を過ぎて削除`;
  return h('div', { class: 'deleted' }, badge('failed', '録音ファイルを削除済み'), ` ${when(del.at)} に${byWhom}した`,
    del.path ? h('div', { class: 'muted' }, `削除したファイル: ${del.path}`) : null);
}

// 録音ファイルを削除する（確認してから）。消すのは今のファイル（audio.path。重複として移したものは重複置き場）
function askDeleteFile(x) {
  const a = x.audio || {};
  const d = x.dedupe || {};
  const ok = opButton('delete', recTargets([x]), '削除する', async (btn) => {
    await api(`/api/history/${x.id}/delete-file`, { method: 'POST' }); closeModal(btn); toast('録音ファイルを削除した');
  }, { class: 'danger', refresh: true });
  openModal(
    h('h2', {}, '録音ファイルを削除する'),
    h('p', {}, `#${x.id} ${when(x.start, x.end)} ${stationName(x.station)} ${x.title}`),
    h('p', {}, `削除するファイル: ${a.path}`),
    d.state === 'merged' ? h('p', { class: 'muted' }, `重複置き場のファイル。残した録音（履歴 #${d.into}）は削除しない。削除すると集約を取り消せなくなる。`) : null,
    ((x.concat || {}).sources || []).length ? h('p', { class: 'muted' }, `連結した元の録音（${x.concat.sources.map((m) => '#' + m.id).join(', ')}）のファイルは削除しない（重複置き場に残り、連結を取り消せば元の場所に戻る）。`) : null,
    d.state === 'kept' ? h('p', { class: 'muted' }, `この録音に集約した重複（${d.merged.map((m) => '#' + m.id).join(', ')}）のファイルは削除しない（重複置き場に残り、保存期間を過ぎると削除される）。`) : null,
    (x.uncut || {}).available ? h('p', { class: 'muted' }, '切り出す前の録音は削除しない（重複置き場に残り、「切り出しを元に戻す」で戻せる）。') : null,
    h('p', {}, '削除したファイルは元に戻せない。履歴は残り、削除したことが表示される。'),
    h('div', { class: 'row' }, ok, dismissButton()));
}

// 録音の再生。<audio> は Authorization ヘッダーを付けられないので token はクエリで渡す。
// サーバーは Range に対応するのでシークできる。押すまでプレーヤーを作らない（一覧で一斉に読み込まない）
// kind: 'audio'（録音ファイル） / 'original'（切り出した録音の、切り出す前の元のファイル）
function audioSrc(x, kind) {
  const token = localStorage.getItem('api_token');
  // ブラウザは同じ URL の音声を使い回す。切り出し・トリム・元に戻すで中身が変わったら別の URL にする（v はサーバーでは使わない）
  const c = x.cut || {};
  const v = [c.made_at, c.undone_at, c.trim && c.trim.start, c.trim && c.trim.end].join('_');
  return `/api/history/${x.id}/${kind}?` + new URLSearchParams({ v, ...(token ? { token } : {}) });
}
function audioInfo(x) {
  const a = x.audio || {};
  const orig = x.original || {};
  const why = !a.available && x.status === 'success' && a.reason && !(x.deleted || {}).at ? h('div', { class: 'muted' }, '再生できない: ', a.reason) : null;
  if (!a.available && !orig.available) return why;
  const moved = (x.dedupe || {}).state === 'merged';
  const slot = h('div', {});      // プレーヤーは録音ごとに1つ。もう一方を押すと入れ替わる
  const play = (kind, label) => {
    slot.querySelectorAll('audio').forEach((p) => p.pause());
    const player = h('audio', { controls: true, preload: 'metadata', src: audioSrc(x, kind), class: 'player' });
    // ファイルがなくなっていれば、一覧を今の状態に描き直す（再生できないボタンを残さない）
    player.onerror = () => { toast('再生できない（ファイルが動かされたか、トークンが違う）'); refreshPage('/history'); };
    fill(slot, h('div', { class: 'muted' }, `再生中: ${label}`), player);
    player.play().catch(() => {});
  };
  const label = moved ? '再生（重複置き場のファイル）' : '再生';
  const t = x.trim || {};
  return h('div', {}, why, h('div', { class: 'row' },
    a.available ? h('button', { onclick: () => play('audio', orig.available ? '切り出し版' : '録音ファイル') }, label) : null,
    orig.available ? h('button', { title: `切り出す前の録音を再生する（重複置き場: ${orig.path}）`, onclick: () => play('original', 'オリジナル版（切り出す前）') }, 'オリジナル版再生') : null,
    a.available ? opButton('trim', recTargets([x]), 'トリム', () => openTrim(x),
      { enabled: () => !!t.available, title: t.available ? '聞きながら前後の位置を決めて切り出す' : `トリムできない: ${t.reason}` }) : null,
    a.available ? opButton('delete', recTargets([x]), moved ? '重複ファイルを削除' : '録音ファイルを削除', () => askDeleteFile(x),
      { class: 'danger', title: 'この録音のファイルを削除する（履歴は残る）' }) : null), slot);
}

// トリム。基準のファイル（切り出した録音ならオリジナル、そうでなければ録音ファイル）を聞きながら前後の位置を決めて切り出す。
// 位置はすべて基準のファイルの先頭からの秒で、0.1秒単位（表示どおりの値を送る）
const TRIM_AROUND = 30;    // 「範囲の前後だけ」で見せる、範囲の外側の秒数
const TRIM_LISTEN = 5;     // 境目の前後を聞く秒数
const TRIM_MIN = 1;
function secText(s) {
  const t = Math.round(s * 10);
  return `${Math.floor(t / 600)}:${String(Math.floor((t % 600) / 10)).padStart(2, '0')}.${t % 10}`;
}
// 「43:05.2」「1:03:05」「2585.2」（秒）を秒にする。読めなければ NaN
function parseSec(v) {
  const m = v.trim().match(/^(?:(?:(\d+):)?(\d+):)?(\d+(?:\.\d+)?)$/);
  if (!m || (m[2] !== undefined && +m[3] >= 60) || (m[1] !== undefined && +m[2] >= 60)) return NaN;
  return (+m[1] || 0) * 3600 + (+m[2] || 0) * 60 + +m[3];
}
async function openTrim(x) {
  const t = await api(`/api/history/${x.id}/trim`);
  document.querySelectorAll('audio').forEach((p) => p.pause());
  const total = t.seconds;
  const range = { start: t.start, end: t.end };
  let whole = !t.original;     // 切り出してあれば、今の範囲の前後だけを見せて始める
  let stopAt = null;
  const audio = h('audio', { preload: 'metadata', src: audioSrc(x, t.original ? 'original' : 'audio') });
  audio.onerror = () => { if (audio.getAttribute('src')) toast('再生できない（ファイルが動かされたか、トークンが違う）'); };

  const problem = () => {
    if (Number.isNaN(range.start) || Number.isNaN(range.end)) return '位置は 分:秒（例 43:05.2）か秒で入力する';
    if (range.end > total + 0.05) return `終了が録音の長さ（${secText(total)}）を超える`;
    if (range.end - range.start < TRIM_MIN) return `終了は開始より${TRIM_MIN}秒以上後にする`;
    if (!t.original && range.start < 0.05 && range.end >= total - 0.1) return '範囲が録音の全体。前後の位置を決める';
    return '';
  };
  const view = () => {         // つまみで動かせる範囲
    const ok = range.end > range.start;
    return whole || !ok ? [0, total] : [Math.max(0, range.start - TRIM_AROUND), Math.min(total, range.end + TRIM_AROUND)];
  };

  // 再生
  const pos = h('b', { id: 'trim-pos' });
  const seek = h('input', { type: 'range', step: '0.1', id: 'trim-seek', 'aria-label': '再生位置' });
  const keep = h('div', { class: 'trim-keep' });
  const lo = h('span', { class: 'muted' });
  const hi = h('span', { class: 'muted' });
  const playBtn = h('button', { id: 'trim-play', onclick: () => { if (audio.paused) play(audio.currentTime, null); else audio.pause(); } });
  const play = (from, to) => {
    if (Math.abs(audio.currentTime - from) > 0.001) audio.currentTime = from;
    stopAt = to;
    audio.play().catch((e) => { if (e.name !== 'AbortError') toast('再生できない: ' + e.message); });
  };
  const jump = (s) => { stopAt = null; audio.currentTime = Math.min(total, Math.max(0, s)); };
  const paintPos = () => {
    pos.textContent = secText(audio.currentTime);
    seek.value = audio.currentTime;
    playBtn.textContent = audio.paused ? '▶ 再生' : '⏸ 一時停止';
  };
  const tick = () => {
    if (stopAt !== null && audio.currentTime >= stopAt) { const at = stopAt; stopAt = null; audio.pause(); audio.currentTime = at; }
    paintPos();
    if (!audio.paused && audio.isConnected) requestAnimationFrame(tick);
  };
  for (const ev of ['play', 'pause', 'timeupdate', 'seeked', 'loadedmetadata']) audio.addEventListener(ev, ev === 'play' ? tick : paintPos);
  audio.addEventListener('timeupdate', () => { if (stopAt !== null) tick(); });   // 裏のタブでは requestAnimationFrame が止まる
  seek.addEventListener('input', () => jump(+seek.value));

  // 範囲
  const fields = {};
  const status = h('div', { id: 'trim-status' });
  const zoom = h('button', { onclick: () => { whole = !whole; paint(); } });
  const paint = (typing) => {
    for (const k of ['start', 'end']) if (k !== typing && !Number.isNaN(range[k])) fields[k].value = secText(range[k]);
    const [a, b] = view();
    seek.min = a; seek.max = b;
    lo.textContent = secText(a); hi.textContent = secText(b);
    const why = problem();
    const pct = (s) => `${Math.min(100, Math.max(0, ((s - a) / (b - a)) * 100))}%`;
    keep.hidden = !(range.end > range.start);
    keep.style.left = pct(range.start);
    keep.style.right = `calc(100% - ${pct(range.end)})`;
    zoom.textContent = whole ? '範囲の前後だけを表示' : '全体を表示（範囲を広げる）';
    fill(status, why ? h('span', { class: 'trim-bad' }, why) : `残す長さ ${secText(range.end - range.start)}（全体 ${secText(total)}）`);
    around.forEach((btn) => { btn.disabled = !(range.end > range.start); });
    paintOp(ok);
    paintPos();
  };
  const set = (k, s) => { range[k] = Math.round(Math.min(total, Math.max(0, s)) * 10) / 10; paint(); };
  const edge = (k, label) => {
    const input = h('input', { name: `trim_${k}`, class: 'trim-time', inputmode: 'text', autocomplete: 'off', 'aria-label': `${label}（分:秒）` });
    input.addEventListener('input', () => { range[k] = parseSec(input.value); paint(k); });
    input.addEventListener('change', () => paint());
    fields[k] = input;
    const nudge = (d) => h('button', { title: `${label}を${Math.abs(d)}秒${d < 0 ? '前' : '後'}へ`, 'data-nudge': `${k}${d > 0 ? '+' : ''}${d}`,
      onclick: () => { if (!Number.isNaN(range[k])) set(k, range[k] + d); } }, `${d > 0 ? '+' : '−'}${Math.abs(d)}秒`);
    return h('div', { class: 'row' }, h('b', {}, label), nudge(-1), nudge(-0.1), input, nudge(0.1), nudge(1),
      h('button', { onclick: () => set(k, audio.currentTime) }, `現在位置を${label}に設定`));
  };
  const L = TRIM_LISTEN;
  const around = [
    h('button', { onclick: () => play(Math.max(0, range.start - L), range.start + L) }, '開始の前後'),
    h('button', { onclick: () => play(range.start, range.end) }, '開始から'),
    h('button', { onclick: () => play(Math.max(range.start, range.end - L), range.end) }, '終了の直前'),
    h('button', { onclick: () => play(Math.max(0, range.end - L), Math.min(total, range.end + L)) }, '終了の前後'),
  ];
  const ok = opButton('trim', recTargets([x]), 'この範囲で切り出す', async (btn) => {
    audio.pause();
    await api(`/api/history/${x.id}/trim`, { method: 'POST', body: { start: range.start, end: range.end, base: t.base } });
    closeModal(btn); toast('トリムした');
  }, { class: 'primary', refresh: true, enabled: () => !problem() });
  const step = (d) => h('button', { onclick: () => jump(audio.currentTime + d) }, `${d > 0 ? '+' : '−'}${Math.abs(d)}秒`);
  openModal(
    h('h2', {}, 'トリム'),
    h('p', {}, `#${x.id} ${when(x.start, x.end)} ${stationName(x.station)} ${x.title}`),
    h('p', { class: 'muted' }, t.original ? '切り出す前の録音（オリジナル）を聞きながら、今の範囲を調整する。範囲の外へ広げることもできる。'
      : '録音の全体から、残す範囲を決める。'),
    audio,
    h('div', { class: 'trim-bar' }, keep), seek,
    h('div', { class: 'row trim-ends' }, lo, zoom, hi),
    h('div', { class: 'row' }, playBtn, step(-5), step(-1), pos, step(1), step(5)),
    h('div', { class: 'row' }, h('span', { class: 'muted' }, '範囲を聞く:'), around),
    edge('start', '開始'), edge('end', '終了'), status,
    h('p', { class: 'muted' }, `適用すると ${t.filepath} を置き換える（タグはそのまま）。${t.original ? 'オリジナルは重複置き場に残る' : `今のファイルはオリジナルとして重複置き場（${t.quarantine_dir}）へ移す`}`
      + `${t.quarantine_days ? `（最後に切り出してから${t.quarantine_days}日後に削除）` : '（削除しない）'}。それまでは「切り出しを元に戻す」で切り出す前に戻せる。`),
    h('div', { class: 'row' }, ok, dismissButton()));
  modalClosed = () => { audio.pause(); audio.removeAttribute('src'); audio.load(); };
  jump(range.start);
  paint();
}

// 選んだ録音を同じ内容として集約する（残す1件を選ぶ。ほかは重複として移す）
// 集約済みの録音は、集約した先（残した録音）のまとまりとして扱う（サーバーの dedupe.Deduper.group_head と同じ）
function askMerge(items) {
  const AUTO = 'auto';
  const groups = new Map();
  for (const x of items) {
    const d = x.dedupe || {};
    const into = d.state === 'merged' || d.state === 'duplicate' ? d.into : null;
    const id = into ?? x.id;
    if (!groups.has(id)) groups.set(id, { id, head: null, members: [] });
    const g = groups.get(id);
    if (into == null) g.head = x; else g.members.push(x);
    if (into != null && !g.head) g.into = { station: d.into_station, start: d.into_start };
  }
  const label = (g) => {
    const head = g.head ? `#${g.id} ${when(g.head.start, g.head.end)} ${stationName(g.head.station)} ${g.head.title}`
      : `#${g.id} ${when(g.into.start)} ${stationName(g.into.station)}`;
    return g.members.length ? `${head}（集約済みの ${g.members.map((m) => '#' + m.id).join(', ')} を含むまとまり）` : head;
  };
  const list = [...groups.values()];
  if (list.length < 2) {
    openModal(h('h2', {}, '同じ内容として集約する'),
      h('p', {}, `選んだ録音はすべて既に #${list[0].id} にまとまっている。ほかの録音も選ぶ。`),
      h('div', { class: 'row' }, dismissButton('閉じる')));
    return;
  }
  // 残す録音には各まとまりの代表を選ぶ（集約済みの録音を選んでも、その代表を残すのと同じ）
  const radios = [{ v: AUTO, label: '自動で決める（局の順位 → 長い方 → 先の録音）' },
    ...list.map((g) => ({ v: String(g.head ? g.id : g.members[0].id), label: label(g) }))]
    .map((o, i) => ({ ...o, el: h('input', { type: 'radio', name: 'keep', value: o.v, checked: i === 0 }) }));
  const ok = opButton('merge', ['merge', ...recTargets(items)], '集約する', async (btn) => {
    const v = radios.find((r) => r.el.checked).v;
    const r = await api('/api/history/merge', { method: 'POST', body: { ids: items.map((x) => x.id), ...(v === AUTO ? {} : { keep: +v }) } });
    closeModal(btn); toast(`#${r.kept.id} を残して ${r.merged.length}件を集約した`);
  }, { class: 'primary', refresh: true });
  openModal(
    h('h2', {}, '同じ内容として集約する'),
    h('p', {}, `選んだ ${items.length}件（${list.length}つのまとまり）のうち1つを残し、ほかを重複として扱う。`),
    list.some((g) => g.members.length) ? h('p', { class: 'muted' }, '集約済みの録音は、集約した先のまとまりごと集約する（まとまりの中の録音もすべて残した方へ付け替える）。') : null,
    h('p', { class: 'muted' }, META && META.dedupe_action === 'report' ? 'ファイルは動かさず、履歴に重複として記録する（action: report）。'
      : '重複のファイルは削除せず重複置き場へ移す（保存期間を過ぎたら削除）。それまでは「集約を取り消す」で戻せる。'),
    h('div', {}, '残す録音:'),
    radios.map((r) => h('label', { class: 'row' }, r.el, r.label)),
    h('div', { class: 'row' }, ok, dismissButton()));
}

// 連結（history.concat）。集約（同じ内容の重複を1つにまとめる）とは別の操作で、別の部分の録音を
// 開始時刻の順につないで1つのファイルにする。元のファイルは重複置き場へ移し、取り消せば元に戻る
const CONCAT_METHOD = { copy: 'そのままつないだ（形式が同じ）', reencode: '先頭の録音の形式に揃えて再エンコードした' };
function fmtLabel(f) { return f ? `${f.codec} ${f.sample_rate}Hz ${f.channels === 1 ? 'モノラル' : f.channels === 2 ? 'ステレオ' : f.channels + 'ch'}` : ''; }
function quarantineNote(p) {
  const days = p && p.quarantine_days != null ? p.quarantine_days : (META && META.quarantine_days);
  return `元のファイルは削除せず重複置き場（${p && p.quarantine_dir ? p.quarantine_dir : 'quarantine_dir'}）へ移す` +
    (days ? `（${days}日後に削除）` : '（削除しない）') + '。それまでは「連結を取り消す」で元に戻せる。';
}

async function askConcat(items) {
  const p = await api('/api/history/concat/preview', { method: 'POST', body: { ids: items.map((x) => x.id) } });
  const ok = opButton('concat', ['concat', ...recTargets(items)], `${p.order.length}件を連結する`, async (btn) => {
    const r = await api('/api/history/concat', { method: 'POST', body: { ids: items.map((x) => x.id) } });
    closeModal(btn); toast(`${r.concat.sources.length}件を連結した（履歴 #${r.id}）`);
  }, { class: 'primary', refresh: true });
  const t = p.tags || {};
  openModal(
    h('h2', {}, '選んだ録音を連結する'),
    h('p', { class: 'muted' }, '別の部分の録音を開始時刻の順につないで1つのファイルにする（同じ内容の重複をまとめる「集約」とは別の操作）。'),
    h('div', {}, `つなぐ順（開始時刻順）:`),
    h('ol', {}, p.order.map((o) => h('li', {}, `#${o.id} ${when(o.start, o.end)} ${stationName(o.station)} ${o.title}`,
      h('div', { class: 'muted' }, `${o.filepath}（${fmtLabel(o.format)}）`)))),
    h('div', {}, '連結後（先頭の録音に合わせる）:'),
    h('ul', {},
      h('li', {}, `保存先: ${p.filepath}`),
      h('li', {}, ['album', 'title', 'artist'].map((k) => `${k}: ${t[k] || '（空）'}`).join(' / ')),
      h('li', {}, p.method === 'copy' ? `形式: ${fmtLabel(p.format)}（そのままつなぐ）` : `形式が違うので、先頭の録音の形式（${fmtLabel(p.format)}）に揃えて再エンコードする（時間がかかる）`)),
    h('p', { class: 'muted' }, quarantineNote(p)),
    h('p', { class: 'muted' }, '録音履歴には連結した1件だけを出す。失敗したら元のファイル・履歴は変えない。'),
    h('div', { class: 'row' }, ok, dismissButton()));
}

function concatInfo(x) {
  const c = x.concat || {};
  if (!c.sources || !c.sources.length) return null;
  const u = (x.join || {}).undo || {};
  const undo = opButton('undo-concat', recTargets([x]), '連結を取り消す', () => {
    const ok = opButton('undo-concat', recTargets([x]), '取り消す', async (btn) => {
      await api(`/api/history/${x.id}/undo-concat`, { method: 'POST' }); closeModal(btn); toast('連結を取り消した');
    }, { class: 'primary', refresh: true });
    openModal(h('h2', {}, '連結を取り消す'),
      h('p', {}, `#${x.id} ${when(x.start, x.end)} ${stationName(x.station)} ${x.title}`),
      h('div', {}, '元の録音を元の場所に戻す:'),
      h('ul', {}, c.sources.map((s) => h('li', {}, `#${s.id} ${when(s.start, s.end)} ${stationName(s.station)} ${s.title}`, h('div', { class: 'muted' }, `${s.moved_to} → ${s.filepath}`)))),
      h('p', { class: 'muted' }, `連結したファイル（${x.filepath}）は削除する。録音履歴には元の録音が戻る（もう一度連結もできる）。`),
      h('div', { class: 'row' }, ok, dismissButton()));
  });
  return h('div', { class: 'card' },
    h('div', {}, badge('changed', `${c.sources.length}件を連結`), ` ${when(c.made_at)} に連結した（${CONCAT_METHOD[c.method] || c.method}）`),
    h('ol', { class: 'muted' }, c.sources.map((s) => h('li', {}, `#${s.id} ${when(s.start, s.end)} ${stationName(s.station)} ${s.title}`))),
    h('div', { class: 'muted' }, `元のファイルは重複置き場: ${c.sources.map((s) => s.moved_to).join(' / ')}`),
    u.available ? h('div', { class: 'row' }, undo) : h('div', { class: 'muted' }, '連結を取り消せない: ', u.reason));
}

// 切り出し（history.cut。ルールの残す範囲・トリム）。切り出せなければ全部残し、理由を出す
function cutInfo(x) {
  const c = x.cut || {};
  const kept = c.trim ? `トリム ${secText(c.trim.start)}〜${secText(c.trim.end)}` : c.range ? `残す範囲 ${rangeText(c.range)}` : '';
  if (c.reason) return h('div', { class: 'muted' }, badge('warn', '切り出していない'), ` 残す範囲 ${rangeText(c.range)}: ${c.reason}。録音は全部残した`);
  if (!c.made_at) return null;
  if (c.undone_at) return h('div', { class: 'muted' }, `${kept} の切り出しを元に戻した（${when(c.undone_at)}）`);
  const u = x.uncut || {};
  const undo = opButton('undo-cut', recTargets([x]), '切り出しを元に戻す', () => {
    const ok = opButton('undo-cut', recTargets([x]), '元に戻す', async (btn) => {
      await api(`/api/history/${x.id}/undo-cut`, { method: 'POST' }); closeModal(btn); toast('切り出す前の録音に戻した');
    }, { class: 'primary', refresh: true });
    openModal(h('h2', {}, '切り出しを元に戻す'),
      h('p', {}, `#${x.id} ${when(x.start, x.end)} ${stationName(x.station)} ${x.title}`),
      h('p', {}, `切り出す前の録音を元の場所に戻す: ${c.moved_to} → ${x.filepath}`),
      h('p', { class: 'muted' }, '切り出したファイルは削除する。'),
      h('div', { class: 'row' }, ok, dismissButton()));
  });
  const min = (s) => `${Math.round(s / 6) / 10}分`;
  return h('div', { class: 'card' },
    h('div', {}, badge('changed', kept), ` を切り出した（${min(c.seconds[0])} → ${min(c.seconds[1])}）`),
    h('div', { class: 'muted' }, c.original_deleted ? `切り出す前の録音は${when(c.original_deleted.at)}に削除した（重複置き場の保存期間）` : `切り出す前の録音は重複置き場: ${c.moved_to}`),
    u.available ? h('div', { class: 'row' }, undo) : c.original_deleted ? null : h('div', { class: 'muted' }, '元に戻せない: ', u.reason));
}

// 録音履歴の表示件数の選択肢（先頭が既定）
const HISTORY_LIMITS = [10, 50, 100, 200];

async function viewHistory($view) {
  const q = params();
  const status = q.status || '';
  const limit = HISTORY_LIMITS.includes(+q.limit) ? +q.limit : HISTORY_LIMITS[0];
  const link = (o) => '#/history?' + new URLSearchParams({ ...(status ? { status } : {}), limit, ...o }).toString();
  const list = await api(`/api/history?limit=${limit}` + (status ? `&status=${status}` : ''));
  const picked = new Set();
  const byId = new Map(list.map((x) => [x.id, x]));
  const chosen = () => list.filter((x) => picked.has(x.id));
  const mergeBtn = opButton('merge', ['merge'], '選んだ録音を同じ内容として集約', () => askMerge(chosen()),
    { title: '同じ内容の録音のうち1つを残し、ほかを重複として重複置き場へ移す', enabled: () => picked.size >= 2 && chosen().every((x) => x.mergeable) });
  const concatBtn = opButton('concat', ['concat'], '選んだ録音を連結', () => askConcat(chosen()),
    { title: '選んだ録音を開始時刻の順につないで1つのファイルにする', enabled: () => picked.size >= 2 && chosen().every((x) => (x.join || {}).available) });
  const count = h('span', { class: 'muted' }, '');
  const update = () => {
    const xs = [...picked].map((i) => byId.get(i));
    const noMerge = xs.filter((x) => !x.mergeable);
    const noJoin = xs.filter((x) => !(x.join || {}).available);
    paintOp(mergeBtn);
    paintOp(concatBtn);
    const why = noJoin.length ? ` / 連結できない: ${noJoin.map((x) => `#${x.id}（${x.join.reason}）`).join('、')}` : '';
    const whyM = noMerge.length ? ` / 集約できない: ${noMerge.map((x) => `#${x.id}`).join('、')}` : '';
    count.textContent = picked.size ? `${picked.size}件を選択${why}${whyM}` : '集約・連結する録音を2件以上選ぶ';
  };
  update();
  fill($view, h('h2', {}, '録音履歴'),
    h('div', { class: 'row' }, h('select', { onchange: (e) => go(link({ status: e.target.value })) },
      h('option', { value: '', selected: !status }, 'すべて'), h('option', { value: 'success', selected: status === 'success' }, '成功'), h('option', { value: 'failed', selected: status === 'failed' }, '失敗')),
      h('select', { title: '表示する件数（新しい順）', onchange: (e) => go(link({ limit: e.target.value })) },
        HISTORY_LIMITS.map((n) => h('option', { value: n, selected: n === limit }, `直近${n}件`))),
      mergeBtn, concatBtn, count),
    list.length ? list.map((x) => {
      const j = x.join || {};
      const mergeTitle = !x.mergeable ? '集約には選べない' : (x.dedupe || {}).into != null && ['merged', 'duplicate'].includes(x.dedupe.state) ? `同じ内容として集約する録音に選ぶ（集約先の #${x.dedupe.into} のまとまりとして集約する）` : '同じ内容として集約する録音に選ぶ';
      const joinTitle = j.available ? '連結する録音に選ぶ' : `連結には選べない: ${j.reason}`;
      const cb = x.mergeable || j.available ? h('input', { type: 'checkbox', title: `${mergeTitle} / ${joinTitle}`, onchange: (e) => { if (e.target.checked) picked.add(x.id); else picked.delete(x.id); update(); } }) : null;
      return h('div', { class: 'card' },
        h('div', { class: 'row' }, cb, h('span', { class: 'muted' }, `#${x.id}`), badge(x.status, x.status === 'success' ? '成功' : '失敗'), h('b', {}, when(x.start, x.end)), stationName(x.station), h('span', { class: 'muted' }, `${x.attempts}回試行`),
          x.previous_id ? h('span', { class: 'badge changed' }, `再録音（前回 #${x.previous_id}）`) : null,
          (x.deleted || {}).at ? badge('failed', 'ファイル削除済み') : null),
        h('div', {}, x.title),
        h('div', { class: 'muted' }, `ルール: ${x.rule_name} / 完了: ${when(x.finished_at)}`),
        tagLine(x.tags, x.status === 'success' ? 'タグ' : '設定する予定だったタグ'),
        x.filepath ? h('div', { class: 'muted' + ((x.deleted || {}).at ? ' struck' : '') }, x.filepath) : null,
        x.reason ? h('div', { class: 'muted' }, '理由: ', x.reason) : null,
        x.parts.length > 1 && !(x.concat || {}).sources ? h('div', { class: 'muted' }, `${x.parts.length}枠を連結して録音`) : null,
        x.status === 'success' && !x.mergeable && !j.available && !(x.deleted || {}).at ? h('div', { class: 'muted' }, '集約・連結に選べない: ', j.reason) : null,
        deletedInfo(x),
        audioInfo(x),
        cutInfo(x),
        concatInfo(x),
        dedupeInfo(x),
        rerecordInfo(x));
    }) : h('p', { class: 'muted' }, '履歴はない'));
}

// ---------- 状態 ----------
// 時刻までの残り（now・at はどちらもサーバーの時刻）
function remaining(now, at) {
  const min = Math.max(1, Math.round((dt(at) - dt(now)) / 60000));
  return min < 60 ? `あと約${min}分` : `あと約${Math.round(min / 60)}時間`;
}
// 次回の番組表取得。状態の判定はサーバー（/api/health の fetch.next）が行い、ここは言葉にするだけ
function nextFetch(s) {
  const n = s.fetch.next;
  const was = n.at ? `（予定 ${when(n.at)}）` : '（まだ取得していない）';
  return {
    running: () => `取得中（${when(n.started_at)} 開始）`,
    scheduled: () => `${when(n.at)}（${remaining(s.now, n.at)}）`,
    due: () => `まもなく${was}`,
    waiting: () => `録音が終わり次第${was}`,
    stopped: () => `未定。スケジューラが動いていない${was}`,
  }[n.state]();
}
async function viewStatus($view) {
  const s = await api('/api/health');
  const f = s.fetch.last || {};
  const fetchBtn = opButton('fetch', ['fetch'], '今すぐ番組表を取得', async () => { const r = await api('/api/fetch', { method: 'POST' }); toast(r.started ? '取得を始めた（局数が多いと数分かかる）' : '取得中'); }, { refresh: true });
  const errs = Object.entries(f.errors || {});
  fill($view, h('h2', {}, '状態'),
    h('div', { class: 'card' }, h('h3', {}, '番組表取得 ', badge(s.fetch.ok ? 'ok' : 'ng', s.fetch.ok ? '正常' : '要確認')),
      h('div', {}, '最終成功: ', s.fetch.last_success ? when(s.fetch.last_success) : 'なし'),
      h('div', { id: 'next-fetch' }, '次回予定: ', nextFetch(s)),
      f.finished_at ? h('div', { class: 'muted' }, `前回: ${when(f.finished_at)} / ${f.ok}/${f.stations} 局成功`) : null,
      errs.length ? h('ul', {}, errs.map(([k, v]) => h('li', { class: 'muted' }, `${k}: ${v}`))) : null,
      h('div', {}, `保持している番組: ${s.programs}件`), h('div', { class: 'row' }, fetchBtn)),
    h('div', { class: 'card' }, h('h3', {}, 'スケジューラ ', badge(s.scheduler.ok ? 'ok' : 'ng', s.scheduler.ok ? '正常' : '要確認')),
      h('div', {}, '最終動作: ', s.scheduler.heartbeat ? when(s.scheduler.heartbeat) : 'なし'),
      s.scheduler.last_error ? h('div', { class: 'muted' }, 'エラー: ', s.scheduler.last_error.error) : null),
    h('div', { class: 'card' }, h('h3', {}, '予約'),
      h('div', { class: 'row' }, Object.entries(s.reservations).map(([k, v]) => badge(k, `${STATE_JA[k]} ${v}`)))),
    s.stale_rules.length ? h('div', { class: 'card' }, h('h3', {}, '止まっているかもしれないルール'),
      s.stale_rules.map((r) => h('div', { class: 'item', onclick: () => go(`#/rules/${r.id}`) }, `${r.name}（最終録音 ${when(r.last_recorded_at)}、予約なし）`))) : null);
  // 取得中は、この表示が残っているあいだ描き直す（終わったのに「取得中」のままにしない）
  if (s.fetch.next.state === 'running') setTimeout(() => { if ($view.isConnected) refreshPage('/status'); }, 3000);
}

// ---------- ルーター ----------
// 画面は呼ぶたびに新しいページ要素へ描き、最後に呼んだものだけを表示する。
// - 画面を移ったとき（タブ・URL の変更）は、データを待たずにすぐ新しいページ（読み込み中）に切り替える
// - 同じ画面の再描画（操作の後）は、描き終わるまで今の表示を残す（ちらつかせない）
// 追い越された描画は表示に付いていないページに描くだけなので、新しい画面を上書きしない。
// ---------- 設定 ----------
const METHOD_JA = { none: 'なし', email: 'メール', slack: 'Slack' };
async function viewSettings($view) {
  const [s, once, fav, prio, excl] = await Promise.all(['notify', 'once', 'favorites', 'station-priority', 'recommend-exclude'].map((k) => api('/api/settings/' + k)));
  const cur = s.settings;
  const method = h('select', {}, Object.entries(METHOD_JA).map(([k, v]) => h('option', { value: k, selected: cur.method === k }, v)));
  const onSuccess = h('input', { type: 'checkbox', checked: cur.on_success });
  const onFailure = h('input', { type: 'checkbox', checked: cur.on_failure });
  const field = (name, attrs) => h('input', { name, value: cur.email[name], ...attrs });
  const host = field('smtp_host', { size: 24 });
  const port = field('smtp_port', { type: 'number', min: 1, max: 65535, style: 'width:7em' });
  const sender = field('sender', { type: 'email', size: 30, placeholder: 'you@example.com' });
  const receiver = field('receiver', { size: 40, placeholder: 'a@example.com, b@example.com' });
  const form = () => ({
    method: method.value, on_success: onSuccess.checked, on_failure: onFailure.checked,
    email: { smtp_host: host.value, smtp_port: port.value, sender: sender.value, receiver: receiver.value },
  });
  // 秘密情報は値を受け取らない。設定済みかどうかだけを表示する
  const secret = (key, label, env) => h('div', { class: 'row' }, h('span', { class: 'label' }, label),
    s.secrets[key] ? badge('ok', '設定済み') : badge('warn', '未設定'),
    h('span', { class: 'muted' }, `画面には表示しない。service.yaml か環境変数 ${env} で設定する`));
  const emailBox = h('div', {},
    h('div', { class: 'row' }, h('span', { class: 'label' }, 'SMTP サーバー'), host, h('span', { class: 'muted' }, 'ポート'), port),
    h('div', { class: 'row' }, h('span', { class: 'label' }, '送信元'), sender, h('span', { class: 'muted' }, 'SMTP のログインにも使う')),
    h('div', { class: 'row' }, h('span', { class: 'label' }, '宛先'), receiver, h('span', { class: 'muted' }, 'カンマ区切りで複数可')),
    secret('email.password', 'SMTP パスワード', 'SMTP_PASSWORD'));
  const slackBox = h('div', {}, secret('slack.webhook_url', 'Webhook URL', 'SLACK_WEBHOOK_URL'));
  const sync = () => {
    emailBox.hidden = method.value !== 'email';
    slackBox.hidden = method.value !== 'slack';
    onSuccess.disabled = onFailure.disabled = method.value === 'none';
  };
  method.onchange = sync;
  sync();
  const target = ['settings:notify'];
  const save = opButton('save', target, '保存', async () => {
    await api('/api/settings/notify', { method: 'PUT', body: form() }); toast('保存した'); await refreshPage('/settings');
  }, { class: 'primary' });
  const test = opButton('test', ['notify-test'], 'テスト送信', async () => {
    const r = await api('/api/settings/notify/test', { method: 'POST', body: form() });
    toast(r.ok ? 'テスト通知を送った' : 'テスト通知を送れなかった: ' + r.error);
  });
  const reset = opButton('reset', target, 'service.yaml の値に戻す', async () => {
    if (!confirm('画面で保存した通知設定を消し、service.yaml の値に戻す')) return;
    await api('/api/settings/notify', { method: 'DELETE' }); toast('service.yaml の値に戻した'); await refreshPage('/settings');
  }, { class: 'danger', enabled: () => s.saved });
  const d = s.defaults;
  fill($view, h('h2', {}, '設定'), favoritesCard(fav), priorityCard(prio), excludeCard(excl), onceCard(once),
    h('div', { class: 'card' }, h('h3', {}, '通知'),
      h('div', { class: 'row' }, h('span', { class: 'label' }, '通知方法'), method),
      h('div', { class: 'row' }, h('span', { class: 'label' }, '通知する'),
        h('label', {}, onSuccess, ' 録音成功時'), h('label', {}, onFailure, ' 失敗時（録音失敗・番組表の取得エラー）')),
      emailBox, slackBox,
      h('div', { class: 'row' }, save, test, reset),
      h('p', { class: 'muted' }, s.saved ? '画面で保存した設定で動いている（サービスに保存し、再起動後も保持する）。'
        : 'service.yaml の値で動いている。保存すると以後はこの画面の設定が優先される。'),
      h('p', { class: 'muted' }, 'テスト送信は入力中の内容で送る（保存はしない）。'),
      s.saved ? h('p', { class: 'muted' }, `service.yaml の値: ${METHOD_JA[d.method] || d.method}、成功時 ${d.on_success ? 'オン' : 'オフ'}、失敗時 ${d.on_failure ? 'オン' : 'オフ'}` +
        (d.email.receiver ? `、宛先 ${d.email.receiver}` : '')) : null));
}

const sameList = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);

// お気に入り局（番組表の既定表示の局）。全局リストから追加・削除し、↑↓で並べ替えて保存する（並び順が番組表の列の順）
function favoritesCard(fav) {
  const list = [...fav.favorites];
  const target = ['settings:favorites'];
  const save = opButton('save', target, '保存', async () => {
    await api('/api/settings/favorites', { method: 'PUT', body: { favorites: list } }); toast('保存した'); await refreshPage('/settings');
  }, { class: 'primary', enabled: () => !sameList(list, fav.favorites) });
  const sync = () => paintOp(save);
  const editor = stationListEditor(list, sync, 'お気に入りなし（番組表は局一覧の最初の局を表示する）');
  const reset = opButton('reset', target, 'service.yaml の値に戻す', async () => {
    if (!confirm(`お気に入り局を service.yaml の値（${fav.defaults.join(', ') || 'なし'}）に戻す`)) return;
    await api('/api/settings/favorites', { method: 'DELETE' }); toast('service.yaml の値に戻した'); await refreshPage('/settings');
  }, { class: 'danger', enabled: () => fav.saved });
  return h('div', { class: 'card', id: 'favorites' }, h('h3', {}, 'お気に入り局'),
    h('p', { class: 'muted' }, '番組表で最初に表示する局。並び順が番組表の列の順になる。'),
    editor,
    h('div', { class: 'row' }, save, reset),
    h('p', { class: 'muted' }, (fav.saved ? 'サービスに保存した値を使っている（再起動後も保持する）。' : 'service.yaml の値（favorites）を使っている。') +
      `service.yaml の値: ${fav.defaults.join(', ') || 'なし'}`));
}

// 局の優先順位（同じ放送回が複数局にあるときの代表局）。予約の局選択にも使うので、予約が変わるなら影響範囲を示して確かめる
function priorityCard(prio) {
  const path = '/api/settings/station-priority';
  const list = [...prio.station_priority];
  const target = ['settings:station-priority'];
  const agreed = async (body, always) => {
    const im = (await api(path + '/preview', { method: 'POST', body })).impact;
    const line = (x) => `・${when(x.start, x.end)} ${stationName(x.station)} ${x.title}`;
    const part = (label, xs, f) => (xs.length ? [`${label} ${xs.length}件`, ...xs.slice(0, 5).map(f), ...(xs.length > 5 ? [`・ほか ${xs.length - 5}件`] : [])] : []);
    const lines = [
      ...part('採用局が変わる', im.station_changed, (x) => `・${when(x.start, x.end)} ${stationName(x.station_before)} → ${stationName(x.station_after)} ${x.title}`),
      ...part('増える（録音・取消済みの放送回を別の局で録り直すものを含む）', im.added, line),
      ...part('消える', im.removed, line),
      ...part('採用ルールが変わる', im.adopted_changed, line)];
    const ask = [...(always ? [always] : []), ...(lines.length ? ['予約が次のように変わる:', ...lines] : [])];
    return !ask.length || confirm(ask.join('\n'));
  };
  const save = opButton('save', target, '保存', async () => {
    if (!await agreed({ station_priority: list })) return;
    await api(path, { method: 'PUT', body: { station_priority: list } }); toast('保存した'); await refreshPage('/settings');
  }, { class: 'primary', enabled: () => !sameList(list, prio.station_priority) });
  const editor = stationListEditor(list, () => paintOp(save), '優先順位なし（局コードの順で決める）');
  const reset = opButton('reset', target, 'service.yaml の値に戻す', async () => {
    if (!await agreed({}, `局の優先順位を service.yaml の値（${prio.defaults.join(', ') || 'なし'}）に戻す`)) return;
    await api(path, { method: 'DELETE' }); toast('service.yaml の値に戻した'); await refreshPage('/settings');
  }, { class: 'danger', enabled: () => prio.saved });
  return h('div', { class: 'card', id: 'station-priority' }, h('h3', {}, '局の優先順位'),
    h('p', { class: 'muted' }, '同じ放送回が複数局にあるときに、代表にする局の順。上ほど優先し、ここにない局は局コードの順。おすすめの代表局、予約の局選択（ルールの優先局が先）、同じ内容の録音の集約に使う。'),
    editor,
    h('div', { class: 'row' }, save, reset),
    h('p', { class: 'muted' }, (prio.saved ? 'サービスに保存した値を使っている（再起動後も保持する）。' : 'service.yaml の値（station_priority）を使っている。') +
      `service.yaml の値: ${prio.defaults.join(', ') || 'なし'}`));
}

// おすすめの除外ワード（根拠の出演者・ジャンルとして数えない語）。追加・削除して保存する。順番に意味はない
function excludeCard(excl) {
  const path = '/api/settings/recommend-exclude';
  const list = [...excl.words];
  const target = ['settings:recommend-exclude'];
  const save = opButton('save', target, '保存', async () => {
    await api(path, { method: 'PUT', body: { words: list } }); toast('保存した'); await refreshPage('/settings');
  }, { class: 'primary', enabled: () => !sameList(list, excl.words) });
  const reset = opButton('reset', target, 'service.yaml の値に戻す', async () => {
    if (!confirm(`おすすめの除外ワードを service.yaml の値（${excl.defaults.join(', ') || 'なし'}）に戻す`)) return;
    await api(path, { method: 'DELETE' }); toast('service.yaml の値に戻した'); await refreshPage('/settings');
  }, { class: 'danger', enabled: () => excl.saved });
  const items = h('div', {});
  const changed = () => { draw(); paintOp(save); };
  const draw = () => fill(items, list.length ? list.map((w, i) => h('div', { class: 'row fav' }, h('span', {}, w),
    h('button', { type: 'button', class: 'danger', onclick: () => { list.splice(i, 1); changed(); } }, '削除')))
    : h('div', { class: 'muted' }, '除外ワードなし'));
  draw();
  const label = '追加するワード（例: 出演）';
  const input = h('input', { type: 'text', size: 24, placeholder: label, 'aria-label': label });
  const add = () => {
    const w = input.value.trim();
    if (!w) return;
    if (list.includes(w)) { toast(`「${w}」は登録済み`); return; }
    list.push(w); input.value = ''; changed();
  };
  input.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); add(); } });
  return h('div', { class: 'card', id: 'recommend-exclude' }, h('h3', {}, 'おすすめの除外ワード'),
    h('p', { class: 'muted' }, 'おすすめの根拠で、出演者・ジャンルとして数えない語。出演者欄の「(出演)」のような役割表記を登録する。語の全体が同じもの（全角半角・記号の違いは区別しない）だけを除き、「出演」で「出演太郎」は除かない。番組の表示や検索には影響しない。'),
    h('div', { class: 'station-list' }, items, h('div', { class: 'row' }, input, h('button', { type: 'button', onclick: add }, '追加'))),
    h('div', { class: 'row' }, save, reset),
    h('p', { class: 'muted' }, (excl.saved ? 'サービスに保存した値を使っている（再起動後も保持する）。' : 'service.yaml の値（recommend_exclude_words）を使っている。') +
      `service.yaml の値: ${excl.defaults.join(', ') || 'なし'}`));
}

// 「この回だけ録音」の保存先とタグ。空の項目は既定値（placeholder）。artist は放送ごとの出演者で決まる
const ONCE_FIELDS = [['storage_dir', '保存先ディレクトリ', 'storage_dir からの相対。/ で階層'], ['filename', 'ファイル名', '.m4a は自動で付く'],
  ['album', 'album', ''], ['title', 'title', '']];
function onceCard(once) {
  const inputs = Object.fromEntries(ONCE_FIELDS.map(([k]) => [k, h('input', { name: k, size: 36, value: once.template[k] || '', placeholder: once.defaults[k] })]));
  const form = () => Object.fromEntries(ONCE_FIELDS.map(([k]) => [k, inputs[k].value.trim()]).filter(([, v]) => v));
  const example = h('div', { class: 'muted' });
  const showExample = (e) => fill(example, `例（${e.program.title} ${when(e.program.start)}、出演者 ${e.program.pfm}）: `,
    h('div', {}, `保存先: ${e.storage_dir}/${e.filename}`), h('div', {}, `artist: ${e.artist} / album: ${e.album} / title: ${e.title}`));
  showExample(once.example);
  let seq = 0;
  const preview = async () => {
    const my = ++seq;
    try {
      const e = await api('/api/settings/once/preview', { method: 'POST', body: { template: form() } });
      if (my === seq) showExample(e);
    } catch (err) { if (my === seq) fill(example, badge('failed', 'エラー'), ' ', err.message); }
  };
  Object.values(inputs).forEach((i) => { i.oninput = preview; });
  const target = ['settings:once'];
  const save = opButton('save', target, '保存', async () => {
    await api('/api/settings/once', { method: 'PUT', body: { template: form() } }); toast('保存した'); await refreshPage('/settings');
  }, { class: 'primary' });
  const reset = opButton('reset', target, '既定値に戻す', async () => {
    if (!confirm('「この回だけ録音」の保存先とタグを既定値に戻す')) return;
    await api('/api/settings/once', { method: 'DELETE' }); toast('既定値に戻した'); await refreshPage('/settings');
  }, { class: 'danger', enabled: () => once.saved });
  return h('div', { class: 'card' }, h('h3', {}, '「この回だけ録音」の保存先とタグ'),
    ONCE_FIELDS.map(([k, label, note]) => h('div', { class: 'row' }, h('span', { class: 'label' }, label), inputs[k], note ? h('span', { class: 'muted' }, note) : null)),
    h('div', { class: 'row' }, h('span', { class: 'label' }, 'artist'), h('span', {}, '放送ごとの出演者（固定。ルールと同じく設定しない）')),
    example,
    h('div', { class: 'row' }, save, reset),
    h('p', { class: 'muted' }, '空の項目は既定値（灰色の値）。strftime の書式（%Y%m%d など）と {title_key} {radiko_title} {pfm} {artist} {station}、title 以降は {album}、保存先・ファイル名は {title} も使える。'),
    h('p', { class: 'muted' }, (once.saved ? 'サービスに保存した設定で予約する（再起動後も保持する）。' : '既定値で予約する。') +
      '予約したときの設定を予約側に記録するので、変えても既に予約した回は変わらない。'));
}

let renderSeq = 0;
function loadingPage(path) {
  const tab = [...document.querySelectorAll('#nav a')].find((a) => path.startsWith(a.getAttribute('href').slice(1)));
  return [h('h2', {}, tab ? tab.textContent : ''), h('div', { class: 'loading' }, h('span', { class: 'spinner' }), '読み込み中…')];
}
// 表示が最後に呼んだ描画のものになったら解決する（追い越された描画も、追い越した描画を待つ）
let lastRender = null;
function render(navigated = false) {
  const mine = draw(navigated).then(() => (mine === lastRender ? undefined : lastRender));
  lastRender = mine;
  return mine;
}
async function draw(navigated) {
  const seq = ++renderSeq;
  const path = currentPath();
  document.querySelectorAll('#nav a').forEach((a) => a.classList.toggle('active', path.startsWith(a.getAttribute('href').slice(1))));
  const page = h('div', {}, loadingPage(path));
  if (navigated) { fill($main, page); window.scrollTo(0, 0); }
  try {
    META = await api('/api/meta');
    if (!STATIONS) STATIONS = await api('/api/stations');
    const m = path.match(/^\/rules\/(\w+)/);
    const views = { '/guide': viewGuide, '/search': viewSearch, '/upcoming': viewUpcoming, '/rules': viewRules, '/recommend': viewRecommend, '/history': viewHistory, '/status': viewStatus, '/settings': viewSettings };
    if (m) await viewRuleEdit(m[1], page);
    else await (views[path] || viewGuide)(page);
  } catch (e) {
    fill(page, h('div', { class: 'card' }, badge('failed', 'エラー'), ' ', e.message));
  }
  if (seq === renderSeq && page.parentNode !== $main) fill($main, page);
  paintOps();
}
window.addEventListener('hashchange', () => render(true));
render(true);
