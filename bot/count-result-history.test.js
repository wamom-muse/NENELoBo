import assert from 'node:assert/strict';
import test from 'node:test';
import {
  addRecord,
  aspectBucket,
  createStats,
  finalizeStats,
  formatReport,
  isImageAttachment,
  monthKeyJst,
  normalizeMessage,
  parseArgs,
  snowflakeFromTimestamp,
  surveyHistory,
} from './count-result-history.js';

const img = (overrides = {}) => ({
  contentType: 'image/png',
  name: 'result.png',
  size: 1024 * 1024,
  width: 1920,
  height: 1080,
  ...overrides,
});

test('monthKeyJst は JST の年月を返す', () => {
  // 2026-12-31T16:00:00Z は JST では 2027-01-01 01:00
  assert.equal(monthKeyJst(Date.UTC(2026, 11, 31, 16, 0)), '2027-01');
  assert.equal(monthKeyJst(Date.UTC(2026, 11, 31, 14, 59)), '2026-12');
});

test('snowflakeFromTimestamp は Discord epoch 基準で単調増加する', () => {
  const a = BigInt(snowflakeFromTimestamp(1700000000000));
  const b = BigInt(snowflakeFromTimestamp(1700000001000));
  assert.ok(b > a);
  // 上位ビットから元のタイムスタンプを復元できる
  assert.equal(Number((a >> 22n) + 1420070400000n), 1700000000000);
});

test('isImageAttachment は contentType と拡張子の両方で判定する', () => {
  assert.equal(isImageAttachment(img()), true);
  assert.equal(isImageAttachment({ contentType: null, name: 'a.JPG' }), true);
  assert.equal(isImageAttachment({ contentType: 'video/mp4', name: 'a.mp4' }), false);
  assert.equal(isImageAttachment({ contentType: null, name: 'a.txt' }), false);
  assert.equal(isImageAttachment(null), false);
});

test('aspectBucket は比率で分類する', () => {
  assert.equal(aspectBucket(1920, 1080), 'wide');
  assert.equal(aspectBucket(1440, 1080), 'landscape');
  assert.equal(aspectBucket(1000, 1000), 'square');
  assert.equal(aspectBucket(1080, 1920), 'portrait');
  assert.equal(aspectBucket(null, 1080), 'unknown');
});

test('addRecord は人間と Bot を分けて集計する', () => {
  const stats = createStats();
  const base = Date.UTC(2026, 11, 1, 0, 0); // JST 2026-12-01 09:00
  addRecord(stats, { timestamp: base, authorId: 'u1', authorBot: false, attachments: [img()] });
  addRecord(stats, { timestamp: base, authorId: 'u1', authorBot: false, attachments: [] });
  addRecord(stats, { timestamp: base, authorId: 'bot1', authorBot: true, attachments: [img(), img()] });
  addRecord(stats, {
    timestamp: base,
    authorId: 'u2',
    authorBot: false,
    attachments: [{ contentType: 'video/mp4', name: 'a.mp4', size: 999 }],
  });

  const report = finalizeStats(stats);
  assert.equal(report.totals.messages, 4);
  assert.equal(report.totals.humanMessages, 3);
  assert.equal(report.totals.botMessages, 1);
  assert.equal(report.totals.imageAttachments, 3);
  assert.equal(report.totals.humanImageAttachments, 1);
  assert.equal(report.totals.humanMessagesWithImages, 1);
  assert.equal(report.totals.uniqueHumanAuthors, 2);
  assert.equal(report.byMonth.length, 1);
  assert.equal(report.byMonth[0].month, '2026-12');
  assert.equal(report.humanAspectBuckets.wide, 1);
  assert.ok(report.estimates.ocrHoursLow > 0);
});

test('normalizeMessage は discord.js の Message 形式を変換する', () => {
  const message = {
    id: '123',
    createdTimestamp: 1700000000000,
    author: { id: 'u1', bot: false },
    attachments: new Map([['a1', img({ id: 'att1', url: 'https://example.invalid/a.png' })]]),
  };
  const record = normalizeMessage(message);
  assert.equal(record.id, '123');
  assert.equal(record.authorBot, false);
  assert.equal(record.attachments.length, 1);
  assert.equal(record.attachments[0].contentType, 'image/png');
  assert.equal(record.attachments[0].id, 'att1');
  assert.equal(record.attachments[0].url, 'https://example.invalid/a.png');
});

function makeRecords(count, startTs, stepMs = 60_000) {
  // 新しい順に並べたレコード（id は古いほど小さい文字列として扱う）
  return Array.from({ length: count }, (_, i) => ({
    id: String(100000 - i),
    timestamp: startTs - i * stepMs,
    authorId: 'u1',
    authorBot: false,
    attachments: [img()],
  }));
}

test('surveyHistory は before カーソルでページを辿る', async () => {
  const all = makeRecords(250, Date.UTC(2026, 11, 1));
  const calls = [];
  const fetchPage = async (before) => {
    calls.push(before);
    const start = before === undefined
      ? 0
      : all.findIndex((r) => r.id === before) + 1;
    return all.slice(start, start + 100);
  };
  const { scanned, pages } = await surveyHistory(fetchPage, { delayMs: 0 });
  assert.equal(scanned, 250);
  assert.equal(pages, 3);
  assert.equal(calls[0], undefined);
  assert.equal(calls[1], all[99].id);
  assert.equal(calls[2], all[199].id);
});

test('surveyHistory は since より古いレコードで止まる', async () => {
  const startTs = Date.UTC(2026, 11, 1);
  const all = makeRecords(250, startTs);
  const sinceMs = startTs - 150 * 60_000;
  const fetchPage = async (before) => {
    const start = before === undefined
      ? 0
      : all.findIndex((r) => r.id === before) + 1;
    return all.slice(start, start + 100);
  };
  const { scanned, reachedSince } = await surveyHistory(fetchPage, {
    sinceMs,
    delayMs: 0,
  });
  assert.equal(scanned, 151); // since ちょうどのレコードを含む
  assert.equal(reachedSince, true);
});

test('surveyHistory は maxMessages で止まる', async () => {
  const all = makeRecords(250, Date.UTC(2026, 11, 1));
  const fetchPage = async (before) => {
    const start = before === undefined
      ? 0
      : all.findIndex((r) => r.id === before) + 1;
    return all.slice(start, start + 100);
  };
  const { scanned } = await surveyHistory(fetchPage, {
    maxMessages: 120,
    delayMs: 0,
  });
  assert.equal(scanned, 120);
});

test('surveyHistory はエラー時に途中までの集計を添えて投げる', async () => {
  let call = 0;
  const fetchPage = async () => {
    call += 1;
    if (call === 2) throw new Error('rate limited');
    return makeRecords(100, Date.UTC(2026, 11, 1));
  };
  await assert.rejects(
    surveyHistory(fetchPage, { delayMs: 0 }),
    (error) => {
      assert.equal(error.scanned, 100);
      assert.equal(error.partialStats.totals.messages, 100);
      return true;
    },
  );
});

test('parseArgs は既定で3年前から・引数で上書きできる', () => {
  const now = Date.UTC(2026, 11, 22);
  const defaults = parseArgs([], now);
  assert.ok(defaults.sinceMs < now);
  assert.equal(defaults.json, false);

  const args = parseArgs(
    ['--channel', '999', '--since', '2024-01-01', '--until', '2024-12-31',
     '--max-messages', '500', '--delay-ms', '0', '--json'],
    now,
  );
  assert.equal(args.channel, '999');
  // 2024-01-01 00:00 JST = 2023-12-31T15:00:00Z
  assert.equal(args.sinceMs, Date.UTC(2023, 11, 31, 15, 0));
  // until はその日の終わりまで含む
  assert.equal(args.untilMs, Date.UTC(2024, 11, 31, 15, 0) - 1);
  assert.equal(args.maxMessages, 500);
  assert.equal(args.delayMs, 0);
  assert.equal(args.json, true);

  assert.equal(parseArgs(['--since', 'all'], now).sinceMs, null);
  assert.throws(() => parseArgs(['--since', '2024/01/01'], now));
  assert.throws(() => parseArgs(['--unknown'], now));
});

test('formatReport は月別行を含むテキストを返す', () => {
  const stats = createStats();
  addRecord(stats, {
    timestamp: Date.UTC(2026, 11, 1),
    authorId: 'u1',
    authorBot: false,
    attachments: [img()],
  });
  const text = formatReport(finalizeStats(stats, { channelId: '1', channelName: 'result' }));
  assert.match(text, /リザルトチャンネル履歴 件数調査/);
  assert.match(text, /2026-12: 1 \/ 1 \/ 1 \//);
});

test('surveyHistory は onRecord で集計対象レコードを渡す', async () => {
  const all = makeRecords(150, Date.UTC(2026, 11, 1));
  const fetchPage = async (before) => {
    const start = before === undefined
      ? 0
      : all.findIndex((r) => r.id === before) + 1;
    return all.slice(start, start + 100);
  };
  const seen = [];
  await surveyHistory(fetchPage, { delayMs: 0, onRecord: (r) => seen.push(r.id) });
  assert.equal(seen.length, 150);
  assert.equal(seen[0], all[0].id);
});
