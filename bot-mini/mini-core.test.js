import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, writeFile } from 'fs/promises';
import { tmpdir } from 'os';
import path from 'path';
import {
  RateLimiter,
  WatchStore,
  buildCommands,
  checkBackend,
  decideAutoLeave,
  formatIntervalSeconds,
  formatPingLines,
  helpLines,
  intEnv,
  parseIdList,
} from './mini-core.js';

test('コマンド定義: report が無く help がある', () => {
  const commands = buildCommands();
  const names = commands.map((c) => c.name);
  assert.ok(!names.includes('report'));
  assert.ok(names.includes('help'));
  assert.ok(names.includes('ping'));
  assert.ok(names.includes('calc'));
  assert.ok(names.includes('watch'));
  assert.ok(names.includes('リザルトを計算'));
});

test('コマンド定義: calc とコンテキストメニューはユーザーインストール対応', () => {
  const commands = buildCommands();
  for (const name of ['calc', 'リザルトを計算', 'help', 'ping', 'dashboard']) {
    const cmd = commands.find((c) => c.name === name);
    assert.deepEqual(cmd.integration_types, [0, 1], name);
    assert.deepEqual(cmd.contexts, [0, 1, 2], name);
  }
  const calc = commands.find((c) => c.name === 'calc');
  assert.equal(calc.options[0].type, 11); // ATTACHMENT
  assert.equal(calc.options[0].required, true);
  const menu = commands.find((c) => c.name === 'リザルトを計算');
  assert.equal(menu.type, 3); // MESSAGE コンテキストメニュー
});

test('コマンド定義: watch はギルド限定・管理権限必須', () => {
  const watch = buildCommands().find((c) => c.name === 'watch');
  assert.deepEqual(watch.integration_types, [0]);
  assert.deepEqual(watch.contexts, [0]);
  assert.equal(watch.default_member_permissions, String(1 << 5)); // ManageGuild
  assert.deepEqual(
    watch.options.map((o) => o.name),
    ['set', 'remove', 'status'],
  );
});

test('helpLines は現行コマンドをすべて含む', () => {
  const text = helpLines('https://example.com').join('\n');
  for (const word of ['/calc', '/watch set', '/dashboard', '/ping', '/help', 'リザルトを計算', 'DM']) {
    assert.ok(text.includes(word), word);
  }
  assert.ok(!text.includes('report'));
  // レート制限（既定2分に1回）も案内する
  assert.ok(text.includes('2分に1回'));
  assert.ok(helpLines(null, 90).join('\n').includes('90秒に1回'));
});

test('formatIntervalSeconds', () => {
  assert.equal(formatIntervalSeconds(120), '2分');
  assert.equal(formatIntervalSeconds(60), '1分');
  assert.equal(formatIntervalSeconds(90), '90秒');
});

test('RateLimiter: 上限を超えたら待ち時間を返す', () => {
  const limiter = new RateLimiter({ limit: 2, windowMs: 60_000 });
  const t0 = 1_000_000;
  assert.equal(limiter.check('u1', t0).ok, true);
  assert.equal(limiter.check('u1', t0 + 1000).ok, true);
  const blocked = limiter.check('u1', t0 + 2000);
  assert.equal(blocked.ok, false);
  assert.equal(blocked.retryAfterMs, 58_000);
  // 別キーは影響を受けない
  assert.equal(limiter.check('u2', t0 + 2000).ok, true);
  // ウィンドウが過ぎれば再び通る
  assert.equal(limiter.check('u1', t0 + 60_001).ok, true);
});

test('RateLimiter: 2分に1回（ユーザー制限の既定形）', () => {
  const limiter = new RateLimiter({ limit: 1, windowMs: 120_000 });
  const t0 = 1_000_000;
  assert.equal(limiter.check('u1', t0).ok, true);
  const blocked = limiter.check('u1', t0 + 60_000);
  assert.equal(blocked.ok, false);
  assert.equal(blocked.retryAfterMs, 60_000);
  assert.equal(limiter.check('u1', t0 + 120_001).ok, true);
});

test('RateLimiter.refund で未処理分を取り消せる', () => {
  const limiter = new RateLimiter({ limit: 1, windowMs: 120_000 });
  const t0 = 1_000_000;
  const first = limiter.check('u1', t0);
  assert.equal(first.ok, true);
  assert.equal(limiter.check('u1', t0 + 1000).ok, false);
  // 混雑・エラーで処理されなかったら戻してすぐ再送できる
  limiter.refund('u1', first.at);
  const retry = limiter.check('u1', t0 + 2000);
  assert.equal(retry.ok, true);
  // 関係ない時刻・キーの refund は無害
  limiter.refund('u1', 12345);
  limiter.refund('nobody', retry.at);
  assert.equal(limiter.check('u1', t0 + 3000).ok, false);
});

test('RateLimiter.prune で古いキーが消える', () => {
  const limiter = new RateLimiter({ limit: 1, windowMs: 1000 });
  limiter.check('a', 0);
  limiter.prune(5000);
  assert.equal(limiter.hits.size, 0);
});

async function tempStore() {
  const dir = await mkdtemp(path.join(tmpdir(), 'mini-watch-'));
  return new WatchStore(path.join(dir, 'sub', 'watch.json'));
}

test('WatchStore: 設定・永続化・読み直し（3項目だけ保存）', async () => {
  const store = await tempStore();
  await store.load();
  const now = new Date('2026-12-16T00:00:00Z');
  await store.set('111', '222', now);
  const raw = JSON.parse(await readFile(store.filePath, 'utf8'));
  assert.deepEqual(raw, {
    records: [{ guild_id: '111', channel_id: '222', last_ocr_at: now.toISOString() }],
  });
  const reloaded = new WatchStore(store.filePath);
  await reloaded.load();
  assert.deepEqual(reloaded.get('111'), raw.records[0]);
});

test('WatchStore: touch は同じチャンネルのときだけ更新する', async () => {
  const store = await tempStore();
  await store.load();
  await store.set('111', '222', new Date('2026-12-16T00:00:00Z'));
  assert.equal(await store.touch('111', '999', new Date('2026-12-17T00:00:00Z')), false);
  assert.equal(store.get('111').last_ocr_at, '2026-12-16T00:00:00.000Z');
  assert.equal(await store.touch('111', '222', new Date('2026-12-17T00:00:00Z')), true);
  assert.equal(store.get('111').last_ocr_at, '2026-12-17T00:00:00.000Z');
  assert.equal(await store.touch('unknown', '222'), false);
});

test('WatchStore: remove と壊れたファイルからの復旧', async () => {
  const store = await tempStore();
  await store.load();
  await store.set('111', '222');
  assert.equal(await store.remove('111'), true);
  assert.equal(await store.remove('111'), false);
  assert.equal(store.get('111'), null);

  await writeFile(store.filePath, '{broken json');
  const reloaded = new WatchStore(store.filePath);
  await reloaded.load();
  assert.deepEqual(reloaded.list(), []);
});

test('decideAutoLeave: 7日で退出、1日前から予告、免除と不正値は keep', () => {
  const day = 24 * 60 * 60 * 1000;
  const t0 = Date.parse('2026-12-16T00:00:00Z');
  const record = { guild_id: '111', channel_id: '222', last_ocr_at: new Date(t0).toISOString() };
  const opts = { leaveAfterMs: 7 * day, warnBeforeMs: day, exemptGuildIds: new Set() };
  assert.equal(decideAutoLeave(record, t0 + 5 * day, opts), 'keep');
  assert.equal(decideAutoLeave(record, t0 + 6 * day, opts), 'warn');
  assert.equal(decideAutoLeave(record, t0 + 7 * day - 1, opts), 'warn');
  assert.equal(decideAutoLeave(record, t0 + 7 * day, opts), 'leave');
  assert.equal(
    decideAutoLeave(record, t0 + 30 * day, { ...opts, exemptGuildIds: new Set(['111']) }),
    'keep',
  );
  assert.equal(decideAutoLeave({ ...record, last_ocr_at: null }, t0 + 30 * day, opts), 'keep');
  assert.equal(decideAutoLeave(null, t0, opts), 'keep');
});

test('intEnv / parseIdList', () => {
  assert.equal(intEnv({ A: '3' }, 'A', 7), 3);
  assert.equal(intEnv({ A: 'x' }, 'A', 7), 7);
  assert.equal(intEnv({ A: '0' }, 'A', 7), 7);
  assert.equal(intEnv({}, 'A', 7), 7);
  assert.deepEqual([...parseIdList(' 1, 2 ,,3 ')], ['1', '2', '3']);
  assert.deepEqual([...parseIdList('')], []);
});

test('checkBackend: 可否とキュー件数を返し、URLを含めない', async () => {
  const okFetch = async () => ({
    ok: true,
    clone() {
      return { json: async () => ({ status: 'ok', queue: { running: 1, waiting_high: 2, waiting_low: 3 } }) };
    },
  });
  const ok = await checkBackend('OCR', 'http://internal.example:1234/healthz', { fetchImpl: okFetch });
  assert.equal(ok.ok, true);
  assert.deepEqual(ok.queue, { running: 1, waiting_high: 2, waiting_low: 3 });
  assert.ok(!JSON.stringify(ok).includes('internal.example'));

  const ng = await checkBackend('OCR', 'http://internal.example/healthz', {
    fetchImpl: async () => { throw new Error('down'); },
  });
  assert.equal(ng.ok, false);
  assert.equal(ng.queue, null);
});

test('formatPingLines: 内部URL・ポートを含まない', () => {
  const lines = formatPingLines({
    gatewayMs: 42.4,
    backends: [
      { name: 'リザルト計算（OCR）', ok: true, ms: 12, queue: { running: 1, waiting_high: 1, waiting_low: 2 } },
      { name: 'ダッシュボード', ok: false, ms: 3000, queue: null },
    ],
  });
  const text = lines.join('\n');
  assert.ok(text.includes('42ms'));
  assert.ok(text.includes('実行中 1 / 待ち 3'));
  assert.ok(text.includes('❌'));
  assert.ok(!/https?:|:\d{4,5}\b/.test(text));
});
