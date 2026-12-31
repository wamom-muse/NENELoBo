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
        components: payload.components ?? [],
        payload,
        edits: [],
        deleted: false,
        async edit(next) {
          this.edits.push(next);
          if (next.content != null) this.content = next.content;
          if (next.components != null) this.components = next.components;
        },
        async delete() { this.deleted = true; },
      };
      sent.push(message);
      return message;
    },
  };
}

function fakeClient(channels, users = {}) {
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
            async fetch() { return new Map(); },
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
    users: {
      cache: new Map(Object.entries(users)),
      async fetch(id) {
        if (!users[id]) {
          const err = new Error('unknown user');
          err.code = 10013;
          throw err;
        }
        return users[id];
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

function makeService(t, { env, channels, deps = {}, users = {}, store: givenStore = null }) {
  const dir = tempDir(t);
  const store = givenStore
    ?? new AnnouncementRankingStore(dir, { env, logger: { error() {} } });
  const config = {
    dataDir: dir,
    lastCheckPath: path.join(dir, 'last_check.txt'),
    announcementApi: 'http://announce-fetcher:5000/announcements',
    assetsDir: dir,
    token: 'token',
    clientId: 'client',
    ocrApiUrl: 'http://python-result-calc:53744/ocr',
    guildIds: [],
    dmIntervalMs: 0,
    env,
  };
  const client = fakeClient(channels, users);
  const service = createAnnouncementRankingService(client, config, {
    store,
    logger: { error() {}, warn() {} },
    registerGuildCommandsFn: async () => {},
    fetchBoardImageFn: async () => ({ name: 'ranking-board.png' }),
    ...deps,
  });
  return { service, store, client, dir, config };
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
  assert.doesNotMatch(channels['announce-ch'].sent[0].content, /<@&|@here/);
  assert.deepEqual(
    channels['announce-ch'].sent[0].payload.allowedMentions, { parse: [] });
  assert.equal(channels['announce-ch'].sent[0].components.length, 1);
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
    s.ranking.resultChannelId = 'ranking-ch';
    s.ranking.boardChannelId = 'ranking-ch';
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
  // ボード投稿自体が開始通知を兼ねる（1曲1ボード）
  assert.equal(channels['ranking-ch'].sent.length, 1);
  assert.match(channels['ranking-ch'].sent[0].content, /新曲チャレンジ「新曲テスト」/);
  assert.match(channels['ranking-ch'].sent[0].content, /投稿しよう/);
  const rankingId = Object.keys(store.state.rankings)[0];
  assert.ok(store.state.boards[rankingId].messageId);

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
    s.ranking.resultChannelId = 'ranking-ch';
    s.ranking.boardChannelId = 'ranking-ch';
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
  const { service, store, dir } = makeService(t, {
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
    s.ranking.resultChannelId = 'ranking-ch';
    s.ranking.boardChannelId = 'ranking-ch';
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
    dir,
    channels,
    entriesBySong,
    boardPayloads,
    publishedAt,
    setNow(value) { now = value; },
    getNow() { return now; },
  };
}

test('複数曲は曲ごとに独立したボード投稿を持つ', async (t) => {
  const ctx = await setupTwoSongs(t);
  await ctx.service.tick();
  const sent = ctx.channels['ranking-ch'].sent;
  assert.equal(sent.length, 2); // 曲Aボード + 曲Bボード（開始通知は兼ねる）
  assert.match(sent[0].content, /新曲チャレンジ「曲A」/);
  assert.match(sent[1].content, /新曲チャレンジ「曲B」/);
  assert.equal(ctx.boardPayloads.length, 2);
  assert.ok(ctx.boardPayloads.every((payload) => payload.songs.length === 1));
  assert.equal(ctx.boardPayloads[0].songs[0].jacket, 'jacket_a');
  assert.equal(ctx.boardPayloads[1].songs[0].jacket, 'jacket_b');
  const boards = Object.values(ctx.store.state.boards);
  assert.equal(boards.length, 2);
  assert.notEqual(boards[0].messageId, boards[1].messageId);

  // 差分が無ければボードを編集しない
  await ctx.service.tick();
  assert.equal(sent.length, 2);
  assert.equal(sent[0].edits.length, 0);
  assert.equal(sent[1].edits.length, 0);
  assert.equal(ctx.boardPayloads.length, 2);

  // 曲Aにエントリーが増えたら曲Aのボードだけを編集する
  ctx.entriesBySong['曲A'].push(
    rankingEntry('曲A', 'user-1', ctx.publishedAt + 120 * 1000));
  ctx.setNow(ctx.getNow() + 3 * 60 * 1000);
  await ctx.service.tick();
  assert.equal(sent.length, 2);
  assert.equal(sent[0].edits.length, 1);
  assert.equal(sent[1].edits.length, 0);
  assert.equal(ctx.boardPayloads.length, 3);
  assert.equal(ctx.boardPayloads[2].songs[0].title, '曲A');
  assert.equal(ctx.boardPayloads[2].songs[0].rows[0].name, 'わも');
});

test('旧集約ボードは最初の曲のボードとして引き継がれる', async (t) => {
  const ctx = await setupTwoSongs(t);
  const channel = ctx.channels['ranking-ch'];
  const legacy = await channel.send({ content: '旧集約ボード' });
  ctx.store.state.boards['g1:ranking-ch'] = {
    guildId: 'g1', channelId: 'ranking-ch',
    messageId: legacy.id, lastHash: 'old', hasImage: true,
  };
  await ctx.service.tick();
  // 旧ボードが曲A用に編集され、新規は曲B分だけ
  assert.equal(channel.sent.length, 2);
  assert.match(legacy.content, /新曲チャレンジ「曲A」/);
  assert.equal(ctx.store.state.boards['g1:ranking-ch'], undefined);
  assert.equal(Object.keys(ctx.store.state.boards).length, 2);
});

test('リマインドは集約され、終了時は各ボードが最終結果へ更新される', async (t) => {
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
  // 各曲ボードへのリンクが入る
  for (const ranking of rankings) {
    const board = ctx.store.state.boards[ranking.id];
    assert.match(reminders[0].content, new RegExp(board.messageId));
  }

  const sentBeforeFinal = sent.length;
  ctx.setNow(endMs + 60 * 1000);
  await ctx.service.tick();
  // 最終結果は新規投稿ではなく各ボードの編集
  assert.equal(sent.length, sentBeforeFinal);
  assert.ok(rankings.every((r) => r.phase === 'final'));
  assert.match(sent[0].content, /新曲チャレンジ終了「曲A」/);
  assert.match(sent[1].content, /新曲チャレンジ終了「曲B」/);
  const finalPayloads = ctx.boardPayloads.filter(
    (payload) => payload.songs[0].phase === 'final');
  assert.equal(finalPayloads.length, 2);
});

test('終了時にEXP獲得を1回だけ知らせ、獲得者なしの曲では投稿しない', async (t) => {
  const ctx = await setupTwoSongs(t, {
    levelService: {
      grantNewSongXp: async () => ({ enabled: true, grants: [] }),
      newSongXpSummary: ({ rankingId }) => (
        rankingId.includes('201')
          ? [
            { userId: 'user-1', xp: 1000, difficultyCount: 5, bonus: true },
            { userId: 'user-2', xp: 300, difficultyCount: 3, bonus: false },
          ]
          : []),
    },
  });
  await ctx.service.tick();
  const sent = ctx.channels['ranking-ch'].sent;
  const rankings = Object.values(ctx.store.state.rankings);
  const endMs = rankings[0].endMs;

  ctx.setNow(endMs + 60 * 1000);
  await ctx.service.tick();
  const notices = sent.filter((m) => /EXP獲得/.test(m.content));
  assert.equal(notices.length, 1);
  assert.match(notices[0].content, /🎵 新曲チャレンジEXP獲得「曲A」/);
  assert.match(notices[0].content, /<@user-1> \*\*1,000EXP\*\*（全難易度ボーナス込み）/);
  assert.match(notices[0].content, /<@user-2> \*\*300EXP\*\*（3難易度分）/);
  assert.deepEqual(
    notices[0].payload.allowedMentions, { users: ['user-1', 'user-2'] });
  assert.ok(rankings.every((r) => r.phase === 'final' && r.xpNoticePostedAt));

  // 終了処理を再実行しても二重投稿しない
  const sentCount = sent.length;
  ctx.setNow(endMs + 10 * 60 * 1000);
  await ctx.service.tick();
  assert.equal(sent.length, sentCount);
});

test('描画失敗時はテキスト版ボードへフォールバックする', async (t) => {
  const ctx = await setupTwoSongs(t, {
    fetchBoardImageFn: async () => null,
  });
  ctx.entriesBySong['曲A'].push(
    rankingEntry('曲A', 'user-1', ctx.publishedAt + 120 * 1000));
  await ctx.service.tick();
  const board = ctx.channels['ranking-ch'].sent[0];
  assert.match(board.content, /1位 <@user-1> 43\.15点/);
  assert.ok(Object.values(ctx.store.state.boards).every((b) => b.hasImage === false));
});

test('自分の順位ボタンは本人だけに見える返信を返す', async (t) => {
  const ctx = await setupTwoSongs(t);
  ctx.entriesBySong['曲A'].push(
    rankingEntry('曲A', 'user-1', ctx.publishedAt + 120 * 1000));
  await ctx.service.tick();

  const calls = [];
  const boardA = ctx.channels['ranking-ch'].sent[0];
  const interaction = {
    guildId: 'g1',
    channelId: 'ranking-ch',
    message: { id: boardA.id },
    user: { id: 'user-1', username: 'wamom' },
    member: { displayName: 'わも', permissions: { has: () => false } },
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
  // そのボードの曲（曲A）だけの順位画像が付く
  assert.match(calls[1][1].content, /あなたの順位/);
  assert.equal(calls[1][1].files.length, 1);
  const myPayload = ctx.boardPayloads.at(-1);
  assert.equal(myPayload.mode, 'my-rank');
  assert.equal(myPayload.songs.length, 1);
  assert.equal(myPayload.songs[0].title, '曲A');
  assert.equal(myPayload.songs[0].rows[0].rank, 1);
  assert.ok(myPayload.songs[0].rows[0].segments.length > 0);
});

test('自分の順位は描画失敗時にその曲のテキストへフォールバックする', async (t) => {
  const ctx = await setupTwoSongs(t, {
    fetchBoardImageFn: async () => null,
  });
  ctx.entriesBySong['曲B'].push(
    rankingEntry('曲B', 'user-1', ctx.publishedAt + 120 * 1000));
  await ctx.service.tick();
  const boardB = ctx.channels['ranking-ch'].sent[1];
  const calls = [];
  const interaction = {
    guildId: 'g1',
    channelId: 'ranking-ch',
    message: { id: boardB.id },
    user: { id: 'user-1', username: 'wamom' },
    member: { displayName: 'わも', permissions: { has: () => false } },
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
  assert.match(calls[1][1].content, /「曲B」: 1位 43\.15点/);
  assert.doesNotMatch(calls[1][1].content, /曲A/);
  assert.equal(calls[1][1].files.length, 0);
});

function fakeUser(id, behavior = null) {
  const sent = [];
  return {
    id,
    sent,
    async send(payload) {
      sent.push(payload);
      if (behavior) await behavior(sent.length, payload);
      return { id: `dm-${id}-${sent.length}` };
    },
  };
}

function buttonInteraction({ customId, userId = 'user-1', guildId = 'g1', admin = false }) {
  const calls = [];
  return {
    calls,
    guildId,
    channelId: 'announce-ch',
    user: { id: userId },
    member: {
      permissions: {
        has: (flag) => admin && flag === PermissionsBitField.Flags.Administrator,
      },
    },
    customId,
    isStringSelectMenu: () => false,
    isChannelSelectMenu: () => false,
    isRoleSelectMenu: () => false,
    isButton: () => true,
    isChatInputCommand: () => false,
    async reply(payload) { calls.push(['reply', payload]); },
    async update(payload) { calls.push(['update', payload]); },
    async followUp(payload) { calls.push(['followUp', payload]); },
  };
}

function commandInteraction({ commandName, subcommand = null, userId = 'user-1', admin = false }) {
  const calls = [];
  return {
    calls,
    guildId: 'g1',
    channelId: 'announce-ch',
    user: { id: userId },
    member: {
      permissions: {
        has: (flag) => admin && flag === PermissionsBitField.Flags.Administrator,
      },
    },
    commandName,
    options: {
      getSubcommand: () => subcommand,
      getString: () => null,
    },
    isStringSelectMenu: () => false,
    isChannelSelectMenu: () => false,
    isRoleSelectMenu: () => false,
    isButton: () => false,
    isChatInputCommand: () => true,
    async reply(payload) { calls.push(['reply', payload]); },
    async update(payload) { calls.push(['update', payload]); },
    async followUp(payload) { calls.push(['followUp', payload]); },
  };
}

test('DMは購読者だけへ1回送られ、解除ボタンで止まる', async (t) => {
  const channels = { 'announce-ch': fakeChannel('announce-ch') };
  const users = {
    'user-1': fakeUser('user-1'),
    'user-2': fakeUser('user-2'),
    'user-3': fakeUser('user-3'),
  };
  const { service, store } = makeService(t, { env: ENV, channels, users });
  store.load({ initialCursorMs: 0 });
  store.setDmSubscription('g1', 'user-1', true);
  store.setDmSubscription('g1', 'user-2', true);
  // user-3 は未購読

  const announcement = {
    id: 'dm-1',
    title: 'お知らせテスト',
    startAt: Date.now(),
    browseType: 'internal',
    path: '',
  };
  assert.equal(await service.handleAnnouncement(announcement), true);
  await service.processDmQueue();
  assert.equal(users['user-1'].sent.length, 1);
  assert.equal(users['user-2'].sent.length, 1);
  assert.equal(users['user-3'].sent.length, 0);
  assert.match(users['user-1'].sent[0].content, /お知らせテスト/);
  assert.match(
    users['user-1'].sent[0].components[0].components[0].data.custom_id,
    /annrank:dm-unsubscribe:g1/);

  // 同じお知らせを再処理しても二重送信しない
  assert.equal(await service.handleAnnouncement(announcement), true);
  await service.processDmQueue();
  assert.equal(users['user-1'].sent.length, 1);

  // DM内の解除ボタン（ギルド外インタラクション）で即時解除
  const unsubscribe = buttonInteraction({
    customId: 'annrank:dm-unsubscribe:g1', userId: 'user-1', guildId: null,
  });
  await service.handleInteraction(unsubscribe);
  assert.equal(store.isDmSubscribed('g1', 'user-1'), false);

  await service.handleAnnouncement({ ...announcement, id: 'dm-2' });
  await service.processDmQueue();
  assert.equal(users['user-1'].sent.length, 1);
  assert.equal(users['user-2'].sent.length, 2);
});

test('/notify と購読ボタンで一般メンバーが切り替えられる', async (t) => {
  const channels = { 'announce-ch': fakeChannel('announce-ch') };
  const { service, store } = makeService(t, { env: ENV, channels });
  store.load({ initialCursorMs: 0 });

  const notify = commandInteraction({ commandName: 'notify' });
  await service.handleInteraction(notify);
  assert.match(notify.calls[0][1].content, /OFF/);
  assert.ok(notify.calls[0][1].flags.length > 0); // ephemeral

  const on = buttonInteraction({ customId: 'annrank:dm-on' });
  await service.handleInteraction(on);
  assert.equal(store.isDmSubscribed('g1', 'user-1'), true);
  assert.match(on.calls[0][1].content, /ON/);

  const toggle = buttonInteraction({ customId: 'annrank:dm-toggle' });
  await service.handleInteraction(toggle);
  assert.equal(store.isDmSubscribed('g1', 'user-1'), false);
  assert.match(toggle.calls[0][1].content, /OFF/);
});

test('購読ボタンは最新投稿だけに付き、パネルは次回投稿で消える', async (t) => {
  const channels = { 'announce-ch': fakeChannel('announce-ch') };
  const { service, store } = makeService(t, { env: ENV, channels });
  store.load({ initialCursorMs: 0 });

  // 管理者が購読パネルを投稿
  const panelCmd = commandInteraction({
    commandName: 'announce', subcommand: 'notify-panel', admin: true,
  });
  await service.handleInteraction(panelCmd);
  assert.equal(channels['announce-ch'].sent.length, 1);
  const panel = channels['announce-ch'].sent[0];
  assert.equal(panel.components.length, 1);
  assert.equal(
    store.state.dmButtonMessages['g1:announce-ch'].messageId, panel.id);

  // 次のお知らせ投稿でパネルは削除され、ボタンは新投稿へ移る
  await service.handleAnnouncement({
    id: 'btn-1', title: 'お知らせ1', startAt: Date.now(),
    browseType: 'internal', path: '',
  });
  assert.equal(panel.deleted, true);
  const first = channels['announce-ch'].sent[1];
  assert.equal(first.components.length, 1);

  // さらに次の投稿で前回投稿からボタンが外れる
  await service.handleAnnouncement({
    id: 'btn-2', title: 'お知らせ2', startAt: Date.now(),
    browseType: 'internal', path: '',
  });
  const second = channels['announce-ch'].sent[2];
  assert.deepEqual(first.components, []);
  assert.equal(second.components.length, 1);
  assert.equal(
    store.state.dmButtonMessages['g1:announce-ch'].messageId, second.id);
  assert.deepEqual(store.state.dmButtonStale, []);
});

test('再起動後もボタン位置と未送信DMを復元して再開する', async (t) => {
  const channels = { 'announce-ch': fakeChannel('announce-ch') };
  const users = {
    'user-1': fakeUser('user-1'),
    'user-2': fakeUser('user-2'),
  };
  const first = makeService(t, { env: ENV, channels, users });
  first.store.load({ initialCursorMs: 0 });
  first.store.setDmSubscription('g1', 'user-1', true);
  first.store.setDmSubscription('g1', 'user-2', true);
  await first.service.handleAnnouncement({
    id: 'restart-1', title: '再起動前のお知らせ', startAt: Date.now(),
    browseType: 'internal', path: '',
  });
  await first.service.processDmQueue();
  assert.equal(users['user-1'].sent.length, 1);
  const buttonMessage = channels['announce-ch'].sent[0];
  assert.equal(buttonMessage.components.length, 1);

  // 送信途中で落ちた状態を再現: user-2 分を未送信へ戻す
  const delivery = first.store.state.dmDeliveries['restart-1:g1'];
  delivery.recipients['user-2'] = { status: 'pending', attempts: 0, updatedAt: null };
  delivery.completedAt = null;
  first.store.save();
  users['user-2'].sent.length = 0;

  // 同じ状態ファイルから新しいサービスを作る（再起動相当）
  const reloaded = new AnnouncementRankingStore(
    first.store.dataDir, { env: ENV, logger: { error() {} } });
  reloaded.load({ initialCursorMs: 0 });
  const second = makeService(t, {
    env: ENV, channels, users, store: reloaded,
  });
  await second.service.processDmQueue();
  // 送信済みの user-1 へは再送せず、未送信の user-2 だけ送る
  assert.equal(users['user-1'].sent.length, 1);
  assert.equal(users['user-2'].sent.length, 1);

  // 次のお知らせで、再起動前にボタンが付いていた投稿から外れる
  await second.service.handleAnnouncement({
    id: 'restart-2', title: '再起動後のお知らせ', startAt: Date.now(),
    browseType: 'internal', path: '',
  });
  assert.deepEqual(buttonMessage.components, []);
  const latest = channels['announce-ch'].sent.at(-1);
  assert.equal(latest.components.length, 1);
});

test('DM閉鎖は失敗として記録し、429は待って再試行する', async (t) => {
  const channels = { 'announce-ch': fakeChannel('announce-ch') };
  const sleeps = [];
  const users = {
    'user-closed': fakeUser('user-closed', () => {
      const err = new Error('Cannot send messages to this user');
      err.code = 50007;
      throw err;
    }),
    'user-flaky': fakeUser('user-flaky', (count) => {
      if (count === 1) {
        const err = new Error('rate limited');
        err.status = 429;
        err.retryAfter = 5;
        throw err;
      }
    }),
  };
  const { service, store } = makeService(t, {
    env: ENV,
    channels,
    users,
    deps: { sleepFn: async (ms) => { sleeps.push(ms); } },
  });
  store.load({ initialCursorMs: 0 });
  store.setDmSubscription('g1', 'user-closed', true);
  store.setDmSubscription('g1', 'user-flaky', true);

  await service.handleAnnouncement({
    id: 'dm-fail', title: '失敗テスト', startAt: Date.now(),
    browseType: 'internal', path: '',
  });
  await service.processDmQueue();
  const delivery = store.state.dmDeliveries['dm-fail:g1'];
  assert.equal(delivery.recipients['user-closed'].status, 'failed');
  assert.equal(delivery.recipients['user-closed'].errorCode, 50007);
  assert.equal(delivery.recipients['user-flaky'].status, 'sent');
  assert.equal(users['user-flaky'].sent.length, 2); // 429後に再送成功
  assert.ok(sleeps.includes(5));
  assert.ok(delivery.completedAt);

  // 再処理しても閉鎖ユーザーへ再試行しない
  await service.processDmQueue();
  assert.equal(users['user-closed'].sent.length, 1);
});

test('お知らせ投稿OFFでもDMと購読導線は壊れない', async (t) => {
  const channels = { 'announce-ch': fakeChannel('announce-ch') };
  const users = { 'user-1': fakeUser('user-1') };
  const { service, store } = makeService(t, { env: ENV, channels, users });
  store.load({ initialCursorMs: 0 });
  store.updateGuildSettings('g1', (s) => { s.announcement.enabled = false; });
  store.setDmSubscription('g1', 'user-1', true);

  await service.handleAnnouncement({
    id: 'dm-only', title: 'DMだけのお知らせ', startAt: Date.now(),
    browseType: 'internal', path: '',
  });
  await service.processDmQueue();
  assert.equal(channels['announce-ch'].sent.length, 0);
  assert.equal(users['user-1'].sent.length, 1);

  // パネル投稿と /notify は投稿OFFでも使える
  const panelCmd = commandInteraction({
    commandName: 'announce', subcommand: 'notify-panel', admin: true,
  });
  await service.handleInteraction(panelCmd);
  assert.equal(channels['announce-ch'].sent.length, 1);
  assert.equal(channels['announce-ch'].sent[0].components.length, 1);
  const notify = commandInteraction({ commandName: 'notify' });
  await service.handleInteraction(notify);
  assert.match(notify.calls[0][1].content, /ON/);

  // DMアクション自体をOFFにすると送らない
  store.updateGuildSettings('g1', (s) => { s.dm.enabled = false; });
  await service.handleAnnouncement({
    id: 'dm-off', title: '送らないお知らせ', startAt: Date.now(),
    browseType: 'internal', path: '',
  });
  await service.processDmQueue();
  assert.equal(users['user-1'].sent.length, 1);
});

test('放送局イベントURLがDMに含まれ、通知投稿にもメンションが付かない', async (t) => {
  const channels = { 'announce-ch': fakeChannel('announce-ch') };
  const users = { 'user-1': fakeUser('user-1') };
  const { service, store } = makeService(t, { env: ENV, channels, users });
  store.load({ initialCursorMs: 0 });
  store.setDmSubscription('g1', 'user-1', true);

  const future = new Date(Date.now() + 24 * 60 * 60 * 1000);
  const jst = new Date(future.getTime() + 9 * 60 * 60 * 1000);
  const title = `${jst.getUTCMonth() + 1}月${jst.getUTCDate()}日`
    + `${jst.getUTCHours()}時${jst.getUTCMinutes()}分より「プロセカ放送局 テスト」`;
  await service.handleAnnouncement({
    id: 'broadcast-1', title, startAt: Date.now(),
    browseType: 'internal', path: '',
  });
  await service.processDmQueue();
  assert.equal(users['user-1'].sent.length, 1);
  assert.match(users['user-1'].sent[0].content, /discord\.com\/events\/g1\/1/);
  for (const message of channels['announce-ch'].sent) {
    assert.doesNotMatch(message.content, /<@&|@here/);
    assert.deepEqual(message.payload.allowedMentions, { parse: [] });
  }
  // ボタンは最新の放送局通知投稿だけに付いている
  const withButton = channels['announce-ch'].sent
    .filter((m) => m.components.length > 0);
  assert.equal(withButton.length, 1);
  assert.match(withButton[0].content, /Discordイベントを作成しました/);
});

test('イベント仕様カード装飾は対象リザルトだけに付く', async (t) => {
  const channels = { 'ranking-ch': fakeChannel('ranking-ch') };
  let entriesResult = [];
  const { service, store } = makeService(t, {
    env: ENV,
    channels,
    deps: { fetchRankingEntriesFn: async () => entriesResult },
  });
  store.load({ initialCursorMs: 0 });
  store.updateGuildSettings('g1', (s) => {
    s.ranking.resultChannelId = 'ranking-ch';
    s.ranking.boardChannelId = 'ranking-ch';
    s.ranking.enabled = true;
  });
  const now = Date.now();
  const difficulties = {};
  for (const d of ['EASY', 'NORMAL', 'HARD', 'EXPERT', 'MASTER', 'APPEND']) {
    difficulties[d] = { level: 30, totalNotes: 100 };
  }
  store.state.rankings.r1 = {
    id: 'r1', guildId: 'g1', channelId: 'ranking-ch',
    songTitle: '新曲テスト', jacket: null, difficulties,
    startMs: now - 1000, endMs: now + 7 * 24 * 60 * 60 * 1000,
    phase: 'active', exclusions: { keys: [], messageIds: [] },
  };
  const player = {
    song_title: '新曲テスト', song_difficulty: 'MASTER',
    perfect: 100, great: 0, good: 0, bad: 0, miss: 0,
  };
  const base = {
    guildId: 'g1', channelId: 'ranking-ch', userId: 'user-1',
    postedMs: now, kind: 'single', players: [player],
  };
  const decoration = await service.eventDecorationForResult(base);
  assert.equal(decoration.name, '新曲チャレンジ');
  assert.equal(decoration.songs.length, 1);
  assert.equal(decoration.songs[0].rank, 1);
  assert.equal(decoration.songs[0].points, 41.08);
  assert.deepEqual(decoration.songs[0].improved, ['MASTER']);
  assert.equal(decoration.songs[0].provisional, false);

  // 対象外: チーム / 別チャンネル / DM（guildなし）/ 別曲 / 判定数不一致
  assert.equal(await service.eventDecorationForResult(
    { ...base, kind: 'team' }), null);
  assert.equal(await service.eventDecorationForResult(
    { ...base, channelId: 'other-ch' }), null);
  assert.equal(await service.eventDecorationForResult(
    { ...base, guildId: null }), null);
  assert.equal(await service.eventDecorationForResult(
    { ...base, players: [{ ...player, song_title: '別の曲' }] }), null);
  assert.equal(await service.eventDecorationForResult(
    { ...base, players: [{ ...player, perfect: 99 }] }), null);

  // メドレーで対象曲が複数なら曲ごとに帯が並ぶ
  store.state.rankings.r2 = {
    ...store.state.rankings.r1, id: 'r2', songTitle: 'もう一曲',
  };
  const medley = await service.eventDecorationForResult({
    ...base,
    kind: 'medley',
    players: [player, { ...player, song_title: 'もう一曲' }],
  });
  assert.equal(medley.songs.length, 2);

  // dashboard集計が取れない場合は暫定表示になる
  entriesResult = null;
  const provisional = await service.eventDecorationForResult(base);
  assert.equal(provisional.songs[0].provisional, true);
  assert.equal(provisional.songs[0].rank, 1);
});

test('リザルトとボードのチャンネルを分けられる', async (t) => {
  const channels = {
    'announce-ch': fakeChannel('announce-ch'),
    'result-ch': fakeChannel('result-ch'),
    'board-ch': fakeChannel('board-ch'),
    'board-ch-2': fakeChannel('board-ch-2'),
  };
  const publishedAt = Date.now() - 60 * 1000;
  let now = Date.now();
  const index = buildSongIndex(
    [{ id: 301, title: '分離テスト曲', publishedAt }],
    [{ musicId: 301, musicDifficulty: 'master', playLevel: 31, totalNoteCount: 100 }],
  );
  const fetchedChannels = [];
  const { service, store } = makeService(t, {
    env: ENV,
    channels,
    deps: {
      nowFn: () => now,
      loadSongIndexFn: async () => index,
      fetchRankingEntriesFn: async ({ channelId }) => {
        fetchedChannels.push(channelId);
        return [];
      },
    },
  });
  store.load({ initialCursorMs: 0 });
  store.updateGuildSettings('g1', (s) => {
    s.ranking.resultChannelId = 'result-ch';
    s.ranking.boardChannelId = 'board-ch';
    s.ranking.enabled = true;
  });
  await service.handleAnnouncement({
    id: 'song-sep',
    title: '楽曲「分離テスト曲」追加！',
    startAt: publishedAt,
    browseType: 'internal',
    path: '',
  });
  await service.tick();

  // ボードはボードチャンネルだけへ投稿され、集計はリザルトチャンネル基準
  assert.equal(channels['board-ch'].sent.length, 1);
  assert.equal(channels['result-ch'].sent.length, 0);
  assert.ok(fetchedChannels.length > 0);
  assert.ok(fetchedChannels.every((id) => id === 'result-ch'));
  const ranking = Object.values(store.state.rankings)[0];
  assert.equal(ranking.resultChannelId, 'result-ch');
  assert.equal(ranking.boardChannelId, 'board-ch');

  // イベント仕様カードはリザルトチャンネルだけが対象
  const player = {
    song_title: '分離テスト曲', song_difficulty: 'MASTER',
    perfect: 100, great: 0, good: 0, bad: 0, miss: 0,
  };
  const base = {
    guildId: 'g1', userId: 'user-1', postedMs: now,
    kind: 'single', players: [player],
  };
  assert.ok(await service.eventDecorationForResult(
    { ...base, channelId: 'result-ch' }));
  assert.equal(await service.eventDecorationForResult(
    { ...base, channelId: 'board-ch' }), null);

  // ボードチャンネルを変更すると新しいチャンネルへ投稿し直す
  const oldMessageId = store.state.boards[ranking.id].messageId;
  store.updateGuildSettings('g1', (s) => {
    s.ranking.boardChannelId = 'board-ch-2';
  });
  now += 3 * 60 * 1000;
  await service.tick();
  assert.equal(channels['board-ch-2'].sent.length, 1);
  assert.equal(channels['board-ch'].sent.length, 1);
  const board = store.state.boards[ranking.id];
  assert.equal(board.channelId, 'board-ch-2');
  assert.notEqual(board.messageId, oldMessageId);
  assert.equal(board.messageId, channels['board-ch-2'].sent[0].id);
});

test('ジャケット資産が後から届いたらボードを再描画する', async (t) => {
  const ctx = await setupTwoSongs(t);
  await ctx.service.tick();
  const sent = ctx.channels['ranking-ch'].sent;
  assert.equal(sent.length, 2);
  // 資産が無い間は差分なしで編集しない
  await ctx.service.tick();
  assert.equal(sent[0].edits.length, 0);
  // 曲Aのジャケットだけ同期が追いついたら曲Aのボードだけ編集する
  fs.mkdirSync(path.join(ctx.dir, 'jackets'), { recursive: true });
  fs.writeFileSync(path.join(ctx.dir, 'jackets', 'jacket_a.png'), 'png');
  await ctx.service.tick();
  assert.equal(sent[0].edits.length, 1);
  assert.equal(sent[1].edits.length, 0);
  assert.equal(ctx.boardPayloads.length, 3);
  assert.equal(ctx.boardPayloads[2].songs[0].jacket, 'jacket_a');

  // ジャケット未確認の曲Bは、対象リザルト投稿をきっかけに
  // 順位内容が変わらなくてもボードを描き直して資産を再確認する
  const decoration = await ctx.service.eventDecorationForResult({
    guildId: 'g1', channelId: 'ranking-ch', userId: 'user-1',
    postedMs: ctx.getNow(), kind: 'single',
    players: [{
      song_title: '曲B', song_difficulty: 'MASTER',
      perfect: 100, great: 0, good: 0, bad: 0, miss: 0,
    }],
  });
  assert.ok(decoration);
  await ctx.service.tick();
  assert.equal(sent[0].edits.length, 1);
  assert.equal(sent[1].edits.length, 1);
  // 再確認は1回で済み、差分なしの編集は繰り返さない
  await ctx.service.tick();
  assert.equal(sent[1].edits.length, 1);
});

test('手入力修正で対象曲になったカードへ装飾を付け直し、外れたら外す', async (t) => {
  const channels = { 'ranking-ch': fakeChannel('ranking-ch') };
  const cardDir = fs.mkdtempSync(path.join(process.cwd(), '.cardstate-test-'));
  t.after(() => fs.rmSync(cardDir, { recursive: true, force: true }));
  const rendered = [];
  const { service, store } = makeService(t, {
    env: ENV,
    channels,
    deps: {
      fetchRankingEntriesFn: async () => [],
      cardStateDir: cardDir,
      fetchResultCardAttachmentFn: async (payload) => {
        rendered.push(payload);
        return { name: 'result-card.png' };
      },
      saveCardStateFn: async (messageId, payload, channelId, meta) => {
        const file = path.join(cardDir, `${messageId}.json`);
        const existing = JSON.parse(fs.readFileSync(file, 'utf8'));
        fs.writeFileSync(file, JSON.stringify(
          { ...existing, ...payload, channel_id: channelId, ...meta }));
      },
    },
  });
  store.load({ initialCursorMs: 0 });
  store.updateGuildSettings('g1', (s) => {
    s.ranking.resultChannelId = 'ranking-ch';
    s.ranking.boardChannelId = 'ranking-ch';
    s.ranking.enabled = true;
  });
  const now = Date.now();
  const difficulties = {
    EASY: { level: 5, totalNotes: 50 },
    MASTER: { level: 31, totalNotes: 100 },
  };
  store.state.rankings.r1 = {
    id: 'r1', guildId: 'g1', resultChannelId: 'ranking-ch',
    boardChannelId: 'ranking-ch', songId: 99, songTitle: '新曲テスト',
    jacket: null, difficulties,
    startMs: now - 1000, endMs: now + 7 * 24 * 60 * 60 * 1000,
    phase: 'active', exclusions: { keys: [], messageIds: [] },
  };
  // 曲名不明で投稿されたカード（装飾なし）
  const messageId = String(
    (BigInt(now - 1420070400000) << 22n) + 1n);
  const cardMessage = {
    id: messageId,
    content: '',
    edits: [],
    async edit(next) { this.edits.push(next); },
  };
  channels['ranking-ch'].sent.push(cardMessage);
  const writeCard = (songTitle, difficulty) => {
    fs.writeFileSync(path.join(cardDir, `${messageId}.json`), JSON.stringify({
      type: 'single', rate_mode: '100', channel_id: 'ranking-ch',
      guild_id: 'g1', author_id: 'user-1', bot: 'main',
      posted_at: new Date(now).toISOString(),
      players: [{
        song_title: songTitle, song_difficulty: difficulty,
        perfect: 100, great: 0, good: 0, bad: 0, miss: 0,
      }],
    }));
  };
  writeCard(null, 'MASTER');
  await service.tick();
  assert.equal(cardMessage.edits.length, 0);
  assert.equal(rendered.length, 0);

  // 手入力で対象曲へ修正（難易度は不明のまま。判定合計で一意に決まる）
  writeCard('新曲テスト', null);
  await service.tick();
  assert.equal(cardMessage.edits.length, 1);
  assert.equal(rendered.length, 1);
  assert.equal(rendered[0].event.songs[0].title, '新曲テスト');
  assert.equal(rendered[0].event.songs[0].rank, 1);

  // 内容が変わらなければ再編集しない
  await service.tick();
  assert.equal(cardMessage.edits.length, 1);

  // 旧方式の満点で装飾されたカードは新方式の点数で付け直す
  const cardFile = path.join(cardDir, `${messageId}.json`);
  const stale = JSON.parse(fs.readFileSync(cardFile, 'utf8'));
  stale.event.songs[0].max_points = 515;
  stale.event.songs[0].points = 103;
  fs.writeFileSync(cardFile, JSON.stringify(stale));
  await service.tick();
  assert.equal(cardMessage.edits.length, 2);
  assert.equal(rendered[1].event.songs[0].points, 43.15);
  assert.ok(rendered[1].event.songs[0].max_points < 100);

  // 対象外の曲へ直したら装飾を外す
  writeCard('別の曲', 'MASTER');
  await service.tick();
  assert.equal(cardMessage.edits.length, 3);
  assert.equal(rendered[2].event, undefined);
});

test('ランキング有効ギルドとメンバー一覧をdashboardへ同期する', async (t) => {
  const guildSyncs = [];
  const directorySyncs = [];
  const { service, store, client } = makeService(t, {
    env: ENV,
    channels: {},
    deps: {
      syncRankingGuildsFn: async (guilds) => {
        guildSyncs.push(guilds);
        return true;
      },
      syncUserDirectoryFn: async (guildId, members) => {
        directorySyncs.push({ guildId, members });
        return true;
      },
    },
  });
  store.load({ initialCursorMs: 0 });
  // g1 はランキング有効、g2 は入っているだけ（対象外）
  client.guilds.cache.set('g2', { id: 'g2', members: { cache: new Map() } });
  store.updateGuildSettings('g1', (s) => {
    s.ranking.resultChannelId = 'ranking-ch';
    s.ranking.boardChannelId = 'board-ch';
    s.ranking.enabled = true;
  });
  const guild = client.guilds.cache.get('g1');
  guild.members = {
    cache: new Map(),
    async fetch() {
      return new Map([
        ['user-1', {
          id: 'user-1', displayName: 'わも',
          user: { id: 'user-1', username: 'wamom', bot: false },
        }],
        ['bot-1', {
          id: 'bot-1', displayName: 'Bot',
          user: { id: 'bot-1', username: 'somebot', bot: true },
        }],
      ]);
    },
  };

  await service.maybeSyncDashboard();
  assert.deepEqual(guildSyncs, [[{
    guildId: 'g1', resultChannelId: 'ranking-ch',
  }]]);
  // Botは除いてメンバー全一覧を送る
  assert.deepEqual(directorySyncs, [{
    guildId: 'g1',
    members: [{
      userId: 'user-1', displayName: 'わも', username: 'wamom',
    }],
  }]);

  // 変わっていなければ再送しない（メンバーは1日1回）
  await service.maybeSyncDashboard();
  assert.equal(guildSyncs.length, 1);
  assert.equal(directorySyncs.length, 1);

  // ランキングをOFFにしたら許可リストから外れて再送される
  store.updateGuildSettings('g1', (s) => { s.ranking.enabled = false; });
  await service.maybeSyncDashboard();
  assert.deepEqual(guildSyncs[1], []);
});

test('メンバー全取得に失敗したらユーザー一覧を同期しない', async (t) => {
  const directorySyncs = [];
  const { service, store, client } = makeService(t, {
    env: ENV,
    channels: {},
    deps: {
      syncRankingGuildsFn: async () => true,
      syncUserDirectoryFn: async (...args) => {
        directorySyncs.push(args);
        return true;
      },
    },
  });
  store.load({ initialCursorMs: 0 });
  store.updateGuildSettings('g1', (s) => {
    s.ranking.resultChannelId = 'ranking-ch';
    s.ranking.boardChannelId = 'board-ch';
    s.ranking.enabled = true;
  });
  client.guilds.cache.get('g1').members = {
    cache: new Map(),
    async fetch() { throw new Error('gateway down'); },
  };
  // 失敗しても例外は外へ出ず、同期もされない（present維持）
  await service.maybeSyncDashboard();
  assert.equal(directorySyncs.length, 0);
});

test('脱退確定はセカイの住人、一時失敗は前回表示名を使う', async (t) => {
  const { service, store, client } = makeService(t, {
    env: ENV,
    channels: {},
    deps: {
      syncRankingGuildsFn: async () => true,
      syncUserDirectoryFn: async () => true,
    },
  });
  store.load({ initialCursorMs: 0 });
  store.updateGuildSettings('g1', (s) => {
    s.ranking.resultChannelId = 'ranking-ch';
    s.ranking.boardChannelId = 'board-ch';
    s.ranking.enabled = true;
  });
  const guild = client.guilds.cache.get('g1');
  guild.members = {
    cache: new Map([
      ['user-1', { displayName: 'わも', user: { username: 'wamom' } }],
    ]),
    async fetch(userId) {
      if (userId === undefined) {
        return new Map([['user-1', {
          id: 'user-1', displayName: 'わも',
          user: { id: 'user-1', username: 'wamom', bot: false },
        }]]);
      }
      if (userId === 'gone-1') {
        const err = new Error('Unknown Member');
        err.code = 10007;
        throw err;
      }
      throw new Error('network down');
    },
  };
  // メンバー同期で前回表示名を覚える
  await service.maybeSyncDashboard();
  guild.members.cache.clear();

  const names = await service.resolveDisplayNames(
    'g1', ['user-1', 'gone-1', 'never-seen']);
  // 一時失敗（network down）は前回表示名
  assert.equal(names.get('user-1'), 'わも');
  // 脱退確定と未知はセカイの住人#ハッシュ
  assert.match(names.get('gone-1'), /^セカイの住人#[0-9a-f]{4}$/);
  assert.match(names.get('never-seen'), /^セカイの住人#[0-9a-f]{4}$/);
  assert.notEqual(names.get('gone-1'), names.get('never-seen'));
});

test('復刻は最後の新曲追加+7日で開始し、二重開始しない', async (t) => {
  const channels = {
    'announce-ch': fakeChannel('announce-ch'),
    'result-ch': fakeChannel('result-ch'),
    'board-ch': fakeChannel('board-ch'),
  };
  const day = 24 * 60 * 60 * 1000;
  const lastNewMs = Date.UTC(2027, 0, 5, 6, 0, 0); // 1/5 15:00 JST
  let now = lastNewMs + 6 * day;
  const index = buildSongIndex(
    [
      { id: 1, title: '既存曲A', publishedAt: lastNewMs - 365 * day },
      { id: 2, title: '既存曲B', publishedAt: lastNewMs - 300 * day },
      { id: 3, title: '最後の新曲', publishedAt: lastNewMs },
      { id: 4, title: '未来の曲', publishedAt: lastNewMs + 30 * day },
    ],
    [1, 2, 3, 4].map((musicId) => ({
      musicId, musicDifficulty: 'master', playLevel: 30, totalNoteCount: 100,
    })),
  );
  const boardPayloads = [];
  const { service, store } = makeService(t, {
    env: ENV,
    channels,
    deps: {
      nowFn: () => now,
      randomFn: () => 0,
      loadSongIndexFn: async () => index,
      fetchRankingEntriesFn: async () => [],
      fetchBestLedgerFn: async () => [{
        guild_id: 'g1',
        channel_id: 'old-ch',
        song_title: '既存曲A',
        user_id: 'user-2',
        difficulty: 'MASTER',
        perfect: 100, great: 0, good: 0, bad: 0, miss: 0,
        posted_at: new Date(lastNewMs - 100 * day).toISOString(),
        image_name: 'past.png',
        entry_key: 'img:past.png',
      }],
      fetchBoardImageFn: async (payload) => {
        boardPayloads.push(payload);
        return { name: 'ranking-board.png' };
      },
    },
  });
  store.load({ initialCursorMs: 0 });
  store.updateGuildSettings('g1', (s) => {
    s.ranking.resultChannelId = 'result-ch';
    s.ranking.boardChannelId = 'board-ch';
    s.ranking.enabled = true;
    s.revival.enabled = true;
  });

  // 追加+6日ではまだ始まらない
  await service.tick();
  assert.equal(Object.keys(store.state.rankings).length, 0);

  // 追加+7日（1/12）で開始。完全ランダムで既存曲Aが選ばれ、
  // 過去ベストのuser-2が初期順位に入る
  now = lastNewMs + 7 * day;
  await service.tick();
  const rankings = Object.values(store.state.rankings);
  assert.equal(rankings.length, 1);
  assert.equal(rankings[0].kind, 'revival');
  assert.equal(rankings[0].songTitle, '既存曲A');
  assert.equal(rankings[0].slotMs, lastNewMs + 7 * day);
  assert.equal(channels['board-ch'].sent.length, 1);
  assert.match(channels['board-ch'].sent[0].content, /復刻チャレンジ「既存曲A」/);
  const payload = boardPayloads.at(-1);
  assert.equal(payload.event_name, '復刻チャレンジ');
  assert.equal(payload.songs[0].kind, 'revival');
  assert.equal(payload.songs[0].participants, 1);
  assert.equal(payload.songs[0].rows[0].name, 'ゲスト');

  // 再起動相当（tick再実行）でも同じ枠を二重開始しない
  await service.tick();
  assert.equal(Object.keys(store.state.rankings).length, 1);
  assert.equal(channels['board-ch'].sent.length, 1);

  // 7日後に次の復刻が始まる
  now = lastNewMs + 14 * day;
  await service.tick();
  assert.equal(Object.keys(store.state.rankings).length, 2);
});

test('復刻開催中に新曲が来たら並行開催し、台帳失敗でもボードは出る', async (t) => {
  const channels = {
    'announce-ch': fakeChannel('announce-ch'),
    'result-ch': fakeChannel('result-ch'),
    'board-ch': fakeChannel('board-ch'),
  };
  const day = 24 * 60 * 60 * 1000;
  const lastNewMs = Date.UTC(2027, 0, 5, 6, 0, 0);
  let now = lastNewMs + 7 * day;
  let index = buildSongIndex(
    [
      { id: 1, title: '既存曲A', publishedAt: lastNewMs - 365 * day },
      { id: 3, title: '最後の新曲', publishedAt: lastNewMs },
    ],
    [1, 3].map((musicId) => ({
      musicId, musicDifficulty: 'master', playLevel: 30, totalNoteCount: 100,
    })),
  );
  const { service, store } = makeService(t, {
    env: ENV,
    channels,
    deps: {
      nowFn: () => now,
      randomFn: () => 0,
      loadSongIndexFn: async () => index,
      fetchRankingEntriesFn: async () => [],
      fetchBestLedgerFn: async () => null, // 台帳取得失敗
    },
  });
  store.load({ initialCursorMs: 0 });
  store.updateGuildSettings('g1', (s) => {
    s.ranking.resultChannelId = 'result-ch';
    s.ranking.boardChannelId = 'board-ch';
    s.ranking.enabled = true;
    s.revival.enabled = true;
  });
  await service.tick();
  assert.equal(Object.keys(store.state.rankings).length, 1);
  assert.equal(channels['board-ch'].sent.length, 1);

  // 復刻開催中に新曲追加。並行して新曲チャレンジも始まる
  now = lastNewMs + 9 * day;
  index = buildSongIndex(
    [
      { id: 1, title: '既存曲A', publishedAt: lastNewMs - 365 * day },
      { id: 3, title: '最後の新曲', publishedAt: lastNewMs },
      { id: 5, title: '並行新曲', publishedAt: now },
    ],
    [1, 3, 5].map((musicId) => ({
      musicId, musicDifficulty: 'master', playLevel: 30, totalNoteCount: 100,
    })),
  );
  await service.handleAnnouncement({
    id: 'song-parallel',
    title: '楽曲「並行新曲」追加！',
    startAt: now,
    browseType: 'internal',
    path: '',
  });
  await service.tick();
  const kinds = Object.values(store.state.rankings)
    .map((r) => r.kind).sort();
  assert.deepEqual(kinds, ['new', 'revival']);
  assert.equal(channels['board-ch'].sent.length, 2);
});
