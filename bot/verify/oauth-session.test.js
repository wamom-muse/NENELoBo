// Cloudflare Tunnel 経由（ブラウザHTTPS / オリジンHTTP）でも
// セッションcookieが発行され、OAuth state照合を通ることの回帰テスト。
// 旧 toS-Verify-Bot の test/oauth-session.test.js の移植（DB・設定は注入する形に変更）。
import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from './server.js';

// better-sqlite3 のネイティブビルドなしで動かすため database をモック
const sessions = new Map();
const mockDb = {
  getSession: (sid) => sessions.get(sid),
  setSession: (sid, data, expires_at) => sessions.set(sid, { data, expires_at }),
  destroySession: (sid) => sessions.delete(sid),
  touchSession: () => {},
  deleteExpiredSessions: () => {},
  getMember: () => undefined,
  upsertJoin: () => {},
  setAssignedQuestions: () => {},
  incrementWrongStreak: () => 1,
  setCooldown: () => {},
  deleteMember: () => {},
};

const config = {
  guildId: '222',
  clientId: '123',
  clientSecret: 'dummy-secret',
  redirectUri: 'https://auth.example.com/auth/discord/callback',
  sessionSecret: 'test-session-secret',
  turnstileSiteKey: 'site-key',
  turnstileSecretKey: 'turnstile-secret',
  cooldownMinutes: 1,
  maxWrongStreak: 3,
  quizQuestionCount: 3,
  questionsPath: '/nonexistent/questions.json',
};

// Discord API への fetch をモック（トークン交換とユーザー取得）
const realFetch = global.fetch;
global.fetch = async (url, opts) => {
  const u = String(url);
  if (u.includes('discord.com/api/oauth2/token')) {
    return { ok: true, json: async () => ({ access_token: 'dummy' }) };
  }
  if (u.includes('discord.com/api/users/@me')) {
    return { ok: true, json: async () => ({ id: '999', username: 'tester' }) };
  }
  return realFetch(url, opts);
};

let srv;
let base;

before(async () => {
  const app = createServer({
    grantVerifiedRole: async () => {},
    grantUnverifiedRole: async () => {},
    hasUnverifiedRole: async () => false,
    hasVerifiedRole: async () => false,
    getMemberState: async () => ({ isMember: true, hasVerified: false, hasUnverified: false }),
  }, config, mockDb);
  await new Promise((resolve) => { srv = app.listen(0, resolve); });
  base = `http://127.0.0.1:${srv.address().port}`;
});

after(() => srv.close());

const tunnelHeaders = { 'x-forwarded-proto': 'https', 'x-forwarded-for': '203.0.113.1' };

test('トンネル経由でも Secure なセッションcookieが発行される', async () => {
  const res = await realFetch(`${base}/auth/discord`, {
    redirect: 'manual',
    headers: tunnelHeaders,
  });
  assert.equal(res.status, 302);
  const setCookie = res.headers.get('set-cookie');
  assert.ok(setCookie, 'Set-Cookie が無いと callback で state 照合に失敗する');
  assert.match(setCookie, /connect\.sid=/);
  assert.match(setCookie, /Secure/);
});

test('cookieを引き継げば callback の state 照合を通って /quiz へ進む', async () => {
  const start = await realFetch(`${base}/auth/discord`, {
    redirect: 'manual',
    headers: tunnelHeaders,
  });
  const cookie = start.headers.get('set-cookie').split(';')[0];
  const state = new URL(start.headers.get('location')).searchParams.get('state');
  assert.ok(state);

  const cb = await realFetch(
    `${base}/auth/discord/callback?code=dummy&state=${state}`,
    { redirect: 'manual', headers: { ...tunnelHeaders, cookie } },
  );
  assert.equal(cb.status, 302);
  assert.equal(cb.headers.get('location'), '/quiz');
});

test('cookieが無い callback は従来通り 400 で弾く', async () => {
  const cb = await realFetch(
    `${base}/auth/discord/callback?code=dummy&state=${'a'.repeat(64)}`,
    { redirect: 'manual', headers: tunnelHeaders },
  );
  assert.equal(cb.status, 400);
});
