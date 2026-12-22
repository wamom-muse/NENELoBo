import assert from 'node:assert/strict';
import test from 'node:test';
import {
  classifyPrediction,
  convertForSave,
  entriesFromRecords,
  entryKey,
  extensionFor,
  formatSummaryReport,
  imageBaseName,
  ocrImage,
  parseBackfillArgs,
  processEntries,
  sortEntries,
  summarizePredictions,
} from './backfill-result-history.js';

const record = (overrides = {}) => ({
  id: 'm1',
  timestamp: Date.UTC(2026, 11, 1),
  authorId: 'u1',
  authorBot: false,
  attachments: [{
    id: 'a1',
    url: 'https://example.invalid/signed.png',
    contentType: 'image/png',
    name: 'result.png',
    size: 1000,
    width: 1920,
    height: 1080,
  }],
  ...overrides,
});

test('entriesFromRecords は人間の画像だけを古い順に取り出す', () => {
  const entries = entriesFromRecords([
    record({ id: 'm2', timestamp: Date.UTC(2026, 11, 2) }),
    record({ id: 'm1', timestamp: Date.UTC(2026, 11, 1) }),
    record({ id: 'm3', authorBot: true }),
    record({
      id: 'm4',
      attachments: [{ id: 'a9', contentType: 'video/mp4', name: 'a.mp4' }],
    }),
  ]);
  assert.equal(entries.length, 2);
  assert.equal(entries[0].messageId, 'm1');
  assert.equal(entries[1].messageId, 'm2');
  // 署名付きURLは manifest に含めない
  assert.equal('url' in entries[0], false);
  assert.equal(entryKey(entries[0]), 'm1-a1');
});

test('extensionFor は contentType を優先する', () => {
  assert.equal(extensionFor({ contentType: 'image/jpeg', name: 'a.png' }), 'jpg');
  assert.equal(extensionFor({ contentType: null, name: 'a.webp' }), 'webp');
  assert.equal(extensionFor({ contentType: null, name: 'a' }), 'png');
});

test('classifyPrediction は失敗種別を判定する', () => {
  const ok = classifyPrediction({
    results: [{ song_title: 'Calc.', song_difficulty: 'MASTER' }],
  });
  assert.equal(ok.ok, true);

  const titleNull = classifyPrediction({
    results: [{ song_title: null, song_difficulty: null }],
  });
  assert.equal(titleNull.titleNull, true);
  assert.equal(titleNull.difficultyNull, true);
  assert.equal(titleNull.ok, false);

  assert.equal(classifyPrediction({ results: [] }).noResult, true);
  assert.equal(classifyPrediction(null).noResult, true);

  const corrected = classifyPrediction({
    results: [{
      song_title: 'Calc.', song_difficulty: 'MASTER', counts_corrected: true,
    }],
  });
  assert.equal(corrected.ok, true);
  assert.equal(corrected.corrected, true);

  const multi = classifyPrediction({
    results: [
      { song_title: 'Calc.', song_difficulty: 'MASTER' },
      { song_title: 'Calc.', song_difficulty: null, disconnected: true },
    ],
  });
  assert.equal(multi.difficultyNull, true);
  assert.equal(multi.disconnected, true);
});

test('summarizePredictions は月別・アスペクト別に集計し未処理を分ける', () => {
  const entries = entriesFromRecords([
    record({ id: 'm1', timestamp: Date.UTC(2026, 10, 15) }),
    record({ id: 'm2', timestamp: Date.UTC(2026, 11, 15) }),
    record({ id: 'm3', timestamp: Date.UTC(2026, 11, 16) }),
  ]);
  const predictions = new Map([
    ['m1-a1', { results: [{ song_title: 'A', song_difficulty: 'MASTER' }] }],
    ['m2-a1', { results: [{ song_title: null, song_difficulty: null }] }],
    // m3 は未処理
  ]);
  const summary = summarizePredictions(entries, predictions);
  assert.equal(summary.totals.total, 2);
  assert.equal(summary.totals.ok, 1);
  assert.equal(summary.totals.titleNull, 1);
  assert.equal(summary.pending, 1);
  assert.equal(summary.byMonth.length, 2);
  assert.equal(summary.byAspect[0].aspect, 'wide');
  assert.equal(summary.byFormat[0].contentType, 'image/png');

  const text = formatSummaryReport(summary);
  assert.match(text, /過去リザルト OCR 集計/);
  assert.match(text, /曲名null: 1 \(50\.0%\)/);
});

test('ocrImage は 429 で retry_after を待って再試行する', async () => {
  let calls = 0;
  const sleeps = [];
  const fetchFn = async () => {
    calls += 1;
    if (calls === 1) {
      return {
        status: 429,
        ok: false,
        json: async () => ({ retry_after: 2 }),
        headers: { get: () => null },
      };
    }
    return {
      status: 200,
      ok: true,
      json: async () => ({ results: [{ song_title: 'Calc.' }] }),
    };
  };
  const prediction = await ocrImage(Buffer.from('x'), { contentType: 'image/png' }, {
    url: 'http://example.invalid/ocr',
    fetchFn,
    sleepFn: async (ms) => sleeps.push(ms),
  });
  assert.equal(calls, 2);
  assert.deepEqual(sleeps, [3000]);
  assert.equal(prediction.results[0].song_title, 'Calc.');
});

test('ocrImage は 400 で即座に失敗する', async () => {
  const fetchFn = async () => ({
    status: 400,
    ok: false,
    text: async () => 'bad image',
  });
  await assert.rejects(
    ocrImage(Buffer.from('x'), { contentType: 'image/png' }, {
      url: 'http://example.invalid/ocr',
      fetchFn,
      sleepFn: async () => {},
    }),
    /OCR HTTP 400/,
  );
});

test('processEntries は並行処理し、失敗を集めて続行する', async () => {
  const entries = entriesFromRecords(
    Array.from({ length: 10 }, (_, i) => record({ id: `m${i}` })),
  );
  let running = 0;
  let maxRunning = 0;
  const { processed, errors } = await processEntries(entries, async (entry) => {
    running += 1;
    maxRunning = Math.max(maxRunning, running);
    await new Promise((resolve) => setTimeout(resolve, 5));
    running -= 1;
    if (entry.messageId === 'm3') throw new Error('boom');
  }, { concurrency: 3 });
  assert.equal(processed, 10);
  assert.equal(errors.length, 1);
  assert.equal(errors[0].key, 'm3-a1');
  assert.ok(maxRunning <= 3);
  assert.ok(maxRunning >= 2);
});

test('processEntries の limit は処理件数を制限する', async () => {
  const entries = entriesFromRecords(
    Array.from({ length: 10 }, (_, i) => record({ id: `m${i}` })),
  );
  let count = 0;
  const { processed } = await processEntries(entries, async () => { count += 1; }, {
    concurrency: 2,
    limit: 4,
  });
  assert.equal(processed, 4);
  assert.equal(count, 4);
});

test('parseBackfillArgs はモードと上限を解釈する', () => {
  const now = Date.UTC(2026, 11, 22);
  const args = parseBackfillArgs(
    ['--limit', '50', '--concurrency', '1', '--report-only', '--json'],
    now,
  );
  assert.equal(args.limit, 50);
  assert.equal(args.concurrency, 1);
  assert.equal(args.mode, 'report');
  assert.equal(args.json, true);
  assert.equal(parseBackfillArgs([], now).mode, 'all');
  assert.equal(parseBackfillArgs(['--since', 'all'], now).sinceMs, null);
  assert.throws(() => parseBackfillArgs(['--limit', '0'], now));
  assert.throws(() => parseBackfillArgs(['--unknown'], now));
});

test('sortEntries は新しい順・古い順に並び替える', () => {
  const entries = entriesFromRecords([
    record({ id: 'm1', timestamp: Date.UTC(2026, 10, 1) }),
    record({ id: 'm2', timestamp: Date.UTC(2026, 11, 1) }),
    record({ id: 'm3', timestamp: Date.UTC(2026, 9, 1) }),
  ]);
  assert.deepEqual(
    sortEntries(entries).map((e) => e.messageId), ['m2', 'm1', 'm3'],
  );
  assert.deepEqual(
    sortEntries(entries, 'oldest').map((e) => e.messageId), ['m3', 'm1', 'm2'],
  );
  assert.equal(parseBackfillArgs(['--order', 'oldest']).order, 'oldest');
  assert.equal(parseBackfillArgs([]).order, 'newest');
  assert.throws(() => parseBackfillArgs(['--order', 'random']));
});

test('imageBaseName は投稿日時＋IDで時系列に並ぶ', () => {
  const [entry] = entriesFromRecords([record()]);
  // record の timestamp は 2026-12-01T00:00:00Z
  assert.equal(imageBaseName(entry), '2026-12-01T00-00-00-000Z-m1-a1');
});

test('convertForSave は PNG をロスレスWebPが小さい場合だけ変換する', async () => {
  const entry = { contentType: 'image/png', name: 'a.png' };
  const original = Buffer.alloc(1000, 1);
  const sharpSmall = () => ({
    metadata: async () => ({ format: 'png' }),
    webp: () => ({ toBuffer: async () => Buffer.alloc(400, 2) }),
  });
  const converted = await convertForSave(original, entry, sharpSmall);
  assert.equal(converted.ext, 'webp');
  assert.equal(converted.converted, true);
  assert.equal(converted.data.length, 400);

  const sharpLarge = () => ({
    metadata: async () => ({ format: 'png' }),
    webp: () => ({ toBuffer: async () => Buffer.alloc(2000, 2) }),
  });
  const kept = await convertForSave(original, entry, sharpLarge);
  assert.equal(kept.ext, 'png');
  assert.equal(kept.converted, false);

  // JPEG は変換しない
  const jpeg = await convertForSave(
    original, { contentType: 'image/jpeg', name: 'a.jpg' }, sharpSmall,
  );
  assert.equal(jpeg.ext, 'jpg');
  assert.equal(jpeg.converted, false);

  // 変換失敗時は元画像のまま
  const sharpBroken = () => ({
    metadata: async () => { throw new Error('broken'); },
  });
  const fallback = await convertForSave(original, entry, sharpBroken);
  assert.equal(fallback.ext, 'png');
});
