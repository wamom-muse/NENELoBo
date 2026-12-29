import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { PermissionFlagsBits } from 'discord.js';
import { buildPomodoroCommands } from './commands.js';
import { resolvePomodoroConfig } from './config.js';
import { createSession, validateStartOptions } from './logic.js';
import { createPomodoroService } from './service.js';

const MIN = 60 * 1000;
const T0 = 1_700_000_000_000;
const silentLogger = { log() {}, warn() {}, error() {} };

let messageSeq = 9000;

class FakeMessage {
  constructor(channel, payload) {
    this.id = String(messageSeq++);
    this.channel = channel;
    this.payload = payload;
    this.edits = [];
  }

  async edit(payload) {
    this.edits.push(payload);
    this.payload = payload;
    return this;
  }

  async delete() {
    if (this.channel.deleteError) throw this.channel.deleteError;
    this.deleted = true;
    this.channel.messageMap.delete(this.id);
    return this;
  }
}

class FakeVoiceChannel {
  constructor(id, memberIds = ['u1']) {
    this.id = id;
    this.members = new Map(
      memberIds.map((memberId) => [
        memberId,
        { id: memberId, user: { id: memberId, bot: false } },
      ]),
    );
    // Botは常に混ぜておく（メンションから除外されるはず）
    this.members.set('bot1', {
      id: 'bot1',
      user: { id: 'bot1', bot: true },
    });
  }
}

class FakeTextChannel {
  constructor(id) {
    this.id = id;
    this.sent = [];
    this.messageMap = new Map();
    this.messages = {
      fetch: async (messageId) => {
        const message = this.messageMap.get(String(messageId));
        if (!message) throw new Error('Unknown Message');
        return message;
      },
    };
  }

  async send(payload) {
    const message = new FakeMessage(this, payload);
    this.sent.push(message);
    this.messageMap.set(message.id, message);
    return message;
  }

  posts() {
    // 削除済み通知は残っていないものとして数える
    return this.sent.filter(
      (message) => message.payload.content && !message.deleted,
    );
  }

  allPosts() {
    return this.sent.filter((message) => message.payload.content);
  }
}

const FULL_PERMISSIONS = (1n << 48n) | (1n << 4n); // SET_VOICE_CHANNEL_STATUS | MANAGE_CHANNELS

class FakeClient extends EventEmitter {
  constructor() {
    super();
    this.restCalls = [];
    this.restError = null;
    this.botPermissions = FULL_PERMISSIONS;
    this.rest = {
      put: async (route, options) => {
        this.restCalls.push({ route, body: options.body });
        if (this.restError) throw this.restError;
        return {};
      },
    };
    this.guilds = {
      cache: new Map([
        [
          'g1',
          {
            id: 'g1',
            members: {
              me: {
                id: 'bot1',
                permissions: { bitfield: FULL_PERMISSIONS },
              },
            },
          },
        ],
      ]),
    };
    this.channelMap = new Map();
    this.channels = {
      cache: this.channelMap,
      fetch: async (id) => {
        const channel = this.channelMap.get(String(id));
        if (!channel) throw new Error('Unknown Channel');
        return channel;
      },
    };
  }

  isReady() {
    return true;
  }
}

class FakeInteraction {
  constructor({
    subcommand = null,
    options = {},
    userId = 'u1',
    voiceChannelId = 'v1',
    isAdmin = false,
    manageGuild = false,
    button = null,
    channel = null,
  } = {}) {
    this.guildId = 'g1';
    this.channelId = 't1';
    this.channel = channel;
    this.user = { id: userId };
    this.member = {
      voice: { channelId: voiceChannelId },
      permissions: {
        has: (flag) =>
          (isAdmin && flag === PermissionFlagsBits.Administrator) ||
          ((isAdmin || manageGuild) && flag === PermissionFlagsBits.ManageGuild),
      },
    };
    this.commandName = 'pomodoro';
    this.customId = button ? `pomodoro:${button}:v1` : null;
    this.options = {
      getSubcommand: () => subcommand,
      getInteger: (name) => options[name] ?? null,
      getString: (name) => options[name] ?? null,
      getBoolean: (name) => options[name] ?? null,
    };
    this.isButton = () => Boolean(button);
    this.isChatInputCommand = () => !button;
    this.replies = [];
    this.deferReplies = [];
    this.editReplies = [];
    this.followUps = [];
    this.deferUpdates = 0;
    this.replyMessage = null;
  }

  async reply(payload) {
    this.replies.push(payload);
    return payload;
  }

  async deferReply(payload) {
    this.deferReplies.push(payload);
  }

  async editReply(payload) {
    this.editReplies.push(payload);
    if (this.channel && payload.embeds) {
      this.replyMessage = await this.channel.send(payload);
    }
    return this.replyMessage;
  }

  async fetchReply() {
    return this.replyMessage;
  }

  async deferUpdate() {
    this.deferUpdates += 1;
  }

  async followUp(payload) {
    this.followUps.push(payload);
    return payload;
  }
}

async function flush() {
  for (let i = 0; i < 10; i += 1) {
    await new Promise((resolve) => setImmediate(resolve));
  }
}

function makeHarness({
  ttsResult = { ok: true, status: 'queued' },
  seedSessions = null,
  seedSettings = null,
  guildIds = [],
  botPermissions = null,
  restError = null,
  // 既定の操作者 u1 はオーナー（既存テストの1分開始はデバッグ運転）。
  // 一般ユーザーの下限テストは userId: 'u2' で行う。
  ownerId = 'u1',
} = {}) {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'pomodoro-service-'));
  if (seedSessions || seedSettings) {
    fs.writeFileSync(
      path.join(dataDir, 'state.json'),
      JSON.stringify({
        version: 1,
        sessions: seedSessions ?? {},
        ...(seedSettings ? { settings: seedSettings } : {}),
      }),
    );
  }
  let now = T0;
  const timers = [];
  const ttsCalls = [];
  const registeredGuilds = [];
  const client = new FakeClient();
  const voiceChannel = new FakeVoiceChannel('v1');
  client.channelMap.set('v1', voiceChannel);
  if (botPermissions != null) {
    client.guilds.cache.get('g1').members.me.permissions = {
      bitfield: botPermissions,
    };
  }
  if (restError) client.restError = restError;
  const channel = new FakeTextChannel('t1');
  client.channelMap.set('t1', channel);

  const service = createPomodoroService(
    client,
    {
      dataDir,
      guildIds,
      token: 'token',
      clientId: 'client',
      ownerId,
      ttsLink: {},
    },
    {
      logger: silentLogger,
      nowFn: () => now,
      setTimeoutFn: (cb, ms) => {
        const handle = { cb, ms, cleared: false, unref() {} };
        timers.push(handle);
        return handle;
      },
      clearTimeoutFn: (handle) => {
        if (handle) handle.cleared = true;
      },
      ttsLink: {
        announce: async (guildId, voiceChannelId, opts) => {
          ttsCalls.push({ guildId, voiceChannelId, ...opts });
          return typeof ttsResult === 'function' ? ttsResult() : ttsResult;
        },
      },
      registerGuildCommands: async (guildId) => {
        registeredGuilds.push(guildId);
      },
    },
  );

  return {
    service,
    client,
    channel,
    timers,
    ttsCalls,
    registeredGuilds,
    restCalls: client.restCalls,
    voiceChannel,
    dataDir,
    setNow(value) {
      now = value;
    },
    getNow: () => now,
    activeTimers: () => timers.filter((timer) => !timer.cleared),
    async fireTimer() {
      const timer = timers.find((entry) => !entry.cleared && !entry.fired);
      assert.ok(timer, '発火できるタイマーがあるはず');
      timer.fired = true;
      timer.cb();
      await flush();
    },
    async start() {
      service.start();
      await flush();
    },
    interaction(opts = {}) {
      return new FakeInteraction({ channel, ...opts });
    },
  };
}

function seedSession(overrides = {}, optionOverrides = {}) {
  // 復元対象の既存セッションは短時間でも作れる（下限は開始時のみ）
  const { options } = validateStartOptions(optionOverrides, {
    allowExtendedSettings: true,
  });
  return {
    ...createSession({
      guildId: 'g1',
      voiceChannelId: 'v1',
      textChannelId: 't1',
      startedBy: 'u1',
      options,
      now: T0,
    }),
    messageId: 'm-seed',
    ...overrides,
  };
}

test('コマンド定義: サブコマンドと入力範囲', () => {
  const [command] = buildPomodoroCommands();
  assert.equal(command.name, 'pomodoro');
  const subs = Object.fromEntries(command.options.map((sub) => [sub.name, sub]));
  assert.deepEqual(
    Object.keys(subs).sort(),
    ['config', 'pause', 'resume', 'skip', 'start', 'status', 'stop'],
  );
  const configOpts = Object.fromEntries(
    subs.config.options.map((opt) => [opt.name, opt]),
  );
  assert.deepEqual(Object.keys(configOpts).sort(), [
    'break_text',
    'channel_status',
    'long_break_text',
    'paused_text',
    'work_text',
  ]);
  assert.equal(configOpts.work_text.max_length, 100);
  const startOpts = Object.fromEntries(
    subs.start.options.map((opt) => [opt.name, opt]),
  );
  assert.equal(startOpts.work.min_value, 1);
  assert.equal(startOpts.work.max_value, 180);
  assert.match(startOpts.work.description, /一般は5分以上/);
  assert.match(startOpts.break.description, /一般は3分以上/);
  assert.match(startOpts.long_break.description, /一般は3分以上/);
  assert.match(startOpts.cycles.description, /一般は4まで/);
  assert.equal(startOpts.volume.min_value, 5);
  assert.equal(startOpts.volume.max_value, 30);
  assert.equal(startOpts.cycles.max_value, 12);
  assert.deepEqual(
    startOpts.sound.choices.map((choice) => choice.value),
    ['cuckoo', 'none'],
  );
  assert.ok(startOpts.status, 'startにstatusオプションがある');
});

test('設定解決: 既定有効・無効化・ギルド絞り込み・TTS env再利用', () => {
  const base = { DISCORD_TOKEN: 't', CLIENT_ID: 'c' };
  const resolved = resolvePomodoroConfig({
    ...base,
    TTS_INTERNAL_API_URL: 'http://tts-bot:50036',
    TTS_INTERNAL_API_SECRET: 'secret',
  });
  assert.equal(resolved.enabled, true);
  assert.deepEqual(resolved.config.guildIds, []);
  assert.equal(resolved.config.ttsLink.enabled, true);
  // 本番は /app/data/pomodoro、ローカルは bot/pomodoro/data
  assert.match(resolved.config.dataDir, /pomodoro/);

  assert.equal(
    resolvePomodoroConfig({ ...base, POMODORO_ENABLED: '0' }).enabled,
    false,
  );
  assert.deepEqual(
    resolvePomodoroConfig({ ...base, POMODORO_GUILD_IDS: 'g1, g2' }).config
      .guildIds,
    ['g1', 'g2'],
  );
  assert.equal(resolvePomodoroConfig({}).enabled, false);
  // オーナー判定は dashboard と同じ env パターン
  assert.equal(
    resolvePomodoroConfig({ ...base, LABELING_OWNER_ID: 'owner1' }).config
      .ownerId,
    'owner1',
  );
  assert.equal(
    resolvePomodoroConfig({ ...base, TTS_OWNER_ID: 'owner2' }).config.ownerId,
    'owner2',
  );
  assert.equal(
    resolvePomodoroConfig({
      ...base,
      LABELING_OWNER_ID: 'owner1',
      TTS_OWNER_ID: 'owner2',
    }).config.ownerId,
    'owner1',
  );
});

test('start: セッション作成・Embed投稿・鳩1回・タイマー・保存', async () => {
  const h = makeHarness();
  await h.start();
  assert.deepEqual(h.registeredGuilds, ['g1']);

  const interaction = h.interaction({
    subcommand: 'start',
    options: { work: 1, break: 1, long_break: 1, cycles: 2, volume: 20 },
  });
  await h.service.handleInteraction(interaction);

  const session = h.service.state.sessions['g1:v1'];
  assert.ok(session);
  assert.equal(session.phase, 'work');
  assert.equal(session.endsAt, T0 + MIN);
  assert.ok(session.messageId);
  assert.deepEqual(h.ttsCalls, [
    { guildId: 'g1', voiceChannelId: 'v1', repeat: 1, volume: 0.2 },
  ]);
  assert.equal(h.activeTimers().length, 1);
  assert.equal(h.activeTimers()[0].ms, MIN);
  const embed = interaction.editReplies[0].embeds[0].data;
  assert.match(embed.title, /集中中（1\/2/);
  assert.match(embed.description, /<t:\d+:R>/);
  assert.equal(interaction.editReplies[0].content, undefined);
  // ボタンが付いている
  const buttons = interaction.editReplies[0].components[0].components.map(
    (button) => button.data.custom_id,
  );
  assert.deepEqual(buttons, [
    'pomodoro:pause:v1',
    'pomodoro:skip:v1',
    'pomodoro:stop:v1',
  ]);
  // 状態ファイルに保存されている
  const saved = JSON.parse(
    fs.readFileSync(path.join(h.dataDir, 'state.json'), 'utf8'),
  );
  assert.ok(saved.sessions['g1:v1']);
});

test('start: VC外・重複・入力範囲外は弾く', async () => {
  const h = makeHarness();
  await h.start();

  const outside = h.interaction({ subcommand: 'start', voiceChannelId: null });
  await h.service.handleInteraction(outside);
  assert.match(outside.replies[0].content, /VCに入ってから/);
  assert.deepEqual(h.service.state.sessions, {});

  const invalid = h.interaction({
    subcommand: 'start',
    options: { volume: 100 },
  });
  await h.service.handleInteraction(invalid);
  assert.match(invalid.replies[0].content, /volume/);
  assert.deepEqual(h.service.state.sessions, {});

  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 1 } }),
  );
  const duplicate = h.interaction({ subcommand: 'start', userId: 'u2' });
  await h.service.handleInteraction(duplicate);
  assert.match(duplicate.replies[0].content, /もうポモドーロが動いてる/);
  assert.equal(h.ttsCalls.length, 1);
});

test('start: no_session / 到達不可なら音が出ない旨を警告、sound=noneは無音で警告なし', async () => {
  const noSession = makeHarness({
    ttsResult: { ok: false, status: 'no_session' },
  });
  await noSession.start();
  const i1 = noSession.interaction({ subcommand: 'start' });
  await noSession.service.handleInteraction(i1);
  assert.match(i1.editReplies[0].content, /音声通知は出ない/);
  assert.ok(noSession.service.state.sessions['g1:v1'], 'タイマーは動く');

  const unreachable = makeHarness({
    ttsResult: { ok: false, status: 'unreachable' },
  });
  await unreachable.start();
  const i2 = unreachable.interaction({ subcommand: 'start' });
  await unreachable.service.handleInteraction(i2);
  assert.match(i2.editReplies[0].content, /音声通知は出ない/);

  const muted = makeHarness();
  await muted.start();
  const i3 = muted.interaction({
    subcommand: 'start',
    options: { sound: 'none' },
  });
  await muted.service.handleInteraction(i3);
  assert.equal(muted.ttsCalls.length, 0);
  assert.equal(i3.editReplies[0].content, undefined);
});

test('フェーズ切替: 通知投稿（開始者のみメンション）・Embed編集・鳩の回数・完了で削除', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      options: { work: 1, break: 1, long_break: 1, cycles: 2 },
    }),
  );
  const session = h.service.state.sessions['g1:v1'];
  const embedMessage = h.channel.messageMap.get(session.messageId);

  // work1 → break1（鳩2回）
  h.setNow(T0 + MIN);
  await h.fireTimer();
  assert.equal(session.phase, 'break');
  assert.equal(h.ttsCalls.at(-1).repeat, 2);
  let posts = h.channel.posts();
  assert.equal(posts.length, 1);
  assert.deepEqual(session.notificationMessageIds, [posts[0].id]);
  assert.match(posts[0].payload.content, /<@u1>.*集中おわり。休憩開始/);
  assert.deepEqual(posts[0].payload.allowedMentions, { users: ['u1'] });
  assert.match(embedMessage.edits.at(-1).embeds[0].data.title, /休憩中/);

  // break1 → work2（鳩1回）
  h.setNow(T0 + 2 * MIN);
  await h.fireTimer();
  assert.equal(session.phase, 'work');
  assert.equal(session.cycle, 2);
  assert.equal(h.ttsCalls.at(-1).repeat, 1);

  // work2 → long_break2（鳩2回）
  h.setNow(T0 + 3 * MIN);
  await h.fireTimer();
  assert.equal(session.phase, 'long_break');
  assert.equal(h.ttsCalls.at(-1).repeat, 2);

  // long_break2 → 完了（鳩3回、セッション削除、ボタン消去）
  h.setNow(T0 + 4 * MIN);
  await h.fireTimer();
  assert.equal(h.ttsCalls.at(-1).repeat, 3);
  assert.deepEqual(h.service.state.sessions, {});
  // メンション通知は全部消え、完了短文（メンションなし）だけ残る
  posts = h.channel.posts();
  assert.equal(posts.length, 1);
  assert.equal(h.channel.allPosts().length, 4);
  assert.match(posts.at(-1).payload.content, /^🍅 ポモドーロ完了/);
  assert.equal(posts.at(-1).payload.content.includes('<@'), false);
  assert.equal(posts.at(-1).payload.content.includes(':R>'), false);
  assert.deepEqual(posts.at(-1).payload.allowedMentions, { users: [] });
  const finalEdit = embedMessage.edits.at(-1);
  assert.match(finalEdit.embeds[0].data.title, /完了/);
  assert.deepEqual(finalEdit.components, []);
});

test('pause/resume: タイマーを止めて残りから再開、音は鳴らない', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 25 } }),
  );
  const session = h.service.state.sessions['g1:v1'];

  h.setNow(T0 + 10 * MIN);
  const pause = h.interaction({ subcommand: 'pause', userId: 'u2' });
  await h.service.handleInteraction(pause);
  assert.match(pause.editReplies[0].content, /一時停止した/);
  assert.equal(session.paused, true);
  assert.equal(session.remainingMs, 15 * MIN);
  assert.equal(h.activeTimers().length, 0);

  // 止めている間は時間が進んでも何も起きない
  h.setNow(T0 + 500 * MIN);
  assert.equal(session.phase, 'work');

  const resume = h.interaction({ subcommand: 'resume', userId: 'u2' });
  await h.service.handleInteraction(resume);
  assert.equal(session.paused, false);
  assert.equal(session.endsAt, T0 + 515 * MIN);
  assert.equal(h.activeTimers().at(-1).ms, 15 * MIN);
  // 開始時の1回だけ
  assert.equal(h.ttsCalls.length, 1);
});

test('skip: ボタンで遷移先に応じた音、VC外メンバーは操作できない', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      options: { work: 25, break: 5, cycles: 1, long_break: 15 },
    }),
  );
  const session = h.service.state.sessions['g1:v1'];

  const outsider = h.interaction({ button: 'skip', userId: 'u9', voiceChannelId: 'v9' });
  await h.service.handleInteraction(outsider);
  assert.match(outsider.followUps[0].content, /同じVCのメンバーだけ/);
  assert.equal(session.phase, 'work');
  assert.equal(h.ttsCalls.length, 1);

  h.setNow(T0 + 3 * MIN);
  const skip = h.interaction({ button: 'skip', userId: 'u2' });
  await h.service.handleInteraction(skip);
  assert.equal(session.phase, 'long_break');
  assert.equal(session.endsAt, T0 + 18 * MIN);
  assert.equal(h.ttsCalls.at(-1).repeat, 2);
  assert.match(h.channel.posts().at(-1).payload.content, /長休憩開始/);

  // 長休憩skipで完了（鳩3回）
  const skip2 = h.interaction({ button: 'skip', userId: 'u2' });
  await h.service.handleInteraction(skip2);
  assert.deepEqual(h.service.state.sessions, {});
  assert.equal(h.ttsCalls.at(-1).repeat, 3);
});

test('stop: 開始者・管理者はVC外から可、他人は不可。音は鳴らない', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 25 } }),
  );

  const stranger = h.interaction({
    subcommand: 'stop',
    userId: 'u9',
    voiceChannelId: null,
  });
  await h.service.handleInteraction(stranger);
  assert.match(stranger.editReplies[0].content, /VCに入ってから|停止できるのは/);
  assert.ok(h.service.state.sessions['g1:v1']);

  const starter = h.interaction({
    subcommand: 'stop',
    userId: 'u1',
    voiceChannelId: null,
  });
  await h.service.handleInteraction(starter);
  assert.match(starter.editReplies[0].content, /終了した/);
  assert.deepEqual(h.service.state.sessions, {});
  assert.equal(h.ttsCalls.length, 1, '開始時のみ');

  // 管理者もVC外から止められる
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 25 } }),
  );
  const admin = h.interaction({
    subcommand: 'stop',
    userId: 'u9',
    voiceChannelId: null,
    isAdmin: true,
  });
  await h.service.handleInteraction(admin);
  assert.deepEqual(h.service.state.sessions, {});
});

test('status: 状態Embedをephemeralで返す', async () => {
  const h = makeHarness();
  await h.start();
  const none = h.interaction({ subcommand: 'status' });
  await h.service.handleInteraction(none);
  assert.match(none.editReplies[0].content, /動いてない/);

  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 25 } }),
  );
  const status = h.interaction({ subcommand: 'status', userId: 'u2' });
  await h.service.handleInteraction(status);
  assert.match(status.editReplies[0].embeds[0].data.title, /集中中/);
  assert.deepEqual(status.editReplies[0].components, []);
});

test('対象ギルド外ではコマンド登録も応答もしない', async () => {
  const h = makeHarness({ guildIds: ['other-guild'] });
  await h.start();
  assert.deepEqual(h.registeredGuilds, []);
  const interaction = h.interaction({ subcommand: 'start' });
  await h.service.handleInteraction(interaction);
  assert.equal(interaction.replies.length + interaction.deferReplies.length, 0);
  assert.deepEqual(h.service.state.sessions, {});
});

test('復元: 期限前はタイマーを張り直すだけ', async () => {
  const session = seedSession();
  const h = makeHarness({ seedSessions: { 'g1:v1': session } });
  h.setNow(T0 + 10 * MIN);
  await h.start();
  assert.equal(h.activeTimers().length, 1);
  assert.equal(h.activeTimers()[0].ms, 15 * MIN);
  assert.equal(h.channel.posts().length, 0);
  assert.equal(h.ttsCalls.length, 0);
});

test('復元: 期限超過1フェーズは1回だけ通知して次フェーズへ', async () => {
  const session = seedSession();
  const h = makeHarness({ seedSessions: { 'g1:v1': session } });
  h.setNow(T0 + 27 * MIN); // 集中25分を2分超過、休憩中のはず
  await h.start();
  const restored = h.service.state.sessions['g1:v1'];
  assert.equal(restored.phase, 'break');
  assert.equal(restored.endsAt, T0 + 30 * MIN);
  assert.equal(h.channel.posts().length, 1);
  assert.equal(h.ttsCalls.length, 1);
  assert.equal(h.ttsCalls[0].repeat, 2);
  assert.equal(h.activeTimers()[0].ms, 3 * MIN);
});

test('復元: 複数フェーズ超過でも通知は1回で現在フェーズに着地', async () => {
  const session = seedSession();
  const h = makeHarness({ seedSessions: { 'g1:v1': session } });
  h.setNow(T0 + 70 * MIN); // work3の10分経過時点
  await h.start();
  const restored = h.service.state.sessions['g1:v1'];
  assert.equal(restored.phase, 'work');
  assert.equal(restored.cycle, 3);
  assert.equal(restored.endsAt, T0 + 85 * MIN);
  assert.equal(h.channel.posts().length, 1);
  assert.match(h.channel.posts()[0].payload.content, /集中（3\/4サイクル目）開始/);
  assert.equal(h.ttsCalls.length, 1);
  assert.equal(h.ttsCalls[0].repeat, 1);
});

test('復元: 全サイクル完了済みは完了通知1回で終了', async () => {
  const session = seedSession({}, { workMinutes: 1, longBreakMinutes: 1, cycles: 1 });
  const h = makeHarness({ seedSessions: { 'g1:v1': session } });
  h.setNow(T0 + 500 * MIN);
  await h.start();
  assert.deepEqual(h.service.state.sessions, {});
  assert.equal(h.channel.posts().length, 1);
  assert.match(h.channel.posts()[0].payload.content, /ポモドーロ完了/);
  assert.equal(h.ttsCalls.length, 1);
  assert.equal(h.ttsCalls[0].repeat, 3);
  assert.equal(h.activeTimers().length, 0);
});

test('復元: 一時停止中はそのまま（タイマーなし・通知なし）', async () => {
  const session = seedSession({
    paused: true,
    endsAt: null,
    remainingMs: 15 * MIN,
  });
  const h = makeHarness({ seedSessions: { 'g1:v1': session } });
  h.setNow(T0 + 5000 * MIN);
  await h.start();
  const restored = h.service.state.sessions['g1:v1'];
  assert.equal(restored.paused, true);
  assert.equal(restored.remainingMs, 15 * MIN);
  assert.equal(h.activeTimers().length, 0);
  assert.equal(h.channel.posts().length, 0);
  assert.equal(h.ttsCalls.length, 0);
});

test('復元: 壊れたセッションは破棄して他は生かす', async () => {
  const good = seedSession();
  const h = makeHarness({
    seedSessions: {
      'g1:v1': good,
      'g1:v2': { guildId: 'g1', voiceChannelId: 'v2', phase: 'nope' },
    },
  });
  await h.start();
  assert.deepEqual(Object.keys(h.service.state.sessions), ['g1:v1']);
});

test('複数VCで同時に保持できる', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 25 } }),
  );
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      userId: 'u2',
      voiceChannelId: 'v2',
      options: { work: 10 },
    }),
  );
  assert.deepEqual(Object.keys(h.service.state.sessions).sort(), ['g1:v1', 'g1:v2']);
  assert.equal(h.activeTimers().length, 2);
});

test('ステータス表示: 開始・切替・一時停止・再開・完了で設定とクリア', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      options: { work: 1, break: 1, long_break: 1, cycles: 1 },
    }),
  );
  const session = h.service.state.sessions['g1:v1'];
  assert.equal(session.channelStatus, true);
  assert.equal(session.lastStatusText, '🍅 集中中 1/1');
  assert.deepEqual(h.restCalls, [
    { route: '/channels/v1/voice-status', body: { status: '🍅 集中中 1/1' } },
  ]);

  await h.service.handleInteraction(h.interaction({ subcommand: 'pause' }));
  assert.equal(h.restCalls.at(-1).body.status, '⏸ 一時停止中');
  await h.service.handleInteraction(h.interaction({ subcommand: 'resume' }));
  assert.equal(h.restCalls.at(-1).body.status, '🍅 集中中 1/1');

  // work → long_break
  h.setNow(T0 + MIN);
  await h.fireTimer();
  assert.equal(h.restCalls.at(-1).body.status, '🌙 長休憩中');

  // long_break → 完了でクリア
  h.setNow(T0 + 2 * MIN);
  await h.fireTimer();
  assert.deepEqual(h.restCalls.at(-1), {
    route: '/channels/v1/voice-status',
    body: { status: null },
  });
  assert.deepEqual(h.service.state.sessions, {});
});

test('ステータス表示: start status:false とギルド無効、明示trueは優先', async () => {
  const off = makeHarness();
  await off.start();
  await off.service.handleInteraction(
    off.interaction({ subcommand: 'start', options: { status: false } }),
  );
  assert.equal(off.restCalls.length, 0);
  assert.equal(off.service.state.sessions['g1:v1'].channelStatus, false);
  // stopでもクリアを叩かない（設定していないため）
  await off.service.handleInteraction(off.interaction({ subcommand: 'stop' }));
  assert.equal(off.restCalls.length, 0);

  const guildOff = makeHarness({
    seedSettings: { g1: { channelStatus: false } },
  });
  await guildOff.start();
  await guildOff.service.handleInteraction(
    guildOff.interaction({ subcommand: 'start' }),
  );
  assert.equal(guildOff.restCalls.length, 0, 'ギルド無効が既定になる');

  const explicit = makeHarness({
    seedSettings: { g1: { channelStatus: false } },
  });
  await explicit.start();
  await explicit.service.handleInteraction(
    explicit.interaction({ subcommand: 'start', options: { status: true } }),
  );
  assert.equal(explicit.restCalls.length, 1, '明示trueはギルド無効より優先');
});

test('ステータス表示: 権限不足は開始時に警告しタイマーは継続、警告は1回だけ', async () => {
  const h = makeHarness({ botPermissions: 0n, restError: new Error('Missing Permissions') });
  await h.start();
  const start = h.interaction({
    subcommand: 'start',
    options: { work: 1, break: 1, cycles: 2 },
  });
  await h.service.handleInteraction(start);
  assert.match(start.editReplies[0].content, /SET_VOICE_CHANNEL_STATUS/);
  assert.match(start.editReplies[0].content, /MANAGE_CHANNELS/);
  const session = h.service.state.sessions['g1:v1'];
  assert.ok(session, 'タイマーは動く');
  assert.equal(session.statusWarned, true);

  // フェーズ切替でも失敗するが、テキスト警告は連投しない
  h.setNow(T0 + MIN);
  await h.fireTimer();
  assert.equal(session.phase, 'break');
  const warnings = h.channel
    .allPosts()
    .filter((post) => post.payload.content.includes('チャンネルステータス'));
  assert.equal(warnings.length, 0, '開始応答で警告済みなので投稿警告なし');
});

test('ステータス表示: 切替時API失敗は1回だけテキスト警告', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 1, break: 1, cycles: 2 } }),
  );
  // 開始後は成功していたが、途中からAPIが落ちる想定
  h.client.restError = new Error('boom');
  h.setNow(T0 + MIN);
  await h.fireTimer();
  h.setNow(T0 + 2 * MIN);
  await h.fireTimer();
  const warnings = h.channel
    .allPosts()
    .filter((post) => post.payload.content.includes('表示できなかった'));
  assert.equal(warnings.length, 1);
  assert.equal(h.service.state.sessions['g1:v1'].phase, 'work', 'タイマー継続');
});

test('config: 表示は誰でも可、変更はManageGuildのみ、保存と即時反映', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 25, cycles: 4 } }),
  );
  assert.equal(h.restCalls.at(-1).body.status, '🍅 集中中 1/4');

  const view = h.interaction({ subcommand: 'config', userId: 'u2' });
  await h.service.handleInteraction(view);
  assert.match(view.replies[0].content, /表示: 有効/);
  assert.match(view.replies[0].content, /🍅 集中中 \{cycle\}\/\{cycles\}/);
  assert.match(view.replies[0].content, /権限はそろってる/);

  const denied = h.interaction({
    subcommand: 'config',
    userId: 'u2',
    options: { work_text: '荒らし文面' },
  });
  await h.service.handleInteraction(denied);
  assert.match(denied.replies[0].content, /ManageGuild/);
  assert.deepEqual(h.service.state.settings, {});

  const changed = h.interaction({
    subcommand: 'config',
    userId: 'u3',
    manageGuild: true,
    options: { work_text: '集中！{cycle}/{cycles} {minutes}分' },
  });
  await h.service.handleInteraction(changed);
  assert.match(changed.editReplies[0].content, /集中！\{cycle\}/);
  assert.match(changed.editReplies[0].content, /進行中の1件にも反映/);
  // 進行中セッションへ即時反映
  assert.equal(h.restCalls.at(-1).body.status, '集中！1/4 25分');
  assert.equal(
    h.service.state.settings.g1.texts.work,
    '集中！{cycle}/{cycles} {minutes}分',
  );

  // 無効化したらクリアされる
  const disabled = h.interaction({
    subcommand: 'config',
    userId: 'u3',
    manageGuild: true,
    options: { channel_status: false },
  });
  await h.service.handleInteraction(disabled);
  assert.equal(h.restCalls.at(-1).body.status, null);
  assert.equal(h.service.state.sessions['g1:v1'].channelStatus, false);

  // 文面をdefaultで既定に戻す
  const reset = h.interaction({
    subcommand: 'config',
    userId: 'u3',
    manageGuild: true,
    options: { work_text: 'default', channel_status: true },
  });
  await h.service.handleInteraction(reset);
  assert.equal(h.service.state.settings.g1.texts.work, undefined);
  assert.equal(h.restCalls.at(-1).body.status, '🍅 集中中 1/4');
});

test('config: startで明示したセッションはギルド無効化でも表示を維持', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { status: true } }),
  );
  const before = h.restCalls.length;
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'config',
      manageGuild: true,
      options: { channel_status: false },
    }),
  );
  const session = h.service.state.sessions['g1:v1'];
  assert.equal(session.channelStatus, true, '明示指定が優先される');
  assert.equal(
    h.restCalls.slice(before).filter((call) => call.body.status === null).length,
    0,
  );
});

test('メンション: VCの人間全員（Bot除外）、空VCは開始者のみ、上限20人', async () => {
  const h = makeHarness();
  await h.start();
  h.voiceChannel.members.set('u2', { id: 'u2', user: { id: 'u2', bot: false } });
  h.voiceChannel.members.set('u3', { id: 'u3', user: { id: 'u3', bot: false } });
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 1, break: 1, cycles: 2 } }),
  );
  h.setNow(T0 + MIN);
  await h.fireTimer();
  let post = h.channel.posts().at(-1);
  assert.match(post.payload.content, /^<@u1> <@u2> <@u3> 🍅 集中おわり/);
  assert.deepEqual(post.payload.allowedMentions, { users: ['u1', 'u2', 'u3'] });

  // 全員抜けたら開始者のみ
  h.voiceChannel.members.clear();
  h.setNow(T0 + 2 * MIN);
  await h.fireTimer();
  post = h.channel.posts().at(-1);
  assert.match(post.payload.content, /^<@u1> 🍅/);
  assert.deepEqual(post.payload.allowedMentions, { users: ['u1'] });

  // 25人いたら20人まで＋ほか5人
  for (let i = 1; i <= 25; i += 1) {
    h.voiceChannel.members.set(`p${i}`, {
      id: `p${i}`,
      user: { id: `p${i}`, bot: false },
    });
  }
  h.setNow(T0 + 3 * MIN);
  await h.fireTimer();
  post = h.channel.posts().at(-1);
  assert.equal(post.payload.allowedMentions.users.length, 20);
  assert.match(post.payload.content, /ほか5人/);
});

test('通知の置き換え: 新規投稿後に前回を削除、stopでも削除、削除失敗でも継続', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 1, break: 1, cycles: 4 } }),
  );
  const session = h.service.state.sessions['g1:v1'];

  h.setNow(T0 + MIN);
  await h.fireTimer();
  const [firstId] = session.notificationMessageIds;
  assert.ok(firstId);

  h.setNow(T0 + 2 * MIN);
  await h.fireTimer();
  assert.deepEqual(session.notificationMessageIds.length, 1);
  assert.notEqual(session.notificationMessageIds[0], firstId);
  assert.equal(h.channel.posts().length, 1, '最新1件だけ残る');
  assert.equal(
    h.channel.allPosts().find((post) => post.id === firstId).deleted,
    true,
  );

  // 削除が失敗してもタイマーは止まらず、失敗分は配列に残る
  const beforeFailId = session.notificationMessageIds[0];
  h.channel.deleteError = new Error('Unknown Message');
  h.setNow(T0 + 3 * MIN);
  await h.fireTimer();
  assert.equal(session.phase, 'break');
  assert.ok(
    session.notificationMessageIds.includes(beforeFailId),
    '削除失敗分が保持される',
  );
  assert.equal(session.notificationMessageIds.length, 2);
  h.channel.deleteError = null;

  // stopで通知ID全件（削除失敗分含む）が消える
  const remainingIds = [...session.notificationMessageIds];
  await h.service.handleInteraction(h.interaction({ subcommand: 'stop' }));
  for (const id of remainingIds) {
    assert.equal(
      h.channel.allPosts().find((post) => post.id === id).deleted,
      true,
      `通知 ${id} が削除される`,
    );
  }
  assert.equal(h.channel.posts().length, 0, 'メンション通知は全部消える');
  assert.deepEqual(h.service.state.sessions, {});
});

test('復元: ステータス再適用と直近通知IDの引き継ぎ（旧state後方互換）', async () => {
  // channelStatus / notificationMessageIds の無い旧セッション
  const session = seedSession();
  delete session.channelStatus;
  delete session.notificationMessageIds;
  const h = makeHarness({
    seedSessions: { 'g1:v1': session },
    seedSettings: { g1: { texts: { work: '復元集中 {cycle}/{cycles}' } } },
  });
  h.setNow(T0 + 10 * MIN);
  await h.start();
  assert.equal(h.restCalls.at(-1).body.status, '復元集中 1/4');
  assert.equal(h.activeTimers().length, 1);

  // 直近通知IDがある状態で復元したら、次通知で前回分が消える
  const withNotice = seedSession({ lastNotificationMessageId: 'old-notice' });
  const h2 = makeHarness({ seedSessions: { 'g1:v1': withNotice } });
  const oldMessage = await h2.channel.send({ content: '前回の通知' });
  // 保存済みIDと実メッセージIDを合わせる（復元はファイルから読むため）
  h2.channel.messageMap.delete(oldMessage.id);
  oldMessage.id = 'old-notice';
  h2.channel.messageMap.set(oldMessage.id, oldMessage);
  h2.setNow(T0 + 27 * MIN); // 集中超過→休憩
  await h2.start();
  assert.equal(oldMessage.deleted, true);
  assert.equal(h2.channel.posts().length, 1);
  assert.match(h2.channel.posts()[0].payload.content, /休憩開始/);
});

test('最終Embedに相対タイムスタンプが残らない（完了・停止・一時停止）', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 1, cycles: 1, long_break: 1 } }),
  );
  const session = h.service.state.sessions['g1:v1'];
  const embedMessage = h.channel.messageMap.get(session.messageId);
  const embedText = () => {
    const embed = embedMessage.edits.at(-1).embeds[0].data;
    return `${embed.title}\n${embed.description}`;
  };

  await h.service.handleInteraction(h.interaction({ subcommand: 'pause' }));
  assert.equal(embedText().includes(':R>'), false, '一時停止Embed');
  await h.service.handleInteraction(h.interaction({ subcommand: 'resume' }));
  assert.match(embedText(), /<t:\d+:R>/, '進行中Embedは相対表示でよい');

  // 完了まで進める
  h.setNow(T0 + MIN);
  await h.fireTimer();
  h.setNow(T0 + 2 * MIN);
  await h.fireTimer();
  assert.match(embedText(), /完了/);
  assert.equal(embedText().includes(':R>'), false, '完了Embed');

  // 停止の場合も同様
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 25 } }),
  );
  const session2 = h.service.state.sessions['g1:v1'];
  const embedMessage2 = h.channel.messageMap.get(session2.messageId);
  await h.service.handleInteraction(h.interaction({ subcommand: 'stop' }));
  const stopped = embedMessage2.edits.at(-1).embeds[0].data;
  assert.match(stopped.title, /終了/);
  assert.equal(`${stopped.title}\n${stopped.description}`.includes(':R>'), false);
});

test('完了時に通知ID全件削除（置き換え削除の失敗分含む）', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      options: { work: 1, break: 1, long_break: 1, cycles: 1 },
    }),
  );
  const session = h.service.state.sessions['g1:v1'];
  // work→long_break の通知置き換えで削除を失敗させる
  h.setNow(T0 + MIN);
  await h.fireTimer();
  const noticeId = session.notificationMessageIds[0];
  h.channel.deleteError = new Error('Unknown Message');
  // skipで完了へ（削除はまだ失敗するが壊れない）
  await h.service.handleInteraction(h.interaction({ subcommand: 'skip' }));
  assert.deepEqual(h.service.state.sessions, {});
  const completion = h.channel.posts().at(-1);
  assert.match(completion.payload.content, /^🍅 ポモドーロ完了/);
  assert.equal(completion.payload.content.includes('<@'), false);
  // 削除失敗した通知は残ってしまうが、完了処理自体は完了する
  assert.equal(
    h.channel.allPosts().find((post) => post.id === noticeId).deleted,
    undefined,
  );
});

test('下限: 一般ユーザーは集中4分・休憩2分を拒否され、下限ちょうどは開始できる', async () => {
  const h = makeHarness();
  await h.start();

  const rejectedWork = h.interaction({
    subcommand: 'start',
    userId: 'u2',
    options: { work: 4 },
  });
  await h.service.handleInteraction(rejectedWork);
  assert.deepEqual(h.service.state.sessions, {});
  assert.match(rejectedWork.replies[0].content, /一般ユーザーは5分以上/);
  assert.ok(rejectedWork.replies[0].flags, 'ephemeralで案内する');

  const rejectedBreak = h.interaction({
    subcommand: 'start',
    userId: 'u2',
    options: { work: 25, break: 2, long_break: 2 },
  });
  await h.service.handleInteraction(rejectedBreak);
  assert.deepEqual(h.service.state.sessions, {});
  assert.match(rejectedBreak.replies[0].content, /一般ユーザーは3分以上/);

  const rejectedCycles = h.interaction({
    subcommand: 'start',
    userId: 'u2',
    options: { work: 25, cycles: 5 },
  });
  await h.service.handleInteraction(rejectedCycles);
  assert.deepEqual(h.service.state.sessions, {});
  assert.match(rejectedCycles.replies[0].content, /一般ユーザーは4まで/);
  assert.ok(rejectedCycles.replies[0].flags, 'ephemeralで案内する');

  const allowed = h.interaction({
    subcommand: 'start',
    userId: 'u2',
    options: { work: 5, break: 3, long_break: 3, cycles: 4 },
  });
  await h.service.handleInteraction(allowed);
  const session = h.service.state.sessions['g1:v1'];
  assert.ok(session);
  assert.equal(session.workMinutes, 5);
  assert.equal(session.breakMinutes, 3);
  assert.equal(session.longBreakMinutes, 3);
  assert.equal(session.cycles, 4);
});

test('下限: ManageGuild保持者とオーナーは1分から開始できる', async () => {
  const h = makeHarness();
  await h.start();

  // ManageGuild 保持者（オーナーではない u2）
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      userId: 'u2',
      manageGuild: true,
      options: { work: 1, break: 1, long_break: 1, cycles: 12 },
    }),
  );
  assert.equal(h.service.state.sessions['g1:v1'].workMinutes, 1);
  assert.equal(h.service.state.sessions['g1:v1'].cycles, 12);
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'stop', userId: 'u2', manageGuild: true }),
  );
  assert.deepEqual(h.service.state.sessions, {});

  // オーナー本人（harness既定 ownerId=u1、ManageGuildなし）
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      userId: 'u1',
      options: { work: 1, break: 1, long_break: 1, cycles: 1 },
    }),
  );
  assert.equal(h.service.state.sessions['g1:v1'].workMinutes, 1);
});

test('下限: 進行中の短時間セッションは復元で落とされない', async () => {
  const session = seedSession(
    { startedBy: 'u2' },
    { workMinutes: 1, breakMinutes: 1, longBreakMinutes: 1, cycles: 12 },
  );
  const h = makeHarness({ seedSessions: { 'g1:v1': session } });
  await h.start();
  const restored = h.service.state.sessions['g1:v1'];
  assert.ok(restored, '1分セッションが復元される');
  assert.equal(restored.workMinutes, 1);
  assert.equal(restored.cycles, 12);
  assert.equal(h.activeTimers().length, 1);
  assert.equal(h.activeTimers()[0].ms, MIN);
});
