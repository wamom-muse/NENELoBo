import assert from 'node:assert/strict';
import test from 'node:test';
import { PermissionFlagsBits } from 'discord.js';
import { resolveAutomodConfig } from './config.js';
import { createAutomodService } from './service.js';

const BASE = 1_700_000_000_000;

function makeService(env = {}) {
  const sent = [];
  const logChannel = {
    id: '999',
    async send(payload) { sent.push(payload); },
  };
  const client = {
    on() {},
    channels: {
      cache: new Map([['999', logChannel]]),
      async fetch() { return logChannel; },
    },
  };
  const { config } = resolveAutomodConfig({
    AUTOMOD_LOG_CHANNEL_ID: '999',
    ...env,
  });
  const service = createAutomodService(client, config, { now: () => BASE });
  return { service, sent };
}

function message(overrides = {}) {
  return {
    guild: { id: 'guild-1' },
    author: { id: 'user-1', bot: false, tag: 'user#0001' },
    webhookId: null,
    channel: { id: 'channel-1' },
    content: 'discord.gg/abc123',
    url: 'https://discord.com/channels/guild-1/channel-1/message-1',
    mentions: { users: new Map(), roles: new Map(), everyone: false },
    member: {
      joinedTimestamp: BASE - 60 * 60 * 1000, // 1時間前参加
      permissions: { has: () => false },
      roles: { cache: new Map() },
    },
    ...overrides,
  };
}

test('参加直後の招待リンクをログチャンネルへ流す（処罰はしない）', async () => {
  const { service, sent } = makeService();
  await service.onMessageCreate(message());
  assert.equal(sent.length, 1);
  const embed = sent[0].embeds[0].toJSON();
  assert.match(embed.title, /検知のみ/);
  assert.match(JSON.stringify(embed.fields), /招待リンク/);
});

test('管理者は検知対象外', async () => {
  const { service, sent } = makeService();
  await service.onMessageCreate(
    message({
      member: {
        joinedTimestamp: BASE - 60 * 60 * 1000,
        permissions: {
          has: (flag) => flag === PermissionFlagsBits.Administrator,
        },
        roles: { cache: new Map() },
      },
    }),
  );
  assert.equal(sent.length, 0);
});

test('Bot・DM・対象外ギルドは見ない', async () => {
  const { service, sent } = makeService({ AUTOMOD_GUILD_IDS: 'other-guild' });
  await service.onMessageCreate(message());
  await service.onMessageCreate(message({ guild: null }));
  await service.onMessageCreate(
    message({ author: { id: 'bot-1', bot: true, tag: 'bot#0001' } }),
  );
  assert.equal(sent.length, 0);
});
