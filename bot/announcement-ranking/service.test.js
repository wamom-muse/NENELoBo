import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { PermissionsBitField } from 'discord.js';
import { buildSongIndex } from './master.js';
import { createAnnouncementRankingService } from './service.js';
import { AnnouncementRankingStore } from './store.js';

function tempDir(t) {
  const dir = fs.mkdtempSync(path.join(process.cwd(), '.annrank-test-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function fakeChannel(id) {
  const sent = [];
  return {
    id,
    sent,
    messages: {
      async fetch(messageId) {
        const found = sent.find((m) => m.id === messageId);
        if (!found) throw new Error('not found');
        return found;
      },
    },
    async send(payload) {
      const message = {
        id: `msg-${id}-${sent.length + 1}`,
        content: payload.content,
        edits: [],
        async edit(next) {
          this.edits.push(next);
          this.content = next.content;
        },
      };
      sent.push(message);
      return message;
    },
  };
}

function fakeClient(channels) {
  const handlers = {};
  return {
    handlers,
    guilds: {
      cache: new Map([['g1', { id: 'g1' }]]),
      async fetch(id) {
        return {
          id,
          channels: { cache: new Map() },
          roles: { cache: new Map() },
          scheduledEvents: {
            async create() {
              return { url: 'https://discord.com/events/g1/1' };
            },
          },
        };
      },
    },
    channels: {
      cache: new Map(Object.entries(channels)),
      async fetch(id) {
        return channels[id] ?? null;
      },
    },
    on(event, fn) {
      handlers[event] = fn;
    },
    once(event, fn) {
      handlers[event] = fn;
    },
    off() {},
    isReady() {
      return false;
    },
  };
}

function makeService(t, { env, channels, deps = {} }) {
  const dir = tempDir(t);
  const store = new AnnouncementRankingStore(dir, { env, logger: { error() {} } });
  const config = {
    dataDir: dir,
    lastCheckPath: path.join(dir, 'last_check.txt'),
    announcementApi: 'http://announce-fetcher:5000/announcements',
    assetsDir: dir,
    token: 'token',
    clientId: 'client',
    guildIds: [],
    env,
  };
  const client = fakeClient(channels);
  const service = createAnnouncementRankingService(client, config, {
    store,
    logger: { error() {}, warn() {} },
    registerGuildCommandsFn: async () => {},
    ...deps,
  });
  return { service, store, client };
}

const ENV = {
  GUILD_ID: 'g1',
  ANNOUNCEMENT_CHANNEL_ID: 'announce-ch',
  EVENT_CHANNEL_ID: 'voice-ch',
  ANNOUNCEMENT_ROLE_IDS: 'role-1',
  SPOILER_GUILD_ID: 'g1',
  SPOILER_CHANNEL_ID: 'spoiler-ch',
  SPOILER_ROLE_ID: 'spoiler-role',
  MYSEKAI_GUILD_ID: 'g1',
  MYSEKAI_TITLE_CHANNEL: 'mysekai-ch',
};

test('お知らせ投稿は冪等で、ネタバレ・マイセカイ自動は初期OFF', async (t) => {
  const channels = {
    'announce-ch': fakeChannel('announce-ch'),
    'spoiler-ch': fakeChannel('spoiler-ch'),
    'mysekai-ch': fakeChannel('mysekai-ch'),
  };
  const { service } = makeService(t, { env: ENV, channels });
  const announcement = {
    id: 'a1',
    title: 'イベント「テストイベント」開催！',
    startAt: Date.now(),
    browseType: 'internal',
    path: '',
  };
  assert.equal(await service.handleAnnouncement(announcement), true);
  assert.equal(await service.handleAnnouncement(announcement), true);
  assert.equal(channels['announce-ch'].sent.length, 1);
  assert.match(channels['announce-ch'].sent[0].content, /<@&role-1>/);
  assert.equal(channels['spoiler-ch'].sent.length, 0);
  assert.equal(channels['mysekai-ch'].sent.length, 0);

  const mysekai = {
    id: 'a2',
    title: 'マイセカイ百景「テーマ」開催！',
    startAt: Date.now(),
    browseType: 'internal',
    path: '',
  };
  assert.equal(await service.handleAnnouncement(mysekai), true);
  assert.equal(channels['mysekai-ch'].sent.length, 0);
});

test('投稿失敗時は未完了で、再試行で完了する', async (t) => {
  const channel = fakeChannel('announce-ch');
  let failures = 1;
  const originalSend = channel.send.bind(channel);
  channel.send = async (payload) => {
    if (failures > 0) {
      failures -= 1;
      throw new Error('discord down');
    }
    return originalSend(payload);
  };
  const { service, store } = makeService(t, {
    env: ENV,
    channels: { 'announce-ch': channel },
  });
  store.load({ initialCursorMs: 0 });
  const announcement = {
    id: 'a-fail',
    title: 'お知らせ',
    startAt: 5000,
    browseType: 'internal',
    path: '',
  };
  assert.equal(await service.handleAnnouncement(announcement), false);
  assert.equal(store.state.processed['a-fail'].completedAt, null);
  assert.equal(await service.handleAnnouncement(announcement), true);
  assert.equal(channel.sent.length, 1);
  assert.equal(store.state.cursorMs, 5000);
});

test('新曲お知らせでランキングが開始し、再処理しても増えない', async (t) => {
  const channels = {
    'announce-ch': fakeChannel('announce-ch'),
    'ranking-ch': fakeChannel('ranking-ch'),
  };
  const publishedAt = Date.now() - 60 * 1000;
  const index = buildSongIndex(
    [{ id: 99, title: '新曲テスト', publishedAt }],
    [
      { musicId: 99, musicDifficulty: 'easy', playLevel: 5, totalNoteCount: 100 },
      { musicId: 99, musicDifficulty: 'master', playLevel: 31, totalNoteCount: 100 },
    ],
  );
  const { service, store } = makeService(t, {
    env: ENV,
    channels,
    deps: {
      loadSongIndexFn: async () => index,
      fetchRankingEntriesFn: async () => [],
    },
  });
  store.load({ initialCursorMs: 0 });
  store.updateGuildSettings('g1', (s) => {
    s.ranking.channelId = 'ranking-ch';
    s.ranking.enabled = true;
  });

  const announcement = {
    id: 'song-1',
    title: '楽曲「新曲テスト」追加！',
    startAt: publishedAt,
    browseType: 'internal',
    path: '',
  };
  assert.equal(await service.handleAnnouncement(announcement), true);
  await service.tick();
  assert.equal(Object.keys(store.state.rankings).length, 1);
  assert.equal(channels['ranking-ch'].sent.length, 1);
  assert.match(channels['ranking-ch'].sent[0].content, /新曲ランキング開催/);
  assert.match(channels['ranking-ch'].sent[0].content, /投稿しよう/);

  // 同じお知らせを再処理してもランキングも投稿も増えない
  assert.equal(await service.handleAnnouncement(announcement), true);
  await service.tick();
  assert.equal(Object.keys(store.state.rankings).length, 1);
  assert.equal(channels['ranking-ch'].sent.length, 1);
});

test('マスター未更新の新曲は保留され、解決後に開始する', async (t) => {
  const channels = {
    'announce-ch': fakeChannel('announce-ch'),
    'ranking-ch': fakeChannel('ranking-ch'),
  };
  const publishedAt = Date.now() - 60 * 1000;
  let index = buildSongIndex([], []);
  const { service, store } = makeService(t, {
    env: ENV,
    channels,
    deps: {
      loadSongIndexFn: async () => index,
      fetchRankingEntriesFn: async () => [],
    },
  });
  store.load({ initialCursorMs: 0 });
  store.updateGuildSettings('g1', (s) => {
    s.ranking.channelId = 'ranking-ch';
    s.ranking.enabled = true;
  });
  await service.handleAnnouncement({
    id: 'song-2',
    title: '楽曲「後から来る曲」追加！',
    startAt: publishedAt,
    browseType: 'internal',
    path: '',
  });
  await service.tick();
  assert.equal(store.state.pendingSongs.length, 1);
  assert.equal(Object.keys(store.state.rankings).length, 0);

  index = buildSongIndex(
    [{ id: 100, title: '後から来る曲', publishedAt }],
    [{ musicId: 100, musicDifficulty: 'master', playLevel: 30, totalNoteCount: 100 }],
  );
  await service.tick();
  assert.equal(store.state.pendingSongs.length, 0);
  assert.equal(Object.keys(store.state.rankings).length, 1);
});

test('設定パネルは管理者のみ、トグルで保存される', async (t) => {
  const channels = { 'announce-ch': fakeChannel('announce-ch') };
  const { service, store } = makeService(t, { env: ENV, channels });
  store.load({ initialCursorMs: 0 });

  function interaction({ admin, customId, values }) {
    const calls = [];
    return {
      calls,
      guildId: 'g1',
      user: { id: 'admin-1' },
      member: {
        permissions: {
          has: (flag) => admin && flag === PermissionsBitField.Flags.Administrator,
        },
      },
      customId,
      values,
      isStringSelectMenu: () => true,
      isChannelSelectMenu: () => false,
      isRoleSelectMenu: () => false,
      isButton: () => false,
      isChatInputCommand: () => false,
      async reply(payload) { calls.push(['reply', payload]); },
      async update(payload) { calls.push(['update', payload]); },
    };
  }

  const denied = interaction({
    admin: false, customId: 'annrank:toggle', values: ['announcement'],
  });
  await service.handleInteraction(denied);
  assert.equal(store.guildSettings('g1').announcement.enabled, true);
  assert.match(denied.calls[0][1].content, /管理者のみ/);

  const toggle = interaction({
    admin: true, customId: 'annrank:toggle', values: ['announcement'],
  });
  await service.handleInteraction(toggle);
  assert.equal(store.guildSettings('g1').announcement.enabled, false);
  assert.equal(toggle.calls[0][0], 'update');

  // ランキングは投稿先未設定ではONにできない
  const rankingToggle = interaction({
    admin: true, customId: 'annrank:toggle', values: ['ranking'],
  });
  await service.handleInteraction(rankingToggle);
  assert.equal(store.guildSettings('g1').ranking.enabled, false);
});
