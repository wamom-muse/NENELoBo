import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Collection } from 'discord.js';
import { initLevel } from './index.js';
import { createLevelDatabase } from './database.js';
import { createIdentityService } from '../identity/service.js';

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function makeIdentity() {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'identity-test-'));
  const client = new EventEmitter();
  client.isReady = () => false;
  client.guilds = { cache: new Map() };
  const identity = createIdentityService(
    client,
    { dataDir, guildIds: [], token: 't', clientId: '111' },
    { registerGuildCommands: async () => {} },
  );
  identity.store.load();
  return { identity, dataDir };
}

function link(identity, primaryId, subId) {
  const started = identity.startLink(primaryId);
  assert.equal(started.ok, true);
  assert.equal(identity.confirmLink(subId, started.code).ok, true);
}

function mockClient() {
  const client = new EventEmitter();
  client.isReady = () => false;
  client.guilds = { cache: new Map(), fetch: async () => null };
  client.channels = { cache: new Map(), fetch: async () => null };
  client.users = { fetch: async () => ({ send: async () => {} }) };
  client.destroy = async () => {};
  return client;
}

function makeMember(guild, id) {
  const member = {
    id,
    displayName: id,
    guild,
    user: { id, tag: `${id}#0001`, username: id, bot: false },
    roles: {
      cache: new Map(),
      add: async (roleId) => member.roles.cache.set(roleId, { id: roleId }),
      remove: async (roleId) => member.roles.cache.delete(roleId),
    },
    voice: {
      channelId: null,
      channel: null,
      selfMute: false,
      selfDeaf: false,
      mute: false,
      deaf: false,
    },
    send: async () => {},
  };
  return member;
}

function makeGuild(memberIds) {
  const guild = {
    id: '222',
    members: { cache: new Map(), fetch: null },
    voiceStates: { cache: new Map() },
    roles: { cache: new Map() },
  };
  const members = {};
  for (const id of memberIds) {
    members[id] = makeMember(guild, id);
    guild.members.cache.set(id, members[id]);
  }
  guild.members.fetch = async (id) => {
    const member = guild.members.cache.get(String(id));
    if (!member) {
      const err = new Error('Unknown Member');
      err.code = 10007;
      throw err;
    }
    return member;
  };
  return { guild, members };
}

async function startLevel({ identity, guild, logicConfig = null, rewards = null, dataDir = null }) {
  const dir = dataDir ?? fs.mkdtempSync(path.join(os.tmpdir(), 'level-identity-test-'));
  if (logicConfig) {
    fs.mkdirSync(path.join(dir, 'config'), { recursive: true });
    fs.writeFileSync(path.join(dir, 'config', 'logic.json'), JSON.stringify(logicConfig));
  }
  if (rewards) {
    fs.writeFileSync(path.join(dir, 'rewards.json'), JSON.stringify(rewards));
  }
  const client = mockClient();
  if (guild) client.guilds.cache.set('222', guild);
  const result = await initLevel(
    client,
    {
      LEVEL_GUILD_ID: '222',
      DISCORD_TOKEN: 'dummy',
      CLIENT_ID: '111',
      LEVEL_DATA_DIR: dir,
    },
    { registerCommands: async () => {}, identity },
  );
  assert.equal(result.enabled, true);
  return { client, service: result.service, dataDir: dir };
}

test('mergeLinkedUser: 部門ごとに大きい方、grants移行と重複排除、冪等', () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-db-test-'));
  const db = createLevelDatabase(path.join(dataDir, 'level_system.db'));
  try {
    db.bulkUpdateXp([
      { user_id: 'main', t_xp: 100, v_xp: 50, t_lvl: 2, v_lvl: 2, last_message_at: '1000' },
      { user_id: 'sub', t_xp: 300, v_xp: 10, t_lvl: 3, v_lvl: 1, last_message_at: '2000' },
    ]);
    // 同じ難易度の付与記録が両方にある＋サブだけの記録もある
    db.recordNewSongXpGrant({ rankingId: 'r1', userId: 'main', kind: 'difficulty', difficulty: 'EASY', xp: 10, grantedAt: 1 });
    db.recordNewSongXpGrant({ rankingId: 'r1', userId: 'sub', kind: 'difficulty', difficulty: 'EASY', xp: 10, grantedAt: 2 });
    db.recordNewSongXpGrant({ rankingId: 'r1', userId: 'sub', kind: 'difficulty', difficulty: 'MASTER', xp: 10, grantedAt: 3 });

    const calcLevel = (xp) => (xp >= 200 ? 3 : xp >= 50 ? 2 : 1);
    const merged = db.mergeLinkedUser('main', 'sub', calcLevel);
    assert.deepEqual(merged, {
      user_id: 'main',
      t_xp: 300,
      t_lvl: 3,
      v_xp: 50,
      v_lvl: 2,
      last_message_at: '2000',
    });
    const sub = db.getUser('sub');
    assert.equal(sub.t_xp, 0);
    assert.equal(sub.v_xp, 0);
    assert.equal(sub.last_message_at, null);

    const grants = db.getNewSongXpGrantsForRanking('r1');
    assert.equal(grants.length, 2);
    assert.ok(grants.every((g) => g.user_id === 'main'));

    // 再実行しても変わらない
    assert.deepEqual(db.mergeLinkedUser('main', 'sub', calcLevel), merged);
    assert.equal(db.getNewSongXpGrantsForRanking('r1').length, 2);

    // ランキングにサブ垢が残らない
    assert.deepEqual(db.getTopUsers('total_xp').map((u) => u.user_id), ['main', 'sub']);
    assert.equal(db.getTopUsers('total_xp')[1].total_xp, 0);
  } finally {
    db.close();
    fs.rmSync(dataDir, { recursive: true, force: true });
  }
});

test('連携時マージ＋サブ垢の発言は代表行へ、クールダウン共有', async () => {
  const { identity, dataDir: identityDir } = makeIdentity();
  const { guild, members } = makeGuild(['main', 'sub']);
  const { client, service, dataDir } = await startLevel({ identity, guild });
  try {
    service.db.bulkUpdateXp([
      { user_id: 'main', t_xp: 100, v_xp: 50, t_lvl: 2, v_lvl: 2, last_message_at: null },
      { user_id: 'sub', t_xp: 300, v_xp: 10, t_lvl: 3, v_lvl: 1, last_message_at: null },
    ]);

    // 連携確定で即マージされる（合算ではなく大きい方）
    link(identity, 'main', 'sub');
    assert.equal(service.db.getUser('main').t_xp, 300);
    assert.equal(service.db.getUser('main').v_xp, 50);
    assert.equal(service.db.getUser('sub').t_xp, 0);

    const makeMessage = (member) => ({
      author: { id: member.id, bot: false },
      guild: { id: '222' },
      member,
      channel: { send: async () => {} },
      content: 'x'.repeat(100),
    });

    // サブ垢の発言で代表行が増える
    client.emit('messageCreate', makeMessage(members.sub));
    await sleep(20);
    service.flushDbQueue();
    const afterSub = service.db.getUser('main').t_xp;
    assert.ok(afterSub > 300, `代表行へ入ること (t_xp=${afterSub})`);
    assert.equal(service.db.getUser('sub').t_xp, 0);

    // 直後のメイン垢発言はクールダウン共有で増えない
    client.emit('messageCreate', makeMessage(members.main));
    await sleep(20);
    service.flushDbQueue();
    assert.equal(service.db.getUser('main').t_xp, afterSub);
  } finally {
    service.stop();
    fs.rmSync(dataDir, { recursive: true, force: true });
    fs.rmSync(identityDir, { recursive: true, force: true });
  }
});

test('起動時マージ: level無効中に連携された分を回収する', async () => {
  const { identity, dataDir: identityDir } = makeIdentity();
  link(identity, 'main', 'sub');

  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-identity-test-'));
  const seedDb = createLevelDatabase(path.join(dataDir, 'level_system.db'));
  seedDb.bulkUpdateXp([
    { user_id: 'main', t_xp: 10, v_xp: 500, t_lvl: 1, v_lvl: 5, last_message_at: null },
    { user_id: 'sub', t_xp: 400, v_xp: 20, t_lvl: 4, v_lvl: 1, last_message_at: null },
  ]);
  seedDb.close();

  const { guild } = makeGuild(['main', 'sub']);
  const { service } = await startLevel({ identity, guild, dataDir });
  try {
    assert.equal(service.db.getUser('main').t_xp, 400);
    assert.equal(service.db.getUser('main').v_xp, 500);
    assert.equal(service.db.getUser('sub').t_xp, 0);
    assert.equal(service.db.getUser('sub').v_xp, 0);
  } finally {
    service.stop();
    fs.rmSync(dataDir, { recursive: true, force: true });
    fs.rmSync(identityDir, { recursive: true, force: true });
  }
});

test('新曲・ポモドーロEXP: 連携アカウント同士で二重付与しない', async () => {
  const { identity, dataDir: identityDir } = makeIdentity();
  link(identity, 'main', 'sub');
  const { guild } = makeGuild(['main', 'sub']);
  const { service, dataDir } = await startLevel({
    identity,
    guild,
    logicConfig: {
      newSongXp: { xpPerDifficulty: 10, allDifficultiesBonusXp: 50 },
      pomodoroXp: { xpPerFocusMinute: 2 },
    },
  });
  try {
    // サブ垢の投稿で代表行へ付与され、メイン垢の再投稿では増えない
    const first = await service.grantNewSongXp({
      guildId: '222',
      rankingId: 'r1',
      difficulties: ['EASY', 'MASTER'],
      entries: [{ userId: 'sub', postedDifficulties: ['EASY'] }],
    });
    assert.deepEqual(first.grants, [{ userId: 'sub', displayName: 'sub', xp: 10 }]);
    const second = await service.grantNewSongXp({
      guildId: '222',
      rankingId: 'r1',
      difficulties: ['EASY', 'MASTER'],
      entries: [{ userId: 'main', postedDifficulties: ['EASY'] }],
    });
    assert.deepEqual(second.grants, []);
    assert.equal(service.db.getUser('main').t_xp, 10);
    assert.deepEqual(
      service.newSongXpSummary({ guildId: '222', rankingId: 'r1' }),
      [{ userId: 'main', xp: 10, difficultyCount: 1, bonus: false }],
    );

    // ポモドーロは両アカウント参加でも1人分だけ
    const pomodoro = await service.grantPomodoroXp({
      guildId: '222',
      entries: [
        { userId: 'main', focusSeconds: 3600 },
        { userId: 'sub', focusSeconds: 3600 },
      ],
    });
    assert.equal(pomodoro.grants.length, 1);
    assert.equal(pomodoro.grants[0].xp, 120);
    service.flushDbQueue();
    assert.equal(service.db.getUser('main').v_xp, 120);
    assert.equal(service.db.getUser('sub').v_xp, 0);
  } finally {
    service.stop();
    fs.rmSync(dataDir, { recursive: true, force: true });
    fs.rmSync(identityDir, { recursive: true, force: true });
  }
});

test('ボイスXP: 同時入室でも1人分、片方退出で継続、連携だけならぼっち判定', async () => {
  const { identity, dataDir: identityDir } = makeIdentity();
  link(identity, 'main', 'sub');
  const { guild, members } = makeGuild(['main', 'sub', 'guest']);
  const { client, service, dataDir } = await startLevel({ identity, guild });
  const channel = { id: 'vc1', members: new Collection() };
  const voiceState = (member, channelId) => ({
    guild,
    member,
    channelId,
    selfMute: false,
    selfDeaf: false,
    mute: false,
    deaf: false,
  });
  const join = async (member) => {
    channel.members.set(member.id, member);
    member.voice.channelId = 'vc1';
    member.voice.channel = channel;
    client.emit('voiceStateUpdate', voiceState(member, null), voiceState(member, 'vc1'));
    await sleep(10);
  };
  const leave = async (member) => {
    channel.members.delete(member.id);
    member.voice.channelId = null;
    member.voice.channel = null;
    client.emit('voiceStateUpdate', voiceState(member, 'vc1'), voiceState(member, null));
    await sleep(10);
  };
  try {
    await join(members.main);
    await join(members.sub);
    // 追跡は代表キーで1件だけ。連携アカウントだけのVCはぼっちレート
    assert.deepEqual([...service.activeVoiceUsers.keys()], ['main']);
    const entry = service.activeVoiceUsers.get('main');
    assert.equal(entry.members.size, 2);
    assert.ok(Math.abs(entry.rate - 1 / 60) < 1e-9, `ぼっちレート (rate=${entry.rate})`);

    // ゲストが入るとスピーカーレートへ切り替わる
    await join(members.guest);
    assert.ok(Math.abs(entry.rate - 5 / 60) < 1e-9, `スピーカーレート (rate=${entry.rate})`);

    // 60秒経過したことにする
    entry.joinTime = Date.now() - 60000;

    // サブ垢が抜けても追跡は継続し、精算分は溜まったまま
    await leave(members.sub);
    assert.equal(service.activeVoiceUsers.has('main'), true);
    assert.ok(entry.pendingXp > 4.5 && entry.pendingXp < 5.5,
      `1人分だけ精算 (pendingXp=${entry.pendingXp})`);

    // メイン垢も抜けたら代表行へ入る
    await leave(members.main);
    assert.equal(service.activeVoiceUsers.has('main'), false);
    service.flushDbQueue();
    const main = service.db.getUser('main');
    assert.ok(main.v_xp > 4.5 && main.v_xp < 5.5, `代表行へ入る (v_xp=${main.v_xp})`);
    const subRow = service.db.getAllUsersXp().find((u) => u.user_id === 'sub');
    assert.ok(!subRow || subRow.v_xp === 0, 'サブ垢の行には入らない');
  } finally {
    service.stop();
    fs.rmSync(dataDir, { recursive: true, force: true });
    fs.rmSync(identityDir, { recursive: true, force: true });
  }
});

test('レベル報酬ロールは連携全アカウントへ付く', async () => {
  const { identity, dataDir: identityDir } = makeIdentity();
  link(identity, 'main', 'sub');
  const { guild, members } = makeGuild(['main', 'sub']);
  const { client, service, dataDir } = await startLevel({
    identity,
    guild,
    rewards: {
      TEXT_REWARDS: { 2: { add_roles: ['role-x'], remove_roles: [] } },
    },
  });
  try {
    // サブ垢の長文発言でテキストLv2到達（既定曲線で40XP）
    client.emit('messageCreate', {
      author: { id: 'sub', bot: false },
      guild: { id: '222' },
      member: members.sub,
      channel: { send: async () => {} },
      content: 'x'.repeat(10000),
    });
    for (let i = 0; i < 50; i++) {
      if (members.main.roles.cache.has('role-x') && members.sub.roles.cache.has('role-x')) break;
      await sleep(100);
    }
    assert.equal(members.sub.roles.cache.has('role-x'), true);
    assert.equal(members.main.roles.cache.has('role-x'), true);
  } finally {
    service.stop();
    fs.rmSync(dataDir, { recursive: true, force: true });
    fs.rmSync(identityDir, { recursive: true, force: true });
  }
});
