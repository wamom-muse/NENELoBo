import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createTtsLink, resolveTtsLinkConfig } from './tts-link.js';

const silentLog = { warn() {}, error() {} };

function fakeFetch(responses) {
  const calls = [];
  const fetchImpl = async (url, options) => {
    calls.push({ url, options });
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return {
      ok: next.ok,
      status: next.status,
      json: async () => next.body,
    };
  };
  return { calls, fetchImpl };
}

test('TTS連携: env未設定なら無効で何も送らない', async () => {
  const config = resolveTtsLinkConfig({});
  assert.equal(config.enabled, false);
  const { calls, fetchImpl } = fakeFetch([]);
  const link = createTtsLink(config, { fetchImpl, log: silentLog });
  assert.equal(link.enabled, false);
  assert.equal((await link.notifyStart('g', 'v', 't')).status, 'disabled');
  assert.equal((await link.notifyStop('g', 'v')).status, 'disabled');
  assert.equal(calls.length, 0);

  // URLだけ・シークレットだけでも無効
  assert.equal(
    resolveTtsLinkConfig({ TTS_INTERNAL_API_URL: 'http://127.0.0.1:50036' })
      .enabled,
    false,
  );
  assert.equal(
    resolveTtsLinkConfig({ TTS_INTERNAL_API_SECRET: 'x' }).enabled,
    false,
  );
});

test('TTS連携: 開始通知は認証ヘッダー付きで送り、成功済みは再送しない', async () => {
  const config = resolveTtsLinkConfig({
    TTS_INTERNAL_API_URL: 'http://192.168.0.10:50036/',
    TTS_INTERNAL_API_SECRET: 'secret-value',
    TTS_BOT_USER_IDS: '111, 222',
  });
  assert.equal(config.enabled, true);
  assert.deepEqual(config.botUserIds, ['111', '222']);
  const { calls, fetchImpl } = fakeFetch([
    { ok: true, status: 200, body: { status: 'started' } },
    { ok: true, status: 200, body: { status: 'stopped' } },
    { ok: true, status: 200, body: { status: 'started' } },
  ]);
  const link = createTtsLink(config, {
    fetchImpl,
    log: silentLog,
    retryDelayMs: 0,
  });

  const first = await link.notifyStart('g1', 'v1', 't1');
  assert.equal(first.status, 'started');
  assert.equal(calls[0].url, 'http://192.168.0.10:50036/internal/tts/start');
  assert.equal(
    calls[0].options.headers['X-TTS-Internal-Secret'],
    'secret-value',
  );
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    guild_id: 'g1',
    voice_channel_id: 'v1',
    text_channel_id: 't1',
  });

  // 参加のたびに再送しない
  assert.equal(
    (await link.notifyStart('g1', 'v1', 't1')).status,
    'already_notified',
  );
  assert.equal(calls.length, 1);

  // 停止後は再び開始できる
  await link.notifyStop('g1', 'v1');
  assert.equal(calls[1].url, 'http://192.168.0.10:50036/internal/tts/stop');
  assert.equal((await link.notifyStart('g1', 'v1', 't1')).status, 'started');
});

test('TTS連携: 接続失敗は1回リトライして、例外を投げず次回再試行できる', async () => {
  const config = resolveTtsLinkConfig({
    TTS_INTERNAL_API_URL: 'http://127.0.0.1:50036',
    TTS_INTERNAL_API_SECRET: 'secret-value',
  });
  const { calls, fetchImpl } = fakeFetch([
    new Error('ECONNREFUSED'),
    new Error('ECONNREFUSED'),
    { ok: true, status: 200, body: { status: 'started' } },
  ]);
  const link = createTtsLink(config, {
    fetchImpl,
    log: silentLog,
    retryDelayMs: 0,
  });
  const failed = await link.notifyStart('g1', 'v1', 't1');
  assert.equal(failed.ok, false);
  assert.equal(failed.status, 'unreachable');
  assert.equal(calls.length, 2);
  // 失敗は active に入らないので次の参加で再試行できる
  assert.equal((await link.notifyStart('g1', 'v1', 't1')).status, 'started');
});

test('TTS連携: conflict / no_free_child はリトライしない', async () => {
  const config = resolveTtsLinkConfig({
    TTS_INTERNAL_API_URL: 'http://127.0.0.1:50036',
    TTS_INTERNAL_API_SECRET: 'secret-value',
  });
  const { calls, fetchImpl } = fakeFetch([
    { ok: false, status: 409, body: { status: 'conflict' } },
    { ok: false, status: 503, body: { status: 'no_free_child' } },
    { ok: true, status: 200, body: { status: 'started' } },
  ]);
  const link = createTtsLink(config, {
    fetchImpl,
    log: silentLog,
    retryDelayMs: 0,
  });
  assert.equal((await link.notifyStart('g1', 'v1', 't1')).status, 'conflict');
  // conflict は手動セッションが読み上げ中なので再送しない
  assert.equal(
    (await link.notifyStart('g1', 'v1', 't1')).status,
    'already_notified',
  );
  assert.equal(
    (await link.notifyStart('g1', 'v2', 't2')).status,
    'no_free_child',
  );
  // 子不足は次の参加で再試行できる
  assert.equal((await link.notifyStart('g1', 'v2', 't2')).status, 'started');
  assert.equal(calls.length, 3);
});
