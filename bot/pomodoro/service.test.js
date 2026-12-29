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
    return this.sent.filter((message) => message.payload.content);
  }
}

class FakeClient extends EventEmitter {
  constructor() {
    super();
    this.guilds = { cache: new Map([['g1', { id: 'g1' }]]) };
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
        has: (flag) => isAdmin && flag === PermissionFlagsBits.Administrator,
      },
    };
    this.commandName = 'pomodoro';
    this.customId = button ? `pomodoro:${button}:v1` : null;
    this.options = {
      getSubcommand: () => subcommand,
      getInteger: (name) => options[name] ?? null,
      getString: (name) => options[name] ?? null,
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

function makeHarness({ ttsResult = { ok: true, status: 'queued' }, seedSessions = null, guildIds = [] } = {}) {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'pomodoro-service-'));
  if (seedSessions) {
    fs.writeFileSync(
      path.join(dataDir, 'state.json'),
      JSON.stringify({ version: 1, sessions: seedSessions }),
    );
  }
  let now = T0;
  const timers = [];
  const ttsCalls = [];
  const registeredGuilds = [];
  const client = new FakeClient();
  const channel = new FakeTextChannel('t1');
  client.channelMap.set('t1', channel);

  const service = createPomodoroService(
    client,
    {
      dataDir,
      guildIds,
      token: 'token',
      clientId: 'client',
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
  const { options } = validateStartOptions(optionOverrides);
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
    ['pause', 'resume', 'skip', 'start', 'status', 'stop'],
  );
  const startOpts = Object.fromEntries(
    subs.start.options.map((opt) => [opt.name, opt]),
  );
  assert.equal(startOpts.work.min_value, 1);
  assert.equal(startOpts.work.max_value, 180);
  assert.equal(startOpts.volume.min_value, 5);
  assert.equal(startOpts.volume.max_value, 30);
  assert.equal(startOpts.cycles.max_value, 12);
  assert.deepEqual(
    startOpts.sound.choices.map((choice) => choice.value),
    ['cuckoo', 'none'],
  );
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
  posts = h.channel.posts();
  assert.equal(posts.length, 4);
  assert.match(posts.at(-1).payload.content, /ポモドーロ完了/);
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
