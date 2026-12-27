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
  assert.deepEqual(guilds.g1.announcement.mention, { type: 'role', roleId: 'r1' });
  assert.equal(guilds.g1.broadcast.enabled, true);
  assert.equal(guilds.g1.spoiler.enabled, false);
  assert.equal(guilds.g1.spoiler.channelId, 'sc');
  assert.equal(guilds.g1.mysekai.enabled, false);
  assert.equal(guilds.g1.mysekai.channelId, 'mc');
  assert.equal(guilds.g1.ranking.enabled, false);
  assert.equal(guilds.g1.ranking.channelId, null);
  // 2つ目のギルドはロール0で@here、開催VC無しで放送局OFF
  assert.deepEqual(guilds.g2.announcement.mention, { type: 'here', roleId: null });
  assert.equal(guilds.g2.broadcast.enabled, false);
});

test('宛先が無いアクションは有効化できない', () => {
  const guilds = migrateEnvSettings({ GUILD_ID: 'g1' });
  assert.equal(canEnableAction(guilds.g1, 'ranking').ok, false);
  guilds.g1.ranking.channelId = 'c1';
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
    s.ranking.channelId = 'rc';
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
