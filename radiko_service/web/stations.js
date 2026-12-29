'use strict';
// 局の検索（局名・局コード・地域で絞り込む）。画面に依存しない純粋な関数だけを置く。
// ブラウザでは app.js より先に読み込み、Node ではテストから require する。

// radiko の area_id（JP1〜JP47）の都道府県名。地域（region_name）に加えて都道府県名でも引けるようにする
const PREFS = ['北海道', '青森', '岩手', '宮城', '秋田', '山形', '福島', '茨城', '栃木', '群馬', '埼玉', '千葉', '東京', '神奈川',
  '新潟', '富山', '石川', '福井', '山梨', '長野', '岐阜', '静岡', '愛知', '三重', '滋賀', '京都', '大阪', '兵庫', '奈良', '和歌山',
  '鳥取', '島根', '岡山', '広島', '山口', '徳島', '香川', '愛媛', '高知', '福岡', '佐賀', '長崎', '熊本', '大分', '宮崎', '鹿児島', '沖縄'];

function prefName(areaId) {
  const m = /^JP(\d+)$/.exec(areaId || '');
  return m ? PREFS[+m[1] - 1] || '' : '';
}

// 表記揺れを吸収する: NFKC（全角英数→半角、半角カナ→全角）、小文字、空白と区切り記号（- ' ・ . 等）を除く
function normStation(s) {
  return String(s || '').normalize('NFKC').toLowerCase().replace(/[\s\-‐‑‒–—―−'’"“”・.,，、。()（）［］\[\]_/]/g, '');
}

// 局の一行表示: 「局名（コード）」
function stationLabel(st) {
  return `${st.name}（${st.id}）`;
}

// 局の地域の表示: 「関東・東京」
function stationPlace(st) {
  return [st.region_name, prefName(st.area_id)].filter(Boolean).join('・');
}

// 検索語を空白で区切り、すべての語が局名・ascii 名・局コード・地域・都道府県のどれかに含まれる局を返す。
// 並び: 局コードの完全一致 → 局コードの前方一致 → 局名の前方一致 → それ以外。同じ順位の中は元の並び（局一覧の順）。
// exclude に入っている局コードは出さない。検索語が空なら（exclude 以外の）全局。
function filterStations(stations, query, exclude = []) {
  const ex = new Set(exclude);
  const words = String(query || '').normalize('NFKC').split(/\s+/).map(normStation).filter(Boolean);
  const out = [];
  (stations || []).forEach((st, i) => {
    if (ex.has(st.id)) return;
    const id = normStation(st.id);
    const names = [st.name, st.ascii_name].map(normStation);
    const hay = [id, ...names, normStation(st.region_name), normStation(prefName(st.area_id))].join('\n');
    if (!words.every((w) => hay.includes(w))) return;
    const w0 = words[0] || '';
    const rank = !w0 ? 3 : id === w0 ? 0 : id.startsWith(w0) ? 1 : names.some((n) => n.startsWith(w0)) ? 2 : 3;
    out.push({ st, rank, i });
  });
  return out.sort((a, b) => a.rank - b.rank || a.i - b.i).map((x) => x.st);
}

if (typeof module !== 'undefined') module.exports = { PREFS, prefName, normStation, stationLabel, stationPlace, filterStations };
