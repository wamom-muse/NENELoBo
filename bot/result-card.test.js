import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  buildCardPayload,
  cardDescription,
  ocrApiKeyHeaders,
  renderCardUrl,
} from './result-card.js';

const player = {
  song_title: 'ミルククラウン・オン・ソーネチカ',
  song_difficulty: 'APPEND',
  song_level: 31,
  perfect: 1486,
  great: 4,
  good: 0,
  bad: 0,
  miss: 5,
  score: 4466,
  crop_image_base64: 'should-not-be-sent',
};

test('renderCardUrl は /ocr を /render-card に置き換える', () => {
  assert.equal(
    renderCardUrl('http://python-result-calc:53744/ocr'),
    'http://python-result-calc:53744/render-card',
  );
  assert.equal(
    renderCardUrl('https://example.com/ocr/'),
    'https://example.com/render-card',
  );
});

test('ocrApiKeyHeaders は OCR_API_KEY 設定時のみヘッダーを付ける', () => {
  assert.deepEqual(ocrApiKeyHeaders({}), {});
  assert.deepEqual(ocrApiKeyHeaders({ OCR_API_KEY: '' }), {});
  assert.deepEqual(
    ocrApiKeyHeaders({ OCR_API_KEY: 'k' }),
    { 'X-API-Key': 'k' },
  );
});

test('buildCardPayload は必要なフィールドだけ送る', () => {
  const payload = buildCardPayload('single', [player]);
  assert.equal(payload.type, 'single');
  assert.equal(payload.players[0].song_title, player.song_title);
  assert.equal(payload.players[0].song_difficulty, 'APPEND');
  // レベルは送らない（描画側がマスターデータで引く）
  assert.equal(payload.players[0].song_level, undefined);
  assert.equal(payload.players[0].crop_image_base64, undefined);
});

test('buildCardPayload はプレイヤーごとの難易度をそのまま渡す（Calc.混在＋切断）', () => {
  const base = { song_title: 'Calc.', perfect: 1000, great: 0, good: 0, bad: 0, miss: 0 };
  const payload = buildCardPayload('team', [
    { ...base, name: 'Alice', song_difficulty: 'MASTER', song_level: 32 },
    { ...base, name: 'Bob', song_difficulty: 'EXPERT', song_level: 28 },
    { ...base, name: 'Carol', song_difficulty: null, disconnected: true, perfect: 0 },
  ]);
  assert.deepEqual(
    payload.players.map(p => p.song_difficulty),
    ['MASTER', 'EXPERT', null],
  );
  assert.ok(payload.players.every(p => !('song_level' in p)));
  const text = cardDescription('team', payload.players);
  assert.match(text, /Calc\. MASTER スコア/);
  assert.match(text, /Calc\. EXPERT スコア/);
  // 切断・null は難易度表示なし、レベルも出ない
  assert.match(text, /Player_3 Calc\. スコア/);
  assert.doesNotMatch(text, /Lv\.|難易度不明/);
});

test('buildCardPayload はチームに Player 名を補う', () => {
  const payload = buildCardPayload('team', [player, player]);
  assert.deepEqual(
    payload.players.map(p => p.name),
    ['Player_1', 'Player_2'],
  );
});

test('cardDescription は要約を返す', () => {
  const text = cardDescription('single', [player]);
  assert.match(text, /ミルククラウン・オン・ソーネチカ/);
  assert.match(text, /APPEND スコア/);
  assert.doesNotMatch(text, /Lv\./);
  assert.match(text, /スコア4466/);
  assert.match(text, /達成率99\.61%/);
});

import {
  parseRateToggleCustomId,
  rateToggleButton,
  loadCardState,
  saveCardState,
} from './result-card.js';
import { mkdtempSync, readFileSync, writeFileSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';

test('buildCardPayload は rate_mode を含む', () => {
  assert.equal(buildCardPayload('single', [player]).rate_mode, '100');
  assert.equal(buildCardPayload('single', [player], '101').rate_mode, '101');
  assert.equal(buildCardPayload('single', [player], 'x').rate_mode, '100');
});

test('切替ボタンは反対モードへの custom_id とラベルを持つ', () => {
  const to101 = rateToggleButton('100').toJSON().components[0];
  assert.equal(to101.custom_id, 'result-card-rate:101');
  assert.equal(to101.label, '最大101%で見る');
  const to100 = rateToggleButton('101').toJSON().components[0];
  assert.equal(to100.custom_id, 'result-card-rate:100');
  assert.equal(to100.label, '最大100%で見る');
  assert.equal(parseRateToggleCustomId('result-card-rate:101'), '101');
  assert.equal(parseRateToggleCustomId('other:101'), null);
});

test('カード状態を保存して読み戻せる', async () => {
  process.env.CARD_STATE_DIR = mkdtempSync(join(tmpdir(), 'card-states-'));
  const payload = buildCardPayload('single', [player], '101');
  await saveCardState('12345', payload, '67890');
  const loaded = await loadCardState('12345');
  assert.equal(loaded.type, payload.type);
  assert.equal(loaded.rate_mode, '101');
  assert.deepEqual(loaded.players, payload.players);
  // 掃除スクリプト用に channel_id / created_at が付く
  assert.equal(loaded.channel_id, '67890');
  assert.ok(loaded.created_at);
  // 切替時の再保存でも channel_id / created_at は引き継がれる
  await saveCardState('12345', { ...payload, rate_mode: '100' });
  const reloaded = await loadCardState('12345');
  assert.equal(reloaded.rate_mode, '100');
  assert.equal(reloaded.channel_id, '67890');
  assert.equal(reloaded.created_at, loaded.created_at);
  assert.equal(await loadCardState('99999'), null);
});

test('カード状態の投稿者メタ情報は切替時の再保存でも引き継がれる', async () => {
  process.env.CARD_STATE_DIR = mkdtempSync(join(tmpdir(), 'card-states-'));
  const payload = buildCardPayload('team', [player, player]);
  await saveCardState('22222', payload, '33333', {
    author_id: '44444',
    posted_at: '2026-12-16T05:00:00.000Z',
    original_message_id: '55555',
    guild_id: '66666',
    image_names: ['2026-12-16T05-00-00-000Z.png'],
  });
  await saveCardState('22222', { ...payload, rate_mode: '101' });
  const loaded = await loadCardState('22222');
  assert.equal(loaded.author_id, '44444');
  assert.equal(loaded.posted_at, '2026-12-16T05:00:00.000Z');
  assert.equal(loaded.original_message_id, '55555');
  assert.equal(loaded.guild_id, '66666');
  assert.deepEqual(loaded.image_names, ['2026-12-16T05-00-00-000Z.png']);
});

import { resultComponents, sekaiSendButtonRow } from './result-card.js';

test('resultComponents は送信ボタンを付け足し、送信済みで無効化する', () => {
  const plain = resultComponents('100')[0].toJSON().components;
  assert.equal(plain.length, 1);
  const withSend = resultComponents('100', { sendButton: true })[0]
    .toJSON().components;
  assert.equal(withSend.length, 2);
  assert.equal(withSend[1].custom_id, 'sekai-send');
  assert.equal(withSend[1].label, 'プロセカレートへ送信');
  assert.equal(withSend[1].disabled, false);
  const sent = resultComponents('101', { sendButton: true, sent: true })[0]
    .toJSON().components;
  assert.equal(sent[0].custom_id, 'result-card-rate:100');
  assert.equal(sent[1].label, '送信済み');
  assert.equal(sent[1].disabled, true);
  const rowOnly = sekaiSendButtonRow()[0].toJSON().components;
  assert.equal(rowOnly.length, 1);
  assert.equal(rowOnly[0].custom_id, 'sekai-send');
});

test('カード状態の送信ボタン情報は再保存でも引き継がれる', async () => {
  process.env.CARD_STATE_DIR = mkdtempSync(join(tmpdir(), 'card-states-'));
  const payload = buildCardPayload('single', [player]);
  await saveCardState('33333', payload, '44444', {
    author_id: '55555',
    sekai_send_button: true,
  });
  await saveCardState('33333', { ...payload, rate_mode: '101' });
  let loaded = await loadCardState('33333');
  assert.equal(loaded.sekai_send_button, true);
  assert.equal(loaded.sekai_sent, undefined);
  await saveCardState('33333', loaded, null, { sekai_sent: true });
  loaded = await loadCardState('33333');
  assert.equal(loaded.sekai_send_button, true);
  assert.equal(loaded.sekai_sent, true);
  assert.equal(loaded.author_id, '55555');
});

test('buildCardPayload は名前と切り抜きを保持する', () => {
  const payload = buildCardPayload('team', [
    { ...player, name: 'わもむ?', name_image_base64: 'aGVsbG8=' },
    { ...player, disconnected: true },
  ]);
  assert.equal(payload.players[0].name, 'わもむ?');
  assert.equal(payload.players[0].name_image_base64, 'aGVsbG8=');
  assert.equal(payload.players[1].disconnected, true);
});

test('旧stateの song_level は読み飛ばし、再保存でファイルからも消える', async () => {
  process.env.CARD_STATE_DIR = mkdtempSync(join(tmpdir(), 'card-states-'));
  const legacy = {
    type: 'team',
    rate_mode: '100',
    players: [
      { name: 'Alice', song_title: 'Calc.', song_difficulty: 'MASTER', song_level: 32, perfect: 1000, great: 0, good: 0, bad: 0, miss: 0 },
      { name: 'Bob', song_title: 'Calc.', song_difficulty: 'EXPERT', song_level: 28, perfect: 900, great: 0, good: 0, bad: 0, miss: 0 },
    ],
  };
  writeFileSync(
    join(process.env.CARD_STATE_DIR, '77777.json'),
    JSON.stringify(legacy),
  );
  const loaded = await loadCardState('77777');
  assert.deepEqual(
    loaded.players.map(p => p.song_difficulty), ['MASTER', 'EXPERT']);
  assert.ok(loaded.players.every(p => !('song_level' in p)));
  // 切替時の再保存（旧stateをそのまま渡す経路）でも残らない
  await saveCardState('77777', { ...legacy, rate_mode: '101' });
  const raw = readFileSync(
    join(process.env.CARD_STATE_DIR, '77777.json'), 'utf8');
  assert.doesNotMatch(raw, /song_level/);
});

test('buildCardPayload はイベント装飾を付け、無ければ従来通り', () => {
  const event = {
    name: '新曲チャレンジ',
    songs: [{ title: 'BOSS', rank: 3, points: 612.06, provisional: false }],
  };
  const withEvent = buildCardPayload('single', [player], '100', event);
  assert.deepEqual(withEvent.event, event);
  const without = buildCardPayload('single', [player]);
  assert.equal('event' in without, false);
  const text = cardDescription('single', withEvent.players, event);
  assert.match(text, /新曲チャレンジ開催中「BOSS」 現在3位 612\.06点/);
});
