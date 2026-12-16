import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  buildCardPayload,
  cardDescription,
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

test('buildCardPayload は必要なフィールドだけ送る', () => {
  const payload = buildCardPayload('single', [player]);
  assert.equal(payload.type, 'single');
  assert.equal(payload.players[0].song_title, player.song_title);
  assert.equal(payload.players[0].crop_image_base64, undefined);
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
  assert.match(text, /APPEND Lv\.31\+/);
  assert.match(text, /スコア4466/);
  assert.match(text, /達成率99\.61%/);
});

import {
  parseRateToggleCustomId,
  rateToggleButton,
  loadCardState,
  saveCardState,
} from './result-card.js';
import { mkdtempSync } from 'fs';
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
