import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import {
  AnnouncementRankingStore,
  canEnableAction,
  migrateEnvSettings,
} from './store.js';

function tempDir(t) {
  const dir = fs.mkdtempSync(path.join(process.cwd(), '.annrank-test-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

test('.env移行: ネタバレとマイセカイはOFF、他は現行維持', () => {
  const guilds = migrateEnvSettings({
    GUILD_ID: 'g1,g2',
    ANNOUNCEMENT_CHANNEL_ID: 'c1,c2',
    EVENT_CHANNEL_ID: 'v1',
    ANNOUNCEMENT_ROLE_IDS: 'r1,0',
    SPOILER_GUILD_ID: 'g1',
    SPOILER_CHANNEL_ID: 'sc',
    SPOILER_ROLE_ID: 'sr',
    SPOILER_NOTICE_CHANNEL_ID: 'sn',
    MYSEKAI_GUILD_ID: 'g1',
    MYSEKAI_TITLE_CHANNEL: 'mc',
  });
  assert.equal(guilds.g1.announcement.enabled, true);
  assert.equal('mention' in guilds.g1.announcement, false);
  assert.equal(guilds.g1.dm.enabled, true);
  assert.equal(guilds.g1.broadcast.enabled, true);
  assert.equal(guilds.g1.spoiler.enabled, false);
  assert.equal(guilds.g1.spoiler.channelId, 'sc');
  assert.equal(guilds.g1.mysekai.enabled, false);
  assert.equal(guilds.g1.mysekai.channelId, 'mc');
  assert.equal(guilds.g1.ranking.enabled, false);
  assert.equal(guilds.g1.ranking.resultChannelId, null);
  assert.equal(guilds.g1.ranking.boardChannelId, null);
  // 2つ目のギルドは開催VC無しで放送局OFF。旧ロールIDは移行しない
  assert.equal('mention' in guilds.g2.announcement, false);
  assert.equal(guilds.g2.broadcast.enabled, false);
});

test('宛先が無いアクションは有効化できない', () => {
  const guilds = migrateEnvSettings({ GUILD_ID: 'g1' });
  assert.equal(canEnableAction(guilds.g1, 'ranking').ok, false);
  guilds.g1.ranking.resultChannelId = 'c1';
  const partial = canEnableAction(guilds.g1, 'ranking');
  assert.equal(partial.ok, false);
  assert.match(partial.reason, /ボードチャンネル/);
  guilds.g1.ranking.boardChannelId = 'c2';
  assert.equal(canEnableAction(guilds.g1, 'ranking').ok, true);
});

test('初回ロードで移行とカーソル初期化、再ロードで復元', (t) => {
  const dir = tempDir(t);
  const env = { GUILD_ID: 'g1', ANNOUNCEMENT_CHANNEL_ID: 'c1' };
  const store = new AnnouncementRankingStore(dir, { env });
  store.load({ initialCursorMs: 123456 });
  assert.equal(store.state.cursorMs, 123456);
  assert.equal(store.guildSettings('g1').announcement.channelId, 'c1');
  store.updateGuildSettings('g1', (s) => {
    s.ranking.resultChannelId = 'rc';
    s.ranking.boardChannelId = 'bc';
    s.ranking.enabled = true;
  }, 'admin-1');

  const reloaded = new AnnouncementRankingStore(dir, { env: {} });
  reloaded.load({ initialCursorMs: 999 });
  assert.equal(reloaded.state.cursorMs, 123456);
  assert.equal(reloaded.guildSettings('g1').ranking.enabled, true);
  assert.equal(reloaded.guildSettings('g1').updatedBy, 'admin-1');
});

test('壊れた状態ファイルは退避して初期化する', (t) => {
  const dir = tempDir(t);
  fs.writeFileSync(path.join(dir, 'state.json'), '{broken');
  const store = new AnnouncementRankingStore(dir, {
    env: {},
    logger: { error() {} },
  });
  store.load({ initialCursorMs: 42 });
  assert.equal(store.state.cursorMs, 42);
  const files = fs.readdirSync(dir);
  assert.ok(files.some((f) => f.startsWith('state.json.broken-')));
});

test('DM購読は既定OFFで、ON/OFFが永続化される', (t) => {
  const dir = tempDir(t);
  const store = new AnnouncementRankingStore(dir, { env: {} });
  store.load({ initialCursorMs: 0 });
  assert.equal(store.isDmSubscribed('g1', 'user-1'), false);
  assert.deepEqual(store.dmSubscribers('g1'), []);
  store.setDmSubscription('g1', 'user-1', true);
  store.setDmSubscription('g1', 'user-2', true);
  store.setDmSubscription('g1', 'user-2', false);
  assert.deepEqual(store.dmSubscribers('g1'), ['user-1']);

  const reloaded = new AnnouncementRankingStore(dir, { env: {} });
  reloaded.load({ initialCursorMs: 0 });
  assert.equal(reloaded.isDmSubscribed('g1', 'user-1'), true);
  assert.equal(reloaded.isDmSubscribed('g1', 'user-2'), false);
});

test('旧設定のmentionが残っていても無視して読める', (t) => {
  const dir = tempDir(t);
  fs.writeFileSync(path.join(dir, 'state.json'), JSON.stringify({
    version: 1,
    cursorMs: 0,
    guilds: {
      g1: {
        announcement: {
          enabled: true,
          channelId: 'c1',
          mention: { type: 'role', roleId: 'r1' },
        },
      },
    },
  }));
  const store = new AnnouncementRankingStore(dir, { env: {} });
  store.load({ initialCursorMs: 0 });
  assert.equal(store.guildSettings('g1').announcement.channelId, 'c1');
  assert.equal('mention' in store.guildSettings('g1').announcement, false);
  assert.equal(store.guildSettings('g1').dm.enabled, true);
});

test('旧ランキング設定channelIdは両チャンネルへ移行する', (t) => {
  const dir = tempDir(t);
  fs.writeFileSync(path.join(dir, 'state.json'), JSON.stringify({
    version: 1,
    cursorMs: 0,
    guilds: {
      g1: { ranking: { enabled: true, channelId: 'old-ch' } },
      g2: {
        ranking: {
          enabled: false, channelId: 'old-ch', boardChannelId: 'board-ch',
        },
      },
    },
  }));
  const store = new AnnouncementRankingStore(dir, { env: {} });
  store.load({ initialCursorMs: 0 });
  const g1 = store.guildSettings('g1').ranking;
  assert.equal(g1.resultChannelId, 'old-ch');
  assert.equal(g1.boardChannelId, 'old-ch');
  assert.equal('channelId' in g1, false);
  assert.equal(canEnableAction(store.guildSettings('g1'), 'ranking').ok, true);
  // 新しい設定が入っている側は上書きしない
  const g2 = store.guildSettings('g2').ranking;
  assert.equal(g2.resultChannelId, 'old-ch');
  assert.equal(g2.boardChannelId, 'board-ch');
});

test('復刻設定が無い旧stateは新曲チャレンジONのギルドでONへ移行する', (t) => {
  const dir = tempDir(t);
  fs.writeFileSync(path.join(dir, 'state.json'), JSON.stringify({
    version: 1,
    cursorMs: 0,
    guilds: {
      g1: {
        ranking: {
          enabled: true, resultChannelId: 'r', boardChannelId: 'b',
        },
      },
      g2: { ranking: { enabled: false } },
      g3: {
        ranking: {
          enabled: true, resultChannelId: 'r', boardChannelId: 'b',
        },
        revival: { enabled: false },
      },
    },
  }));
  const store = new AnnouncementRankingStore(dir, { env: {} });
  store.load({ initialCursorMs: 0 });
  assert.equal(store.guildSettings('g1').revival.enabled, true);
  assert.equal(store.guildSettings('g2').revival.enabled, false);
  // 明示OFFは上書きしない
  assert.equal(store.guildSettings('g3').revival.enabled, false);
  assert.equal(canEnableAction(store.guildSettings('g1'), 'revival').ok, true);
  assert.equal(canEnableAction(store.guildSettings('g2'), 'revival').ok, false);
});
