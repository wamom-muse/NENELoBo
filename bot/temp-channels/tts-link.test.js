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

test('TTS連携: Bot ID一覧を自動取得し、キャッシュとforce更新が効く', async () => {
  const config = resolveTtsLinkConfig({
    TTS_INTERNAL_API_URL: 'http://127.0.0.1:50036',
    TTS_INTERNAL_API_SECRET: 'secret-value',
    // 任意フォールバックは自動取得分と和集合になる
    TTS_BOT_USER_IDS: '999',
  });
  const { calls, fetchImpl } = fakeFetch([
    { ok: true, status: 200, body: { status: 'ok', bot_user_ids: ['100', '201'] } },
    { ok: true, status: 200, body: { status: 'ok', bot_user_ids: ['100', '201', '202'] } },
  ]);
  const link = createTtsLink(config, { fetchImpl, log: silentLog });
  assert.deepEqual(link.botUserIds, ['999']);

  const first = await link.refreshBotUserIds();
  assert.equal(first.ok, true);
  assert.equal(first.changed, true);
  assert.deepEqual(first.ids, ['999', '100', '201']);
  assert.equal(calls[0].url, 'http://127.0.0.1:50036/internal/tts/bots');
  assert.equal(calls[0].options.method, 'GET');
  assert.equal(calls[0].options.headers['X-TTS-Internal-Secret'], 'secret-value');

  // TTL内は再取得しない
  const cached = await link.refreshBotUserIds();
  assert.equal(cached.changed, false);
  assert.equal(calls.length, 1);

  // /child add 直後は force で新しい子を取り込む
  const forced = await link.refreshBotUserIds({ force: true });
  assert.equal(forced.changed, true);
  assert.deepEqual(link.botUserIds, ['999', '100', '201', '202']);
});

test('TTS連携: Bot ID取得失敗時はキャッシュ済み一覧で継続する', async () => {
  const config = resolveTtsLinkConfig({
    TTS_INTERNAL_API_URL: 'http://127.0.0.1:50036',
    TTS_INTERNAL_API_SECRET: 'secret-value',
  });
  const { fetchImpl } = fakeFetch([
    { ok: true, status: 200, body: { status: 'ok', bot_user_ids: ['100'] } },
    new Error('ECONNREFUSED'),
    { ok: false, status: 401, body: { status: 'unauthorized' } },
  ]);
  const link = createTtsLink(config, { fetchImpl, log: silentLog });
  assert.deepEqual((await link.refreshBotUserIds()).ids, ['100']);
  const failed = await link.refreshBotUserIds({ force: true });
  assert.equal(failed.ok, false);
  assert.equal(failed.changed, false);
  assert.deepEqual(failed.ids, ['100']);
  const unauthorized = await link.refreshBotUserIds({ force: true });
  assert.equal(unauthorized.ok, false);
  assert.deepEqual(link.botUserIds, ['100']);
});

test('announce: 鳩時計の再生依頼を契約通りのbodyで送る', async () => {
  const config = resolveTtsLinkConfig({
    TTS_INTERNAL_API_URL: 'http://tts-bot:50036',
    TTS_INTERNAL_API_SECRET: 'secret-value',
  });
  const { calls, fetchImpl } = fakeFetch([
    { ok: true, status: 200, body: { status: 'queued' } },
  ]);
  const link = createTtsLink(config, { fetchImpl, log: silentLog });
  const result = await link.announce('g1', 'v1', { repeat: 2, volume: 0.15 });
  assert.deepEqual(result, { ok: true, status: 'queued' });
  assert.equal(calls[0].url, 'http://tts-bot:50036/internal/tts/announce');
  assert.equal(calls[0].options.headers['X-TTS-Internal-Secret'], 'secret-value');
  assert.deepEqual(JSON.parse(calls[0].options.body), {
    guild_id: 'g1',
    voice_channel_id: 'v1',
    sound: 'cuckoo',
    repeat: 2,
    volume: 0.15,
  });
});

test('announce: repeat/volumeは契約範囲に丸める', async () => {
  const config = resolveTtsLinkConfig({
    TTS_INTERNAL_API_URL: 'http://tts-bot:50036',
    TTS_INTERNAL_API_SECRET: 'secret-value',
  });
  const { calls, fetchImpl } = fakeFetch([
    { ok: true, status: 200, body: { status: 'queued' } },
    { ok: true, status: 200, body: { status: 'queued' } },
  ]);
  const link = createTtsLink(config, { fetchImpl, log: silentLog });
  await link.announce('g1', 'v1', { repeat: 99, volume: 1 });
  await link.announce('g1', 'v1', { repeat: 0, volume: 0 });
  assert.equal(JSON.parse(calls[0].options.body).repeat, 4);
  assert.equal(JSON.parse(calls[0].options.body).volume, 0.3);
  assert.equal(JSON.parse(calls[1].options.body).repeat, 1);
  assert.equal(JSON.parse(calls[1].options.body).volume, 0.05);
});

test('announce: セッション無しは409 no_sessionをそのまま返す', async () => {
  const config = resolveTtsLinkConfig({
    TTS_INTERNAL_API_URL: 'http://tts-bot:50036',
    TTS_INTERNAL_API_SECRET: 'secret-value',
  });
  const { calls, fetchImpl } = fakeFetch([
    { ok: false, status: 409, body: { status: 'no_session' } },
  ]);
  const link = createTtsLink(config, { fetchImpl, log: silentLog });
  const result = await link.announce('g1', 'v1', { repeat: 1, volume: 0.15 });
  assert.deepEqual(result, { ok: false, status: 'no_session' });
  assert.equal(calls.length, 1);
});

test('announce: 到達不可はunreachableで、リトライしない（二重再生防止）', async () => {
  const config = resolveTtsLinkConfig({
    TTS_INTERNAL_API_URL: 'http://tts-bot:50036',
    TTS_INTERNAL_API_SECRET: 'secret-value',
  });
  const { calls, fetchImpl } = fakeFetch([new Error('ECONNREFUSED')]);
  const link = createTtsLink(config, {
    fetchImpl,
    log: silentLog,
    retryDelayMs: 0,
  });
  const result = await link.announce('g1', 'v1', { repeat: 3, volume: 0.15 });
  assert.deepEqual(result, { ok: false, status: 'unreachable' });
  assert.equal(calls.length, 1);
});

test('announce: env未設定ならdisabledで何も送らない', async () => {
  const config = resolveTtsLinkConfig({});
  const { calls, fetchImpl } = fakeFetch([]);
  const link = createTtsLink(config, { fetchImpl, log: silentLog });
  const result = await link.announce('g1', 'v1', { repeat: 1, volume: 0.15 });
  assert.deepEqual(result, { ok: false, status: 'disabled' });
  assert.equal(calls.length, 0);
});
