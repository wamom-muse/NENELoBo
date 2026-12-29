import { test } from 'node:test';
import assert from 'node:assert/strict';
import { classifyOCRResults, skippedImagesNote } from './result-classification.js';

const solo = (title = '曲') => ({
  results: [{ song_title: title, perfect: 100, great: 0, good: 0, bad: 0, miss: 0, score: 300 }],
});
const team = (n = 5) => ({
  results: Array.from({ length: n }, (_, i) => ({
    song_title: '曲', player: i + 1, perfect: 100, great: 0, good: 0, bad: 0, miss: 0, score: 300,
  })),
});
const failed = () => ({ results: [] });
const errorPlayer = () => ({ results: [{ error: '認識失敗' }] });
const busy = () => ({ busy: true, results: [] });

test('ソロ複数枚はメドレー（メンション/自動チャンネル共通の判定）', () => {
  const c = classifyOCRResults([solo('A'), solo('B'), solo('C')]);
  assert.equal(c.kind, 'medley');
  assert.deepEqual(c.players.map(p => p.song_title), ['A', 'B', 'C']);
  assert.deepEqual(c.validImageIndexes, [0, 1, 2]);
  assert.equal(c.skippedCount, 0);
});

test('ソロ複数＋リザルトでない画像は、除いてメドレー（対戦にしない）', () => {
  const c = classifyOCRResults([solo('A'), failed(), solo('B')]);
  assert.equal(c.kind, 'medley');
  assert.deepEqual(c.players.map(p => p.song_title), ['A', 'B']);
  assert.deepEqual(c.validImageIndexes, [0, 2]);
  assert.equal(c.skippedCount, 1);
});

test('ソロ1枚＋失敗画像はソロ', () => {
  const c = classifyOCRResults([errorPlayer(), solo('A'), busy()]);
  assert.equal(c.kind, 'single');
  assert.equal(c.players.length, 1);
  assert.equal(c.players[0].imageIndex, 1);
  assert.equal(c.skippedCount, 2);
});

test('ソロ1枚だけはソロ、対戦画面（1人結果）複数枚はメドレー', () => {
  assert.equal(classifyOCRResults([solo()]).kind, 'single');
  assert.equal(classifyOCRResults([solo(), solo()]).kind, 'medley');
});

test('マルチ1枚はチーム', () => {
  const c = classifyOCRResults([team(5)]);
  assert.equal(c.kind, 'team');
  assert.equal(c.players.length, 5);
  assert.equal(c.skippedCount, 0);
});

test('マルチ＋ソロ混在は従来通りチーム集約', () => {
  const c = classifyOCRResults([team(3), solo('A')]);
  assert.equal(c.kind, 'team');
  assert.equal(c.players.length, 4);
});

test('マルチ＋失敗画像はチーム（失敗分を除く）', () => {
  const c = classifyOCRResults([failed(), team(2)]);
  assert.equal(c.kind, 'team');
  assert.equal(c.players.length, 2);
  assert.deepEqual(c.validImageIndexes, [1]);
  assert.equal(c.skippedCount, 1);
});

test('全て失敗なら failed', () => {
  for (const results of [[failed()], [failed(), errorPlayer(), busy()], [null], []]) {
    const c = classifyOCRResults(results);
    assert.equal(c.kind, 'failed');
    assert.equal(c.players.length, 0);
  }
});

test('一部プレイヤーだけエラーなら有効分で判定する', () => {
  const partial = { results: [{ error: 'x' }, solo('A').results[0]] };
  const c = classifyOCRResults([partial, solo('B')]);
  assert.equal(c.kind, 'medley');
  assert.equal(c.skippedCount, 0);
  assert.equal(c.errors.length, 1);
});

test('除いた画像の注記', () => {
  assert.equal(skippedImagesNote(0), '');
  assert.match(skippedImagesNote(2), /2枚を除いて/);
});

test('除いた画像の位置が返る（手入力でメドレーへ組み込むため）', () => {
  const c = classifyOCRResults([solo('A'), failed(), solo('B'), errorPlayer(), solo('C')]);
  assert.equal(c.kind, 'medley');
  assert.deepEqual(c.validImageIndexes, [0, 2, 4]);
  assert.deepEqual(c.skippedImageIndexes, [1, 3]);
});
