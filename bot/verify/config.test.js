import { test } from 'node:test';
import assert from 'node:assert/strict';
import { resolveVerifyConfig } from './config.js';
import { initVerify } from './index.js';

const fullEnv = {
  CLIENT_ID: '111',
  DASHBOARD_DISCORD_CLIENT_SECRET: 'dashboard-secret',
  VERIFY_GUILD_ID: '222',
  VERIFY_VERIFIED_ROLE_ID: '333',
  VERIFY_UNVERIFIED_ROLE_ID: '444',
  VERIFY_SESSION_SECRET: 'session-secret',
  VERIFY_TURNSTILE_SITE_KEY: 'site-key',
  VERIFY_TURNSTILE_SECRET_KEY: 'turnstile-secret',
  VERIFY_BASE_URL: 'https://auth.example.com/',
};

test('VERIFY_* 未設定なら未設定として無効（本体の既存envだけでは有効化しない）', () => {
  const { configured, enabled } = resolveVerifyConfig({
    CLIENT_ID: '111',
    DASHBOARD_DISCORD_CLIENT_SECRET: 'dashboard-secret',
    VERIFY_BIND: '192.168.1.10',
  });
  assert.equal(configured, false);
  assert.equal(enabled, false);
});

test('一部だけ設定されていたら不足分を挙げて無効化する', () => {
  const { configured, enabled, missing } = resolveVerifyConfig({
    VERIFY_GUILD_ID: '222',
  });
  assert.equal(configured, true);
  assert.equal(enabled, false);
  assert.ok(missing.includes('VERIFY_SESSION_SECRET'));
  assert.ok(missing.includes('VERIFY_BASE_URL'));
});

test('必須envが揃えば有効化し、既定値と流用が効く', () => {
  const { enabled, missing, config } = resolveVerifyConfig(fullEnv);
  assert.equal(enabled, true);
  assert.deepEqual(missing, []);
  // CLIENT_ID とダッシュボードのシークレットを流用
  assert.equal(config.clientId, '111');
  assert.equal(config.clientSecret, 'dashboard-secret');
  // 末尾スラッシュを落として redirect URI を組み立てる
  assert.equal(config.baseUrl, 'https://auth.example.com');
  assert.equal(config.redirectUri, 'https://auth.example.com/auth/discord/callback');
  // 既定値は旧 auth-Bot と同じ
  assert.equal(config.port, 53752);
  assert.equal(config.joinTimeoutHours, 24);
  assert.equal(config.cooldownMinutes, 1);
  assert.equal(config.maxWrongStreak, 3);
  assert.equal(config.quizQuestionCount, 3);
  assert.match(config.dbPath, /data\.sqlite$/);
  assert.match(config.questionsPath, /questions\.json$/);
});

test('VERIFY_DISCORD_CLIENT_ID / SECRET と VERIFY_REDIRECT_URI が優先される', () => {
  const { config } = resolveVerifyConfig({
    ...fullEnv,
    VERIFY_DISCORD_CLIENT_ID: '999',
    VERIFY_DISCORD_CLIENT_SECRET: 'verify-secret',
    VERIFY_REDIRECT_URI: 'https://auth.example.com/custom/callback',
    VERIFY_PORT: '12345',
  });
  assert.equal(config.clientId, '999');
  assert.equal(config.clientSecret, 'verify-secret');
  assert.equal(config.redirectUri, 'https://auth.example.com/custom/callback');
  assert.equal(config.port, 12345);
});

test('initVerify は未設定・不足時に本体を落とさず無効化を返す', async () => {
  const dummyClient = { on() {}, once() {}, isReady: () => false };
  const unset = await initVerify(dummyClient, {});
  assert.equal(unset.enabled, false);
  assert.equal(unset.reason, 'not-configured');

  const partial = await initVerify(dummyClient, { VERIFY_GUILD_ID: '222' });
  assert.equal(partial.enabled, false);
  assert.equal(partial.reason, 'missing-config');
  assert.ok(partial.missing.length > 0);
});
