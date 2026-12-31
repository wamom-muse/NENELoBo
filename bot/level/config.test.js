import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { resolveLevelConfig } from './config.js';
import { initLevel } from './index.js';

test('LEVEL_* 未設定なら未設定として無効（本体の既存envだけでは有効化しない）', () => {
  const { configured, enabled } = resolveLevelConfig({
    DISCORD_TOKEN: 'token',
    CLIENT_ID: '111',
    GUILD_ID: '222',
  });
  assert.equal(configured, false);
  assert.equal(enabled, false);
});

test('LEVEL_GUILD_ID だけではトークン・Client ID不足で無効化する', () => {
  const { configured, enabled, missing } = resolveLevelConfig({
    LEVEL_GUILD_ID: '222',
  });
  assert.equal(configured, true);
  assert.equal(enabled, false);
  assert.deepEqual(missing, ['DISCORD_TOKEN', 'CLIENT_ID']);
});

test('必須が揃えば有効化し、任意項目と既定値が解決される', () => {
  const { enabled, config } = resolveLevelConfig({
    LEVEL_GUILD_ID: '222',
    DISCORD_TOKEN: 'token',
    CLIENT_ID: '111',
    MENTION_USER_USUALLY_YOU: '333',
  });
  assert.equal(enabled, true);
  assert.equal(config.guildId, '222');
  assert.equal(config.rankingChannelId, null);
  assert.equal(config.mentionUserId, '333');
  assert.ok(config.dataDir.endsWith(path.join('level', 'data')) || config.dataDir === '/app/data/level');
});

test('LEVEL_DATA_DIR と LEVEL_RANKING_CHANNEL_ID を上書きできる', () => {
  const { config } = resolveLevelConfig({
    LEVEL_GUILD_ID: '222',
    DISCORD_TOKEN: 'token',
    CLIENT_ID: '111',
    LEVEL_DATA_DIR: '/tmp/level-data',
    LEVEL_RANKING_CHANNEL_ID: '444',
  });
  assert.equal(config.dataDir, '/tmp/level-data');
  assert.equal(config.rankingChannelId, '444');
});

test('initLevel: 未設定ならモックclientに何も登録せず無効を返す', async () => {
  const client = new EventEmitter();
  const result = await initLevel(client, {});
  assert.equal(result.enabled, false);
  assert.equal(result.reason, 'not-configured');
  assert.equal(client.eventNames().length, 0);
});

test('initLevel: 一部不足なら無効化して本体を落とさない', async () => {
  const client = new EventEmitter();
  const result = await initLevel(client, { LEVEL_GUILD_ID: '222' });
  assert.equal(result.enabled, false);
  assert.equal(result.reason, 'missing-config');
  assert.equal(client.eventNames().length, 0);
});

function mockClient() {
  const client = new EventEmitter();
  client.isReady = () => false;
  client.guilds = { cache: new Map(), fetch: async () => null };
  client.channels = { cache: new Map(), fetch: async () => null };
  client.users = { fetch: async () => ({ send: async () => {} }) };
  client.destroy = async () => {};
  return client;
}

test('initLevel: 設定時はDB作成・イベント登録・ready時コマンド登録まで進む', async () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-test-'));
  // example 設定をコピーして本番に近い形にする
  const levelDir = path.dirname(new URL(import.meta.url).pathname);
  for (const name of ['rewards', 'ranking_rewards', 'ranking_config']) {
    fs.copyFileSync(
      path.join(levelDir, `${name}.example.json`),
      path.join(dataDir, `${name}.json`),
    );
  }
  fs.mkdirSync(path.join(dataDir, 'config'), { recursive: true });
  fs.copyFileSync(
    path.join(levelDir, 'config', 'logic.example.json'),
    path.join(dataDir, 'config', 'logic.json'),
  );

  const client = mockClient();
  let registered = null;
  const result = await initLevel(
    client,
    {
      LEVEL_GUILD_ID: '222',
      DISCORD_TOKEN: 'dummy-token',
      CLIENT_ID: '111',
      LEVEL_DATA_DIR: dataDir,
      LEVEL_RANKING_CHANNEL_ID: '444',
    },
    { registerCommands: async (commands) => { registered = commands; } },
  );

  try {
    assert.equal(result.enabled, true);
    assert.ok(fs.existsSync(path.join(dataDir, 'level_system.db')));
    assert.ok(fs.existsSync(path.join(dataDir, 'ranking.db')));
    assert.equal(client.listenerCount('messageCreate'), 1);
    assert.equal(client.listenerCount('voiceStateUpdate'), 1);
    assert.equal(client.listenerCount('interactionCreate'), 1);

    client.emit('clientReady');
    // onReady は非同期ステップの連なりなので、登録が終わるまで待つ
    for (let i = 0; i < 50 && !registered; i++) {
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
    assert.ok(registered, 'ギルドコマンド登録が呼ばれること');
    assert.deepEqual(
      registered.map((c) => c.name),
      ['level', 'level-reload'],
    );
    assert.deepEqual(
      registered[0].options.map((o) => o.name),
      ['rank', 'top'],
    );
  } finally {
    result.service?.stop();
    fs.rmSync(dataDir, { recursive: true, force: true });
  }
});

test('messageCreate: 対象ギルドの発言でXPが付き、他ギルドでは付かない', async () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-test-'));
  const client = mockClient();
  const result = await initLevel(
    client,
    {
      LEVEL_GUILD_ID: '222',
      DISCORD_TOKEN: 'dummy-token',
      CLIENT_ID: '111',
      LEVEL_DATA_DIR: dataDir,
    },
    { registerCommands: async () => {} },
  );

  try {
    assert.equal(result.enabled, true);
    const member = {
      id: '999',
      user: { tag: 'tester#0001', bot: false },
      roles: { cache: new Map() },
    };
    const makeMessage = (guildId) => ({
      author: { id: '999', bot: false },
      guild: { id: guildId },
      member,
      channel: { send: async () => {} },
      content: 'x'.repeat(100),
    });

    client.emit('messageCreate', makeMessage('other-guild'));
    await new Promise((resolve) => setTimeout(resolve, 20));
    assert.equal(result.service.db.getAllUsersXp().length, 0);

    client.emit('messageCreate', makeMessage('222'));
    await new Promise((resolve) => setTimeout(resolve, 20));
    result.service.flushDbQueue();
    const user = result.service.db.getUser('999');
    assert.ok(user.t_xp > 0, `テキストXPが付くこと (t_xp=${user.t_xp})`);
  } finally {
    result.service?.stop();
    fs.rmSync(dataDir, { recursive: true, force: true });
  }
});

test('shutdown: 精算後に正常終了フラグを書いて exit(0) する', async () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-test-'));
  const client = mockClient();
  let destroyed = false;
  client.destroy = async () => { destroyed = true; };
  const result = await initLevel(
    client,
    {
      LEVEL_GUILD_ID: '222',
      DISCORD_TOKEN: 'dummy-token',
      CLIENT_ID: '111',
      LEVEL_DATA_DIR: dataDir,
    },
    { registerCommands: async () => {} },
  );

  try {
    assert.equal(result.enabled, true);
    let exitCode = null;
    await result.service.shutdown('SIGTERM', { exit: (code) => { exitCode = code; } });
    assert.equal(exitCode, 0);
    assert.equal(destroyed, true);
    assert.ok(fs.existsSync(path.join(dataDir, 'normal_shutdown.flag')));
  } finally {
    fs.rmSync(dataDir, { recursive: true, force: true });
  }
});

test('grantPomodoroXp: レート設定時はボイスXPへ、対象外ギルド・レート0では無効', async () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-test-'));
  fs.mkdirSync(path.join(dataDir, 'config'), { recursive: true });
  // ダミーのレートで付与経路だけを検証する（本番係数ではない）
  fs.writeFileSync(
    path.join(dataDir, 'config', 'logic.json'),
    JSON.stringify({ pomodoroXp: { xpPerFocusMinute: 2 } }),
  );
  const client = mockClient();
  const member = {
    id: '999',
    displayName: 'tester',
    user: { tag: 'tester#0001', username: 'tester', bot: false },
    roles: { cache: new Map() },
  };
  client.guilds.cache.set('222', {
    id: '222',
    members: {
      cache: new Map([['999', member]]),
      fetch: async () => member,
    },
  });
  const result = await initLevel(
    client,
    {
      LEVEL_GUILD_ID: '222',
      DISCORD_TOKEN: 'dummy',
      CLIENT_ID: '111',
      LEVEL_DATA_DIR: dataDir,
    },
    { registerCommands: async () => {} },
  );

  try {
    assert.equal(result.enabled, true);
    assert.equal(result.service.isPomodoroXpEnabled('222'), true);
    assert.equal(result.service.isPomodoroXpEnabled('other-guild'), false);

    // 対象外ギルドでは付与しない
    const rejected = await result.service.grantPomodoroXp({
      guildId: 'other-guild',
      entries: [{ userId: '999', focusSeconds: 3600 }],
    });
    assert.deepEqual(rejected, { enabled: false, grants: [] });

    // 60分滞在 × ダミーレート2 = 120 XP が v_xp へ入る
    const granted = await result.service.grantPomodoroXp({
      guildId: '222',
      entries: [
        { userId: '999', focusSeconds: 3600 },
        { userId: '888', focusSeconds: 10 },
      ],
    });
    assert.equal(granted.enabled, true);
    assert.deepEqual(granted.grants, [
      { userId: '999', displayName: 'tester', xp: 120 },
    ]);
    result.service.flushDbQueue();
    const user = result.service.db.getUser('999');
    assert.equal(user.v_xp, 120);
    assert.equal(user.t_xp, 0);
  } finally {
    result.service?.stop();
    fs.rmSync(dataDir, { recursive: true, force: true });
  }

  // レート未設定（既定0）では無効
  const dataDir2 = fs.mkdtempSync(path.join(os.tmpdir(), 'level-test-'));
  const client2 = mockClient();
  const result2 = await initLevel(
    client2,
    {
      LEVEL_GUILD_ID: '222',
      DISCORD_TOKEN: 'dummy',
      CLIENT_ID: '111',
      LEVEL_DATA_DIR: dataDir2,
    },
    { registerCommands: async () => {} },
  );
  try {
    assert.equal(result2.service.isPomodoroXpEnabled('222'), false);
    const rejected = await result2.service.grantPomodoroXp({
      guildId: '222',
      entries: [{ userId: '999', focusSeconds: 3600 }],
    });
    assert.deepEqual(rejected, { enabled: false, grants: [] });
  } finally {
    result2.service?.stop();
    fs.rmSync(dataDir2, { recursive: true, force: true });
  }
});

test('grantNewSongXp: 難易度ごと1回＋全難易度ボーナス、二重付与なし、金額0で無効', async () => {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'level-test-'));
  fs.mkdirSync(path.join(dataDir, 'config'), { recursive: true });
  // ダミーの金額で付与経路だけを検証する（本番係数ではない）
  fs.writeFileSync(
    path.join(dataDir, 'config', 'logic.json'),
    JSON.stringify({
      newSongXp: { xpPerDifficulty: 10, allDifficultiesBonusXp: 50 },
    }),
  );
  const client = mockClient();
  const member = {
    id: '999',
    displayName: 'tester',
    user: { tag: 'tester#0001', username: 'tester', bot: false },
    roles: { cache: new Map() },
  };
  client.guilds.cache.set('222', {
    id: '222',
    members: {
      cache: new Map([['999', member]]),
      fetch: async () => member,
    },
  });
  const result = await initLevel(
    client,
    {
      LEVEL_GUILD_ID: '222',
      DISCORD_TOKEN: 'dummy',
      CLIENT_ID: '111',
      LEVEL_DATA_DIR: dataDir,
    },
    { registerCommands: async () => {} },
  );
  const difficulties = ['EASY', 'NORMAL', 'MASTER'];
  try {
    assert.equal(result.service.isNewSongXpEnabled('222'), true);
    assert.equal(result.service.isNewSongXpEnabled('other-guild'), false);

    // 2難易度分だけ付与される
    const first = await result.service.grantNewSongXp({
      guildId: '222',
      rankingId: 'r1',
      difficulties,
      entries: [{ userId: '999', postedDifficulties: ['EASY', 'MASTER'] }],
    });
    assert.deepEqual(first.grants, [
      { userId: '999', displayName: 'tester', xp: 20 },
    ]);

    // 再集計（同じ投稿）では増えない。残り1難易度＋ボーナスだけ付く
    const second = await result.service.grantNewSongXp({
      guildId: '222',
      rankingId: 'r1',
      difficulties,
      entries: [{
        userId: '999',
        postedDifficulties: ['EASY', 'NORMAL', 'MASTER'],
      }],
    });
    assert.deepEqual(second.grants, [
      { userId: '999', displayName: 'tester', xp: 60 },
    ]);

    // 全難易度そろった後の再集計でも二重付与しない
    const third = await result.service.grantNewSongXp({
      guildId: '222',
      rankingId: 'r1',
      difficulties,
      entries: [{
        userId: '999',
        postedDifficulties: ['EASY', 'NORMAL', 'MASTER'],
      }],
    });
    assert.deepEqual(third.grants, []);

    // テキストXPへ入り、付与記録から部門集計できる
    const user = result.service.db.getUser('999');
    assert.equal(user.t_xp, 80);
    assert.equal(user.v_xp, 0);
    const grants = result.service.db.getNewSongXpGrants(0, Date.now());
    assert.equal(grants.length, 4);
    assert.equal(grants.reduce((sum, g) => sum + g.xp, 0), 80);

    // 終了時お知らせ用の集計（別ギルド・別ランキングでは空）
    assert.deepEqual(
      result.service.newSongXpSummary({ guildId: '222', rankingId: 'r1' }),
      [{ userId: '999', xp: 80, difficultyCount: 3, bonus: true }]);
    assert.deepEqual(
      result.service.newSongXpSummary({ guildId: 'other', rankingId: 'r1' }),
      []);
    assert.deepEqual(
      result.service.newSongXpSummary({ guildId: '222', rankingId: 'none' }),
      []);

    // 別ランキングでは改めて付与される
    const other = await result.service.grantNewSongXp({
      guildId: '222',
      rankingId: 'r2',
      difficulties,
      entries: [{ userId: '999', postedDifficulties: ['EASY'] }],
    });
    assert.deepEqual(other.grants, [
      { userId: '999', displayName: 'tester', xp: 10 },
    ]);
  } finally {
    result.service?.stop();
    fs.rmSync(dataDir, { recursive: true, force: true });
  }

  // 金額未設定（既定0）では無効で、付与記録も残らない
  const dataDir2 = fs.mkdtempSync(path.join(os.tmpdir(), 'level-test-'));
  const client2 = mockClient();
  client2.guilds.cache.set('222', {
    id: '222',
    members: {
      cache: new Map([['999', member]]),
      fetch: async () => member,
    },
  });
  const result2 = await initLevel(
    client2,
    {
      LEVEL_GUILD_ID: '222',
      DISCORD_TOKEN: 'dummy',
      CLIENT_ID: '111',
      LEVEL_DATA_DIR: dataDir2,
    },
    { registerCommands: async () => {} },
  );
  try {
    assert.equal(result2.service.isNewSongXpEnabled('222'), false);
    const rejected = await result2.service.grantNewSongXp({
      guildId: '222',
      rankingId: 'r1',
      difficulties,
      entries: [{ userId: '999', postedDifficulties: difficulties }],
    });
    assert.deepEqual(rejected, { enabled: false, grants: [] });
    assert.equal(
      result2.service.db.getNewSongXpGrants(0, Date.now()).length, 0);
  } finally {
    result2.service?.stop();
    fs.rmSync(dataDir2, { recursive: true, force: true });
  }
});
