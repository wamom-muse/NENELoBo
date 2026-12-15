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
