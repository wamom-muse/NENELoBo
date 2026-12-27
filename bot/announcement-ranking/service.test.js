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
      cache: new Map([['g1', {
        id: 'g1',
        members: {
          cache: new Map([
            ['user-1', { displayName: 'わも', user: { username: 'wamom' } }],
            ['user-2', { displayName: 'ゲスト', user: { username: 'guest' } }],
          ]),
          async fetch() { return null; },
        },
      }]]),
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
    ocrApiUrl: 'http://python-result-calc:53744/ocr',
    guildIds: [],
    env,
  };
  const client = fakeClient(channels);
  const service = createAnnouncementRankingService(client, config, {
    store,
    logger: { error() {}, warn() {} },
    registerGuildCommandsFn: async () => {},
    fetchBoardImageFn: async () => ({ name: 'ranking-board.png' }),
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
  // ボード投稿1つ＋短い開始通知1つ
  assert.equal(channels['ranking-ch'].sent.length, 2);
  assert.match(channels['ranking-ch'].sent[0].content, /ランキングボード/);
  assert.match(channels['ranking-ch'].sent[1].content, /新曲「新曲テスト」追加/);
  assert.match(channels['ranking-ch'].sent[1].content, /投稿しよう/);
  assert.ok(store.state.boards['g1:ranking-ch'].messageId);

  // 同じお知らせを再処理してもランキングも投稿も増えない
  assert.equal(await service.handleAnnouncement(announcement), true);
  await service.tick();
  assert.equal(Object.keys(store.state.rankings).length, 1);
  assert.equal(channels['ranking-ch'].sent.length, 2);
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

function rankingEntry(songTitle, userId, postedMs) {
  return {
    key: `img:${songTitle}-${userId}.png`,
    kind: 'solo',
    song_title: songTitle,
    image_name: `${songTitle}-${userId}.png`,
    players: [{
      difficulty: 'MASTER',
      perfect: 100, great: 0, good: 0, bad: 0, miss: 0,
    }],
    records: [{
      author_id: userId,
      guild_id: 'g1',
      channel_id: 'ranking-ch',
      posted_at: new Date(postedMs).toISOString(),
      original_message_id: `m-${songTitle}-${userId}`,
      message_id: `r-${songTitle}-${userId}`,
    }],
  };
}

async function setupTwoSongs(t, deps = {}) {
  const channels = {
    'announce-ch': fakeChannel('announce-ch'),
    'ranking-ch': fakeChannel('ranking-ch'),
  };
  // 2026-12-29 15:00 JST 公開。期限は 2027-01-04 23:59 JST
  const publishedAt = Date.UTC(2026, 11, 29, 6, 0, 0);
  let now = publishedAt + 60 * 1000;
  const index = buildSongIndex(
    [
      { id: 201, title: '曲A', publishedAt, assetbundleName: 'jacket_a' },
      { id: 202, title: '曲B', publishedAt, assetbundleName: 'jacket_b' },
    ],
    [
      { musicId: 201, musicDifficulty: 'master', playLevel: 31, totalNoteCount: 100 },
      { musicId: 202, musicDifficulty: 'master', playLevel: 31, totalNoteCount: 100 },
    ],
  );
  const entriesBySong = { 曲A: [], 曲B: [] };
  const boardPayloads = [];
  const { service, store } = makeService(t, {
    env: ENV,
    channels,
    deps: {
      nowFn: () => now,
      loadSongIndexFn: async () => index,
      fetchRankingEntriesFn: async ({ songTitle }) => entriesBySong[songTitle] ?? [],
      fetchBoardImageFn: async (payload) => {
        boardPayloads.push(payload);
        return { name: 'ranking-board.png' };
      },
      ...deps,
    },
  });
  store.load({ initialCursorMs: 0 });
  store.updateGuildSettings('g1', (s) => {
    s.ranking.channelId = 'ranking-ch';
    s.ranking.enabled = true;
  });
  for (const [id, title] of [['song-a', '曲A'], ['song-b', '曲B']]) {
    await service.handleAnnouncement({
      id,
      title: `楽曲「${title}」追加！`,
      startAt: publishedAt,
      browseType: 'internal',
      path: '',
    });
  }
  return {
    service,
    store,
    channels,
    entriesBySong,
    boardPayloads,
    publishedAt,
    setNow(value) { now = value; },
    getNow() { return now; },
  };
}

test('複数曲でもボードは1投稿で、開始通知も集約される', async (t) => {
  const ctx = await setupTwoSongs(t);
  await ctx.service.tick();
  const sent = ctx.channels['ranking-ch'].sent;
  assert.equal(sent.length, 2); // ボード + 集約開始通知
  assert.match(sent[0].content, /開催中2曲/);
  assert.match(sent[1].content, /新曲「曲A」追加/);
  assert.match(sent[1].content, /新曲「曲B」追加/);
  assert.equal(ctx.boardPayloads.length, 1);
  assert.equal(ctx.boardPayloads[0].songs.length, 2);
  assert.equal(ctx.boardPayloads[0].songs[0].jacket, 'jacket_a');

  // 差分が無ければボードを編集しない
  await ctx.service.tick();
  assert.equal(sent.length, 2);
  assert.equal(sent[0].edits.length, 0);
  assert.equal(ctx.boardPayloads.length, 1);

  // エントリーが増えたら同じボード投稿を編集する
  ctx.entriesBySong['曲A'].push(
    rankingEntry('曲A', 'user-1', ctx.publishedAt + 120 * 1000));
  ctx.setNow(ctx.getNow() + 3 * 60 * 1000);
  await ctx.service.tick();
  assert.equal(sent.length, 2);
  assert.equal(sent[0].edits.length, 1);
  assert.equal(ctx.boardPayloads.length, 2);
  assert.equal(ctx.boardPayloads[1].songs[0].rows[0].name, 'わも');
});

test('リマインドは同期限で集約され、最終結果は曲ごとに出てボードが空になる', async (t) => {
  const ctx = await setupTwoSongs(t);
  await ctx.service.tick();
  const sent = ctx.channels['ranking-ch'].sent;
  const rankings = Object.values(ctx.store.state.rankings);
  const endMs = rankings[0].endMs;

  ctx.setNow(endMs - 12 * 60 * 60 * 1000);
  await ctx.service.tick();
  const reminders = sent.filter((m) => /残り1日/.test(m.content));
  assert.equal(reminders.length, 1);
  assert.match(reminders[0].content, /「曲A」/);
  assert.match(reminders[0].content, /「曲B」/);

  ctx.setNow(endMs + 60 * 1000);
  await ctx.service.tick();
  const finals = sent.filter((m) => /ランキング終了/.test(m.content));
  assert.equal(finals.length, 2);
  assert.ok(rankings.every((r) => r.phase === 'final'));
  // ボードは削除されず「開催中なし」へ更新される
  const board = sent[0];
  assert.match(board.content, /開催中のランキングはないよ/);
});

test('描画失敗時はテキスト版ボードへフォールバックする', async (t) => {
  const ctx = await setupTwoSongs(t, {
    fetchBoardImageFn: async () => null,
  });
  ctx.entriesBySong['曲A'].push(
    rankingEntry('曲A', 'user-1', ctx.publishedAt + 120 * 1000));
  await ctx.service.tick();
  const board = ctx.channels['ranking-ch'].sent[0];
  assert.match(board.content, /1位 <@user-1> 103\.00点/);
  assert.equal(ctx.store.state.boards['g1:ranking-ch'].hasImage, false);
});

test('自分の順位ボタンは本人だけに見える返信を返す', async (t) => {
  const ctx = await setupTwoSongs(t);
  ctx.entriesBySong['曲A'].push(
    rankingEntry('曲A', 'user-1', ctx.publishedAt + 120 * 1000));
  await ctx.service.tick();

  const calls = [];
  const interaction = {
    guildId: 'g1',
    channelId: 'ranking-ch',
    user: { id: 'user-1' },
    member: { permissions: { has: () => false } },
    customId: 'annrank:myrank',
    isStringSelectMenu: () => false,
    isChannelSelectMenu: () => false,
    isRoleSelectMenu: () => false,
    isButton: () => true,
    isChatInputCommand: () => false,
    async deferReply(payload) { calls.push(['defer', payload]); },
    async editReply(payload) { calls.push(['edit', payload]); },
    async reply(payload) { calls.push(['reply', payload]); },
  };
  await ctx.service.handleInteraction(interaction);
  assert.equal(calls[0][0], 'defer');
  assert.ok(calls[0][1].flags.length > 0); // ephemeral
  assert.match(calls[1][1].content, /「曲A」: 1位 103\.00点/);
  assert.match(calls[1][1].content, /「曲B」: 未参加/);
});
