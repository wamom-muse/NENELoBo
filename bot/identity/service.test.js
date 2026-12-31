import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { PermissionFlagsBits } from 'discord.js';
import { createIdentityService, createNoopIdentity } from './service.js';
import { resolveIdentityConfig } from './config.js';

function makeService({ now } = {}) {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'identity-test-'));
  const client = new EventEmitter();
  client.isReady = () => false;
  client.guilds = { cache: new Map() };
  const registered = [];
  const service = createIdentityService(
    client,
    { dataDir, guildIds: [], token: 't', clientId: '111' },
    {
      registerGuildCommands: async (guildId, commands) => {
        registered.push({ guildId, commands });
      },
      ...(now ? { now } : {}),
    },
  );
  service.store.load();
  return { dataDir, client, service, registered };
}

function link(service, primaryId, subId) {
  const started = service.startLink(primaryId);
  assert.equal(started.ok, true);
  const confirmed = service.confirmLink(subId, started.code);
  assert.equal(confirmed.ok, true);
  return confirmed;
}

test('config: 既定で有効、IDENTITY_ENABLED=0で無効、保存先とギルドを上書きできる', () => {
  assert.equal(resolveIdentityConfig({}).enabled, true);
  assert.equal(resolveIdentityConfig({ IDENTITY_ENABLED: '0' }).enabled, false);
  const { config } = resolveIdentityConfig({
    IDENTITY_DATA_DIR: '/tmp/identity-data',
    IDENTITY_GUILD_IDS: '111, 222',
  });
  assert.equal(config.dataDir, '/tmp/identity-data');
  assert.deepEqual(config.guildIds, ['111', '222']);
});

test('連携: コード発行→別アカウントで確定、代表基準で参照できる', () => {
  const { service } = makeService();
  // 未連携は自分自身が代表
  assert.equal(service.resolvePrimary('main'), 'main');
  assert.deepEqual(service.linkedUserIds('main'), ['main']);

  const events = [];
  service.addLinkListener((payload) => events.push(payload));
  link(service, 'main', 'sub');

  assert.equal(service.resolvePrimary('sub'), 'main');
  assert.equal(service.resolvePrimary('main'), 'main');
  assert.deepEqual(service.linkedUserIds('sub'), ['main', 'sub']);
  assert.deepEqual(service.linkedUserIds('main'), ['main', 'sub']);
  assert.equal(service.isLinked('main', 'sub'), true);
  assert.equal(service.isLinked('main', 'other'), false);
  assert.deepEqual(service.expandUserIds(['sub', 'other', 'main']), ['main', 'sub', 'other']);
  assert.deepEqual(service.allGroups(), [
    { primaryId: 'main', memberIds: ['main', 'sub'] },
  ]);
  assert.deepEqual(events, [{ primaryId: 'main', subId: 'sub' }]);

  // 2つ目のサブも追加できる
  link(service, 'main', 'sub2');
  assert.deepEqual(service.linkedUserIds('sub2'), ['main', 'sub', 'sub2']);
});

test('連携: 同じアカウント・連携済み・グループマージは弾く', () => {
  const { service } = makeService();
  link(service, 'main', 'sub');
  link(service, 'other-main', 'other-sub');

  // サブはコードを発行できない
  assert.deepEqual(service.startLink('sub'), {
    ok: false,
    reason: 'already-sub',
    primaryId: 'main',
  });

  // 同じアカウントで confirm できない
  const own = service.startLink('solo');
  assert.equal(service.confirmLink('solo', own.code).reason, 'same-account');

  // 連携済みサブは別の代表へ付け替えできない
  const another = service.startLink('another-main');
  assert.equal(service.confirmLink('sub', another.code).reason, 'already-sub');

  // メンバーを持つ代表は他人のサブになれない（グループマージ不可）
  const third = service.startLink('third-main');
  assert.equal(service.confirmLink('other-main', third.code).reason, 'already-primary');

  // 失敗した confirm ではコードは消費されない
  assert.equal(service.confirmLink('fresh-sub', third.code).ok, true);
});

test('連携: コードは1回限り・期限切れ・再発行で旧コード無効', () => {
  let current = 1_000_000;
  const { service } = makeService({ now: () => current });

  const first = service.startLink('main');
  const second = service.startLink('main');
  assert.equal(service.confirmLink('sub', first.code).reason, 'invalid-code');
  assert.equal(service.confirmLink('sub', second.code).ok, true);
  // 使用済みコードは再利用できない
  assert.equal(service.confirmLink('sub2', second.code).reason, 'invalid-code');

  const expiring = service.startLink('main2');
  current += 10 * 60 * 1000 + 1;
  assert.equal(service.confirmLink('sub3', expiring.code).reason, 'invalid-code');

  // 大文字小文字は問わない
  const lower = service.startLink('main3');
  assert.equal(service.confirmLink('sub4', lower.code.toLowerCase()).ok, true);
});

test('連携: confirm失敗が続くと一時ロックされる', () => {
  const { service } = makeService();
  const started = service.startLink('main');
  for (let i = 0; i < 5; i++) {
    assert.equal(service.confirmLink('sub', 'WRONGCODE1').reason, 'invalid-code');
  }
  assert.equal(service.confirmLink('sub', started.code).reason, 'locked');
});

test('解除: サブだけ解除でき、代表・未連携は弾く。永続化される', () => {
  const { dataDir, service } = makeService();
  link(service, 'main', 'sub');

  assert.equal(service.unlink('main').reason, 'is-primary');
  assert.equal(service.unlink('nobody').reason, 'not-linked');

  const events = [];
  service.addUnlinkListener((payload) => events.push(payload));
  assert.deepEqual(service.unlink('sub'), { ok: true, primaryId: 'main', subId: 'sub' });
  assert.equal(service.resolvePrimary('sub'), 'sub');
  assert.deepEqual(events, [{ primaryId: 'main', subId: 'sub' }]);

  // 再連携してから別インスタンスで読み直しても残っている
  link(service, 'main', 'sub');
  const client = new EventEmitter();
  client.isReady = () => false;
  client.guilds = { cache: new Map() };
  const reloaded = createIdentityService(
    client,
    { dataDir, guildIds: [], token: 't', clientId: '111' },
    { registerGuildCommands: async () => {} },
  );
  reloaded.store.load();
  assert.equal(reloaded.resolvePrimary('sub'), 'main');
});

function fakeInteraction({ userId, subcommand, code = null, target = null, admin = false }) {
  const interaction = {
    guildId: 'guild1',
    user: { id: userId },
    member: {
      permissions: {
        has: (flag) => admin && flag === PermissionFlagsBits.Administrator,
      },
    },
    commandName: 'link',
    deferred: false,
    replied: false,
    replies: [],
    options: {
      getSubcommand: () => subcommand,
      getString: () => code,
      getUser: () => target,
    },
    isChatInputCommand: () => true,
    isRepliable: () => true,
    reply: async (payload) => {
      interaction.replied = true;
      interaction.replies.push(payload);
    },
    editReply: async (payload) => {
      interaction.replies.push(payload);
    },
  };
  return interaction;
}

test('コマンド: start/confirm/status/unlink（解除は管理者のみ）', async () => {
  const { service } = makeService();

  const start = fakeInteraction({ userId: 'main', subcommand: 'start' });
  await service.handleInteraction(start);
  const code = start.replies[0].content.match(/連携コード: \*\*([A-Z0-9]+)\*\*/)[1];
  assert.match(start.replies[0].content, /大きい方を残して/);

  const confirm = fakeInteraction({ userId: 'sub', subcommand: 'confirm', code });
  await service.handleInteraction(confirm);
  assert.match(confirm.replies[0].content, /連携したよ/);
  assert.equal(service.resolvePrimary('sub'), 'main');

  const status = fakeInteraction({ userId: 'sub', subcommand: 'status' });
  await service.handleInteraction(status);
  assert.match(status.replies[0].content, /<@main>（メイン）/);
  assert.match(status.replies[0].content, /<@sub>（サブ）/);

  // 管理者でないと解除できない
  const denied = fakeInteraction({
    userId: 'main',
    subcommand: 'unlink',
    target: { id: 'sub', bot: false },
  });
  await service.handleInteraction(denied);
  assert.match(denied.replies[0].content, /管理者だけ/);
  assert.equal(service.resolvePrimary('sub'), 'main');

  const unlink = fakeInteraction({
    userId: 'admin',
    subcommand: 'unlink',
    target: { id: 'sub', bot: false },
    admin: true,
  });
  await service.handleInteraction(unlink);
  assert.match(unlink.replies[0].content, /解除したよ/);
  assert.equal(service.resolvePrimary('sub'), 'sub');
});

test('noop identity: 全員自分自身が代表', () => {
  const identity = createNoopIdentity();
  assert.equal(identity.resolvePrimary('a'), 'a');
  assert.deepEqual(identity.linkedUserIds('a'), ['a']);
  assert.deepEqual(identity.expandUserIds(['a', 'b', 'a']), ['a', 'b']);
  assert.deepEqual(identity.allGroups(), []);
});
