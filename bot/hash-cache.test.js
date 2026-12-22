import assert from 'node:assert/strict';
import { promises as fs } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {
  createHashCache,
  labelToPrediction,
  predictionFromSidecar,
  sha256Hex,
  updateDiscordRecord,
} from './hash-cache.js';

async function tempDir(t) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'hash-cache-test-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  return dir;
}

const silent = { error: () => {} };

test('labelToPrediction は新形式ラベルを予測形式へ変換する', () => {
  const prediction = labelToPrediction({
    song_title: 'Calc.',
    players: [{
      difficulty: 'MASTER', perfect: 1294, great: 1, good: 0, bad: 0, miss: 0,
    }],
  });
  assert.equal(prediction.cache_source, 'label');
  assert.equal(prediction.results[0].song_title, 'Calc.');
  assert.equal(prediction.results[0].song_difficulty, 'MASTER');
  assert.equal(prediction.results[0].score, 1294 * 3 + 2);
});

test('labelToPrediction は旧形式のトップレベル難易度を1人だけ引き継ぐ', () => {
  const single = labelToPrediction({
    song_title: 'A',
    difficulty: 'expert',
    players: [{ perfect: 1, great: 0, good: 0, bad: 0, miss: 0 }],
  });
  assert.equal(single.results[0].song_difficulty, 'EXPERT');

  const multi = labelToPrediction({
    song_title: 'A',
    difficulty: 'EXPERT',
    players: [
      { perfect: 1, great: 0, good: 0, bad: 0, miss: 0 },
      { difficulty: 'HARD', perfect: 1, great: 0, good: 0, bad: 0, miss: 0 },
    ],
  });
  assert.equal(multi.results[0].song_difficulty, null);
  assert.equal(multi.results[1].song_difficulty, 'HARD');
});

test('labelToPrediction は不正なラベルで null を返す', () => {
  assert.equal(labelToPrediction(null), null);
  assert.equal(labelToPrediction({ song_title: 'A', players: [] }), null);
  assert.equal(labelToPrediction({
    song_title: 'A',
    players: [{ perfect: 'x', great: 0, good: 0, bad: 0, miss: 0 }],
  }), null);
});

test('predictionFromSidecar は付帯情報を落として予測だけ返す', () => {
  const prediction = predictionFromSidecar({
    recognized_at: '2026-12-22T00:00:00Z',
    api_version: '1',
    results: [{ song_title: 'Calc.' }],
    discord: { author_id: 'secret-ish' },
    backfill: { authorId: 'u1' },
  });
  assert.equal(prediction.cache_source, 'prediction');
  assert.equal(prediction.results[0].song_title, 'Calc.');
  assert.equal('discord' in prediction, false);
  assert.equal('backfill' in prediction, false);
  assert.equal(predictionFromSidecar({ results: 'nope' }), null);
  assert.equal(predictionFromSidecar(null), null);
});

test('updateDiscordRecord は旧情報を履歴へ退避する', () => {
  const record = { discord: { message_id: 'm1', channel_id: 'c1' } };
  updateDiscordRecord(record, { message_id: 'm2', channel_id: 'c1' });
  assert.equal(record.discord.message_id, 'm2');
  assert.deepEqual(record.discord_history.map((h) => h.message_id), ['m1']);

  // 同じメッセージの再記録では履歴を増やさない
  updateDiscordRecord(record, { message_id: 'm2', channel_id: 'c1' });
  assert.equal(record.discord_history.length, 1);

  const fresh = {};
  updateDiscordRecord(fresh, { message_id: 'm9' });
  assert.equal(fresh.discord.message_id, 'm9');
  assert.equal('discord_history' in fresh, false);
});

test('remember したハッシュは別インスタンスでも引ける（永続化）', async (t) => {
  const dir = await tempDir(t);
  const hash = sha256Hex(Buffer.from('image-bytes'));
  const cache = createHashCache({ dir, epoch: '1', logger: silent });
  assert.equal(await cache.lookup([hash]), null);
  await cache.remember({
    hashes: [{ hash, kind: 'original' }],
    imageName: 'a.webp',
    recognizedAt: '2026-12-22T00:00:00Z',
  });
  const entry = await cache.lookup([hash]);
  assert.equal(entry.imageName, 'a.webp');
  assert.equal(entry.epoch, '1');

  const reopened = createHashCache({ dir, epoch: '2', logger: silent });
  const reopenedEntry = await reopened.lookup([hash]);
  assert.equal(reopenedEntry.imageName, 'a.webp');
  // 世代が違うことは呼び出し側が entry.epoch で判定する
  assert.equal(reopenedEntry.epoch, '1');
});

test('索引が無い場合は画像とサイドカーから再構築する', async (t) => {
  const dir = await tempDir(t);
  const savedBytes = Buffer.from('saved-webp-bytes');
  await fs.writeFile(path.join(dir, '2026-01-01T00-00-00-000Z.webp'), savedBytes);
  const originalHash = sha256Hex(Buffer.from('original-png-bytes'));
  await fs.writeFile(
    path.join(dir, '2026-01-01T00-00-00-000Z.webp.ocr.json'),
    JSON.stringify({
      recognized_at: '2026-01-01T00:00:00Z',
      results: [],
      sha256_original: originalHash,
      ocr_epoch: '7',
    }),
  );
  // バックフィル形式（backfill.sha256Original）も拾う
  await fs.writeFile(path.join(dir, 'b.jpg'), Buffer.from('jpeg-bytes'));
  const backfillHash = sha256Hex(Buffer.from('backfill-original'));
  await fs.writeFile(
    path.join(dir, 'b.jpg.ocr.json'),
    JSON.stringify({ results: [], backfill: { sha256Original: backfillHash } }),
  );

  const cache = createHashCache({ dir, epoch: '1', logger: silent });
  const bySaved = await cache.lookup([sha256Hex(savedBytes)]);
  assert.equal(bySaved.imageName, '2026-01-01T00-00-00-000Z.webp');
  assert.equal(bySaved.epoch, '7');
  const byOriginal = await cache.lookup([originalHash]);
  assert.equal(byOriginal.imageName, '2026-01-01T00-00-00-000Z.webp');
  const byBackfill = await cache.lookup([backfillHash]);
  assert.equal(byBackfill.imageName, 'b.jpg');
  assert.equal(await cache.lookup([sha256Hex(Buffer.from('unknown'))]), null);
});

test('壊れた索引ファイルは再構築で回復する', async (t) => {
  const dir = await tempDir(t);
  await fs.writeFile(path.join(dir, 'hash-index.json'), '{broken');
  await fs.writeFile(path.join(dir, 'a.png'), Buffer.from('png-bytes'));
  const cache = createHashCache({ dir, epoch: '1', logger: silent });
  const entry = await cache.lookup([sha256Hex(Buffer.from('png-bytes'))]);
  assert.equal(entry.imageName, 'a.png');
});
