import assert from 'node:assert/strict';
import test from 'node:test';
import { fetchRankingEntries, syncUserDirectory } from './dashboard-client.js';

const ENV = { DASHBOARD_INTERNAL_SECRET: 'test-secret' };

async function captureConsoleError(fn) {
  const lines = [];
  const original = console.error;
  console.error = (...args) => lines.push(args.join(' '));
  try {
    await fn();
  } finally {
    console.error = original;
  }
  return lines;
}

test('内部API接続失敗はスタックなしの1行で残る', async () => {
  const lines = await captureConsoleError(async () => {
    const result = await fetchRankingEntries(
      { guildId: 'g1', channelId: 'ch1', songTitle: '曲', startMs: 0, endMs: 1 },
      {
        env: ENV,
        fetchImpl: async () => {
          const err = new Error('The operation was aborted.');
          err.name = 'AbortError';
          throw err;
        },
      });
    assert.equal(result, null);
  });
  assert.equal(lines.length, 1);
  assert.ok(lines[0].includes('/internal/ranking-entries'));
  assert.ok(lines[0].includes('AbortError'));
  assert.ok(!lines[0].includes('\n'));
  assert.ok(!lines[0].includes('at '));
});

test('内部APIのHTTPエラーも1行で残る', async () => {
  const lines = await captureConsoleError(async () => {
    const ok = await syncUserDirectory('g1', [], {
      env: ENV,
      fetchImpl: async () => ({ ok: false, status: 503 }),
    });
    assert.equal(ok, false);
  });
  assert.equal(lines.length, 1);
  assert.ok(lines[0].includes('/internal/user-directory/sync'));
  assert.ok(lines[0].includes('503'));
});

import { fetchBestLedger } from './dashboard-client.js';

test('台帳参照はチャンネルで絞らずギルド単位で引く', async () => {
  let body = null;
  const rows = await fetchBestLedger(
    { guildId: 'g1', songTitle: 'テスト曲' },
    {
      env: ENV,
      fetchImpl: async (url, options) => {
        assert.ok(url.endsWith('/internal/best-ledger'));
        body = JSON.parse(options.body);
        return {
          ok: true,
          json: async () => ({ rows: [{ user_id: 'u1' }] }),
        };
      },
    });
  assert.deepEqual(body, { guild_id: 'g1', song_title: 'テスト曲' });
  assert.equal(rows.length, 1);
});
