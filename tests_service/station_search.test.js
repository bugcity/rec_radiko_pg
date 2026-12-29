'use strict';
// 局の検索（radiko_service/web/stations.js）のテスト。局一覧は radiko の実データ（full.xml の 111 局）。
// 実行: node --test tests_service/station_search.test.js（pytest からは test_station_search.py が呼ぶ）
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { filterStations, normStation, prefName, stationLabel, stationPlace } = require(path.join(__dirname, '..', 'radiko_service', 'web', 'stations.js'));
const STATIONS = require(path.join(__dirname, 'stations_full.json'));
const ids = (q, ex) => filterStations(STATIONS, q, ex).map((s) => s.id);

test('局一覧は実データの 111 局', () => {
  assert.equal(STATIONS.length, 111);
});

test('検索語が空なら全局（局一覧の順）', () => {
  assert.deepEqual(ids(''), STATIONS.map((s) => s.id));
  assert.deepEqual(ids('   '), STATIONS.map((s) => s.id));
});

test('局コードで引ける。完全一致が先頭', () => {
  assert.equal(ids('LFR')[0], 'LFR');
  assert.equal(ids('obc')[0], 'OBC');
  assert.equal(ids('ＴＢＳ')[0], 'TBS');   // 全角英字
  assert.equal(ids('802')[0], '802');
});

test('局名で引ける（全角半角・大文字小文字を区別しない）', () => {
  assert.deepEqual(ids('ニッポン放送'), ['LFR']);
  assert.deepEqual(ids('文化放送'), ['QRR']);
  assert.ok(ids('hbc').includes('HBC'));          // 局名は「ＨＢＣラジオ」（全角）
  assert.ok(ids('ＨＢＣ').includes('HBC'));
  assert.ok(ids('ﾗｼﾞｵ').includes('HBC'));         // 半角カナ
  assert.ok(ids('kiss fm').includes('KISSFMKOBE')); // 空白は区切り（AND）
  assert.ok(ids('KISSFM').includes('KISSFMKOBE'));
});

test('区切り記号の有無を区別しない', () => {
  assert.ok(ids('airg').includes('AIR-G'));
  assert.ok(ids('AIR-G').includes('AIR-G'));
  assert.ok(ids('zipfm').includes('ZIP-FM'));
  assert.equal(normStation("AIR-G'（FM北海道）"), 'airgfm北海道');
});

test('地域・都道府県で引ける', () => {
  const kanto = STATIONS.filter((s) => s.region_name === '関東').map((s) => s.id);
  assert.deepEqual(ids('関東'), kanto);
  assert.ok(ids('大阪').includes('OBC'));
  assert.ok(ids('大阪').includes('MBS'));
  assert.ok(ids('兵庫').includes('CRK'));       // 局名に「兵庫」はない（area_id JP28）
  assert.ok(ids('北海道').includes('STV'));
  assert.equal(prefName('JP13'), '東京');
  assert.equal(prefName('JP47'), '沖縄');
  assert.equal(prefName(''), '');
});

test('複数語はすべてに一致する局（AND）', () => {
  const r = ids('大阪 FM');
  assert.ok(r.includes('FMO') && r.includes('802'));
  assert.ok(!r.includes('OBC'));   // OBC はラジオ大阪（FM ではない）
});

test('局コードの前方一致を局名の一致より先に出す', () => {
  const r = ids('fm');
  const firstNonPrefix = r.findIndex((id) => !normStation(id).startsWith('fm'));
  assert.ok(firstNonPrefix > 0);
  assert.ok(r.slice(firstNonPrefix).every((id) => !normStation(id).startsWith('fm')));
});

test('exclude の局は出さない', () => {
  assert.ok(!ids('LFR', ['LFR']).includes('LFR'));
  assert.equal(ids('', ['LFR', 'TBS']).length, 109);
});

test('一致しなければ空', () => {
  assert.deepEqual(ids('存在しない局'), []);
});

test('表示は局名とコードの両方、地域と都道府県', () => {
  const lfr = STATIONS.find((s) => s.id === 'LFR');
  assert.equal(stationLabel(lfr), 'ニッポン放送（LFR）');
  assert.equal(stationPlace(lfr), '関東・東京');
});
