import assert from 'node:assert/strict';
import test from 'node:test';
import { resolveAutomodConfig } from './config.js';
import { initAutomod } from './index.js';

test('ログチャンネル未設定なら無効', () => {
  const { enabled, reason } = resolveAutomodConfig({});
  assert.equal(enabled, false);
  assert.equal(reason, 'not-configured');
});

test('AUTOMOD_ENABLED=0 で無効化できる', () => {
  const { enabled, reason } = resolveAutomodConfig({
    AUTOMOD_ENABLED: '0',
    AUTOMOD_LOG_CHANNEL_ID: '999',
  });
  assert.equal(enabled, false);
  assert.equal(reason, 'disabled-by-env');
});

test('既定値とリスト解析', () => {
  const { enabled, config } = resolveAutomodConfig({
    AUTOMOD_LOG_CHANNEL_ID: '999',
    AUTOMOD_GUILD_IDS: '111, 222',
    AUTOMOD_EXEMPT_ROLE_IDS: '333',
    AUTOMOD_DUPLICATE_THRESHOLD: '5',
    AUTOMOD_FLOOD_THRESHOLD: '不正な値',
  });
  assert.equal(enabled, true);
  assert.deepEqual(config.guildIds, ['111', '222']);
  assert.deepEqual(config.exemptRoleIds, ['333']);
  assert.equal(config.duplicateThreshold, 5);
  assert.equal(config.floodThreshold, 6); // 不正値は既定値に倒れる
  assert.equal(config.newMemberHours, 24);
});

test('initAutomod は未設定でも本体を落とさず無効を返す', async () => {
  const result = await initAutomod({ on() {} }, {});
  assert.equal(result.enabled, false);
});
