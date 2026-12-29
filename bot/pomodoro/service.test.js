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
    // VCのテキストチャット（ダッシュボードのフォールバック表示先）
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

  setHumans(memberIds) {
    for (const [id, member] of [...this.members]) {
      if (!member.user.bot) this.members.delete(id);
    }
    for (const memberId of memberIds) {
      this.members.set(memberId, {
        id: memberId,
        user: { id: memberId, bot: false },
      });
    }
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
  // panelAction: パネルボタン、modalKind: 'custom' | 'config' のモーダル送信、
  // button: セッションEmbedのボタン、subcommand: 旧サブコマンド指定を
  // 等価なパネル操作へ翻訳する（既存テストの移行用）。
  constructor({
    subcommand = null,
    options = {},
    userId = 'u1',
    voiceChannelId = 'v1',
    isAdmin = false,
    manageGuild = false,
    button = null,
    checkinCycle = null,
    panelAction = null,
    dashboardAction = null,
    dashboardModal = false,
    prefs = { sound: 'cuckoo', statusMode: 'guild' },
    modalKind = null,
    fields = {},
    channel = null,
    channelId = 't1',
    message = null,
  } = {}) {
    this.guildId = 'g1';
    this.channelId = channelId;
    this.channel = channel;
    this.message = message;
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

    if (subcommand === 'start') {
      modalKind = 'custom';
      prefs = {
        sound: options.sound ?? 'cuckoo',
        statusMode:
          options.status == null ? 'guild' : options.status ? 'on' : 'off',
      };
      fields = {
        work: options.work ?? '',
        break: options.break ?? '',
        long_break: options.long_break ?? '',
        cycles: options.cycles ?? '',
        volume: options.volume ?? '',
      };
    } else if (['pause', 'resume', 'skip', 'stop'].includes(subcommand)) {
      panelAction = subcommand;
    } else if (subcommand === 'status') {
      panelAction = 'refresh';
    } else if (subcommand === 'config') {
      const textKeys = ['work_text', 'break_text', 'long_break_text', 'paused_text'];
      if (textKeys.some((key) => options[key] != null)) {
        modalKind = 'config';
        fields = Object.fromEntries(
          textKeys.map((key) => [key, options[key] ?? '🍅 集中中 {cycle}/{cycles}']),
        );
        // 触っていない欄は現在値と同じ扱いにするため、既定文面を入れる。
        // ただし work_text 以外の既定はテスト側で上書きされる場合がある。
        fields.break_text = options.break_text ?? '☕ 休憩中';
        fields.long_break_text = options.long_break_text ?? '🌙 長休憩中';
        fields.paused_text = options.paused_text ?? '⏸ 一時停止中';
      } else if (options.channel_status != null) {
        panelAction = 'config-toggle';
      } else {
        panelAction = 'config';
      }
    }

    this.customId = checkinCycle != null
      ? `pomodoro-checkin:v1:${checkinCycle}`
      : button
        ? `pomodoro:${button}:v1`
        : dashboardAction
          ? `pomodoro-dash:${dashboardAction}:v1:${prefs.sound}:${prefs.statusMode}`
          : dashboardModal
            ? `pomodoro-dash-modal:custom:v1:${prefs.sound}:${prefs.statusMode}`
            : panelAction
              ? `pomodoro-panel:${panelAction}:${prefs.sound}:${prefs.statusMode}`
              : modalKind
                ? `pomodoro-panel-modal:${modalKind}:${prefs.sound}:${prefs.statusMode}`
                : null;
    this.fields = {
      getTextInputValue: (id) =>
        fields[id] == null ? '' : String(fields[id]),
    };
    this.options = {
      getSubcommand: () => subcommand,
      getInteger: (name) => options[name] ?? null,
      getString: (name) => options[name] ?? null,
      getBoolean: (name) => options[name] ?? null,
    };
    this.isButton = () =>
      Boolean(button || panelAction || dashboardAction || checkinCycle != null);
    this.isModalSubmit = () => Boolean(modalKind || dashboardModal);
    this.isFromMessage = () => Boolean(modalKind || dashboardModal);
    this.isChatInputCommand = () =>
      !button && !panelAction && !modalKind && !dashboardAction && !dashboardModal;
    this.replies = [];
    this.deferReplies = [];
    this.editReplies = [];
    this.updates = [];
    this.modals = [];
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
    return this.replyMessage;
  }

  async fetchReply() {
    return this.replyMessage;
  }

  async update(payload) {
    this.updates.push(payload);
    return payload;
  }

  async showModal(modal) {
    this.modals.push(modal);
    return modal;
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
  seedDashboards = null,
  guildIds = [],
  botPermissions = null,
  restError = null,
  // 既定の操作者 u1 はオーナー（既存テストの1分開始はデバッグ運転）。
  // 一般ユーザーの下限テストは userId: 'u2' で行う。
  ownerId = 'u1',
  levelService = null,
  // 一時VCの生成部屋モック。null なら temp-channels 未配線（ダッシュボード無効）。
  // 配列で渡すと getTempVoiceRoom / listTempVoiceRooms がその内容を返す
  // （テスト中に書き換え可能）。
  tempRooms = null,
} = {}) {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'pomodoro-service-'));
  if (seedSessions || seedSettings || seedDashboards) {
    fs.writeFileSync(
      path.join(dataDir, 'state.json'),
      JSON.stringify({
        version: 1,
        sessions: seedSessions ?? {},
        ...(seedSettings ? { settings: seedSettings } : {}),
        ...(seedDashboards ? { dashboards: seedDashboards } : {}),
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
      levelService,
      tempChannels: tempRooms
        ? {
            getTempVoiceRoom: (guildId, voiceChannelId) =>
              tempRooms.find(
                (room) =>
                  String(room.guildId) === String(guildId) &&
                  String(room.voiceChannelId) === String(voiceChannelId),
              ) ?? null,
            listTempVoiceRooms: (guildId) =>
              tempRooms.filter(
                (room) => String(room.guildId) === String(guildId),
              ),
          }
        : null,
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
    tempRooms,
    dataDir,
    // 入退室イベントを実ハンドラ経由で流し、完了まで待つ
    async voiceMove(userId, fromChannelId, toChannelId, bot = false) {
      const state = (channelId) => ({
        id: userId,
        channelId,
        guild: { id: 'g1' },
        member: { user: { id: userId, bot } },
      });
      await service.onVoiceStateUpdate(state(fromChannelId), state(toChannelId));
    },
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

test('コマンド定義: 単一コマンドでサブコマンドなし（パネル方式）', () => {
  const commands = buildPomodoroCommands();
  assert.equal(commands.length, 1);
  const [command] = commands;
  assert.equal(command.name, 'pomodoro');
  assert.equal(command.dm_permission, false);
  assert.ok(!command.options || command.options.length === 0);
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
  // パネルは実行中表示に更新される
  assert.match(interaction.editReplies[0].content, /開始したよ/);
  assert.match(
    interaction.editReplies[0].embeds[0].data.description,
    /集中中 1\/2サイクル目、残り <t:\d+:R>/,
  );
  // セッションEmbedはテキストチャンネルへ投稿される
  const embedMessage = h.channel.messageMap.get(session.messageId);
  const embed = embedMessage.payload.embeds[0].data;
  assert.match(embed.title, /集中中（1\/2/);
  assert.match(embed.description, /<t:\d+:R>/);
  // ボタンが付いている
  const buttons = embedMessage.payload.components[0].components.map(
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
  assert.match(outside.editReplies[0].content, /VCに入ってから/);
  assert.deepEqual(h.service.state.sessions, {});

  const invalid = h.interaction({
    subcommand: 'start',
    options: { volume: 100 },
  });
  await h.service.handleInteraction(invalid);
  assert.match(invalid.editReplies[0].content, /音量%/);
  assert.deepEqual(h.service.state.sessions, {});

  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 1 } }),
  );
  const duplicate = h.interaction({ subcommand: 'start', userId: 'u2' });
  await h.service.handleInteraction(duplicate);
  assert.match(duplicate.editReplies[0].content, /もうポモドーロが動いてる/);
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
  assert.match(i3.editReplies[0].content, /^開始したよ。$/);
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

test('status: パネル更新で現在の状態を表示する', async () => {
  const h = makeHarness();
  await h.start();
  const none = h.interaction({ subcommand: 'status' });
  await h.service.handleInteraction(none);
  assert.match(none.updates[0].embeds[0].data.description, /動いてない/);

  await h.service.handleInteraction(
    h.interaction({ subcommand: 'start', options: { work: 25 } }),
  );
  const status = h.interaction({ subcommand: 'status', userId: 'u2' });
  await h.service.handleInteraction(status);
  assert.match(
    status.updates[0].embeds[0].data.description,
    /集中中 1\/4サイクル目/,
  );
  // 実行中は開始系ボタンが無効、一時停止が有効
  const buttons = status.updates[0].components.flatMap((row) =>
    row.components.map((button) => button.data),
  );
  const byAction = Object.fromEntries(
    buttons.map((button) => [button.custom_id.split(':')[1], button]),
  );
  assert.equal(byAction.start.disabled, true);
  assert.equal(byAction.pause.disabled, false);
  assert.equal(byAction.resume.disabled, true);
});

test('対象ギルド外ではコマンド登録も応答もしない', async () => {
  const h = makeHarness({ guildIds: ['other-guild'] });
  await h.start();
  assert.deepEqual(h.registeredGuilds, []);
  const interaction = h.interaction({ subcommand: 'start' });
  await h.service.handleInteraction(interaction);
  assert.equal(
    interaction.replies.length +
      interaction.deferReplies.length +
      interaction.deferUpdates,
    0,
  );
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
  const viewEmbed = view.updates[0].embeds[0].data;
  const viewFields = Object.fromEntries(
    viewEmbed.fields.map((field) => [field.name, field.value]),
  );
  assert.equal(viewFields['ステータス表示'], '有効');
  assert.equal(viewFields['一時VC入室時の自動表示'], '有効');
  assert.match(viewFields['集中中'], /🍅 集中中 \{cycle\}\/\{cycles\}/);
  assert.match(viewFields['Botの権限'], /権限はそろってる/);
  assert.match(viewEmbed.description, /閲覧のみ/);
  // 非管理者は変更ボタンが無効
  const viewButtons = view.updates[0].components[0].components.map(
    (button) => button.data,
  );
  assert.equal(
    viewButtons.find((button) => button.custom_id.includes('config-edit'))
      .disabled,
    true,
  );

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
  assert.match(changed.editReplies[0].content, /設定を保存したよ/);
  assert.match(changed.editReplies[0].content, /進行中の1件にも反映/);
  const changedFields = Object.fromEntries(
    changed.editReplies[0].embeds[0].data.fields.map((field) => [
      field.name,
      field.value,
    ]),
  );
  assert.match(changedFields['集中中'], /集中！\{cycle\}/);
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

  // 文面をdefaultで既定に戻し、表示もトグルで有効へ戻す
  const reset = h.interaction({
    subcommand: 'config',
    userId: 'u3',
    manageGuild: true,
    options: { work_text: 'default' },
  });
  await h.service.handleInteraction(reset);
  await h.service.handleInteraction(
    h.interaction({
      panelAction: 'config-toggle',
      userId: 'u3',
      manageGuild: true,
    }),
  );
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
  assert.match(rejectedWork.editReplies[0].content, /一般ユーザーは5分以上/);
  assert.equal(rejectedWork.deferUpdates, 1, 'パネル上で案内する');

  const rejectedBreak = h.interaction({
    subcommand: 'start',
    userId: 'u2',
    options: { work: 25, break: 2, long_break: 2 },
  });
  await h.service.handleInteraction(rejectedBreak);
  assert.deepEqual(h.service.state.sessions, {});
  assert.match(rejectedBreak.editReplies[0].content, /一般ユーザーは3分以上/);

  const rejectedCycles = h.interaction({
    subcommand: 'start',
    userId: 'u2',
    options: { work: 25, cycles: 5 },
  });
  await h.service.handleInteraction(rejectedCycles);
  assert.deepEqual(h.service.state.sessions, {});
  assert.match(rejectedCycles.editReplies[0].content, /一般ユーザーは4まで/);
  assert.equal(rejectedCycles.deferUpdates, 1, 'パネル上で案内する');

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

function panelButtons(payload) {
  return Object.fromEntries(
    payload.components
      .flatMap((row) => row.components.map((button) => button.data))
      .map((button) => [button.custom_id.split(':')[1], button]),
  );
}

test('パネル: /pomodoro単体でephemeralパネル、状態別ボタン', async () => {
  const h = makeHarness();
  await h.start();

  const panel = h.interaction({});
  await h.service.handleInteraction(panel);
  assert.equal(panel.replies.length, 1);
  assert.ok(panel.replies[0].flags, 'ephemeral');
  let buttons = panelButtons(panel.replies[0]);
  assert.equal(buttons.start.disabled, false);
  assert.equal(buttons.custom.disabled, false);
  assert.equal(buttons.pause.disabled, true);
  assert.equal(buttons.config.disabled, false);
  assert.match(buttons['toggle-sound'].label, /鳩時計/);

  // VC外では開始系が無効、設定は閲覧できる
  const outside = h.interaction({ voiceChannelId: null });
  await h.service.handleInteraction(outside);
  buttons = panelButtons(outside.replies[0]);
  assert.equal(buttons.start.disabled, true);
  assert.equal(buttons.custom.disabled, true);
  assert.equal(buttons.config.disabled, false);
  assert.match(
    outside.replies[0].embeds[0].data.description,
    /VCに入ってから開始/,
  );
});

test('パネル: トグルがcustomIdに保持され開始に適用される', async () => {
  const h = makeHarness();
  await h.start();

  const toggleSound = h.interaction({ panelAction: 'toggle-sound' });
  await h.service.handleInteraction(toggleSound);
  let buttons = panelButtons(toggleSound.updates[0]);
  assert.match(buttons['toggle-sound'].label, /なし/);
  assert.match(buttons.start.custom_id, /:none:guild$/);

  const toggleStatus = h.interaction({
    panelAction: 'toggle-status',
    prefs: { sound: 'none', statusMode: 'guild' },
  });
  await h.service.handleInteraction(toggleStatus);
  buttons = panelButtons(toggleStatus.updates[0]);
  assert.match(buttons.start.custom_id, /:none:on$/);

  // 音なし・表示ONで開始（鳩は鳴らず、ステータスは設定される）
  const start = h.interaction({
    panelAction: 'start',
    prefs: { sound: 'none', statusMode: 'on' },
  });
  await h.service.handleInteraction(start);
  const session = h.service.state.sessions['g1:v1'];
  assert.ok(session);
  assert.equal(session.sound, 'none');
  assert.equal(session.channelStatus, true);
  assert.equal(session.channelStatusExplicit, true);
  assert.equal(h.ttsCalls.length, 0);
  assert.equal(h.restCalls.length, 1);
  buttons = panelButtons(start.editReplies[0]);
  assert.equal(buttons.start.disabled, true);
  assert.equal(buttons.pause.disabled, false);
  assert.equal(buttons['toggle-sound'].disabled, true);
});

test('パネル: カスタム開始モーダルの表示・パースエラー・制限', async () => {
  const h = makeHarness();
  await h.start();

  const open = h.interaction({ panelAction: 'custom' });
  await h.service.handleInteraction(open);
  assert.equal(open.modals.length, 1);
  const modal = open.modals[0].toJSON();
  assert.match(modal.custom_id, /^pomodoro-panel-modal:custom:/);
  assert.equal(modal.components.length, 5);
  assert.equal(
    modal.components[0].components[0].value,
    '25',
    '既定値が初期表示される',
  );

  // 数値でない入力はephemeralで理由を返し、開始しない
  const bad = h.interaction({
    modalKind: 'custom',
    fields: { work: 'abc', break: '5', long_break: '15', cycles: '4', volume: '15' },
  });
  await h.service.handleInteraction(bad);
  assert.match(bad.replies[0].content, /整数で入力/);
  assert.ok(bad.replies[0].flags, 'ephemeral');
  assert.deepEqual(h.service.state.sessions, {});

  // 一般ユーザーの制限違反も開始しない
  const limited = h.interaction({
    modalKind: 'custom',
    userId: 'u2',
    fields: { work: '1', break: '5', long_break: '15', cycles: '4', volume: '15' },
  });
  await h.service.handleInteraction(limited);
  assert.match(limited.editReplies[0].content, /一般ユーザーは5分以上/);
  assert.deepEqual(h.service.state.sessions, {});

  // 正常なカスタム値で開始できる
  const ok = h.interaction({
    modalKind: 'custom',
    userId: 'u2',
    fields: { work: '50', break: '10', long_break: '20', cycles: '2', volume: '10' },
  });
  await h.service.handleInteraction(ok);
  const session = h.service.state.sessions['g1:v1'];
  assert.equal(session.workMinutes, 50);
  assert.equal(session.cycles, 2);
  assert.equal(session.volumePercent, 10);
  assert.match(ok.editReplies[0].content, /開始したよ/);
});

test('パネル: 設定ビューの権限別表示・トグル・文面編集・既定に戻す', async () => {
  const h = makeHarness();
  await h.start();

  // 非管理者は閲覧のみ（変更ボタン無効、モーダルも開けない）
  const view = h.interaction({ panelAction: 'config', userId: 'u2' });
  await h.service.handleInteraction(view);
  let buttons = panelButtons(view.updates[0]);
  assert.equal(buttons['config-toggle'].disabled, true);
  assert.equal(buttons['config-edit'].disabled, true);
  assert.equal(buttons.back.disabled, false);

  const deniedEdit = h.interaction({ panelAction: 'config-edit', userId: 'u2' });
  await h.service.handleInteraction(deniedEdit);
  assert.equal(deniedEdit.modals.length, 0);
  assert.match(deniedEdit.replies[0].content, /ManageGuild/);

  const deniedToggle = h.interaction({
    panelAction: 'config-toggle',
    userId: 'u2',
  });
  await h.service.handleInteraction(deniedToggle);
  assert.match(deniedToggle.replies[0].content, /ManageGuild/);
  assert.deepEqual(h.service.state.settings, {});

  // 管理者は文面編集モーダルを開ける（現在値が初期表示）
  const open = h.interaction({
    panelAction: 'config-edit',
    userId: 'u3',
    manageGuild: true,
  });
  await h.service.handleInteraction(open);
  assert.equal(open.modals.length, 1);
  assert.equal(open.modals[0].toJSON().components.length, 4);
  assert.match(
    open.modals[0].toJSON().components[0].components[0].value,
    /集中中/,
  );

  const edit = h.interaction({
    modalKind: 'config',
    userId: 'u3',
    manageGuild: true,
    fields: {
      work_text: '作業中 {cycle}/{cycles}',
      break_text: '☕ 休憩中',
      long_break_text: '🌙 長休憩中',
      paused_text: '⏸ 一時停止中',
    },
  });
  await h.service.handleInteraction(edit);
  assert.equal(h.service.state.settings.g1.texts.work, '作業中 {cycle}/{cycles}');
  assert.equal(h.service.state.settings.g1.texts.break, undefined, '未変更欄は保存しない');
  assert.match(edit.editReplies[0].content, /設定を保存したよ/);

  // トグルで無効化、既定に戻すで全て初期化
  const toggle = h.interaction({
    panelAction: 'config-toggle',
    userId: 'u3',
    manageGuild: true,
  });
  await h.service.handleInteraction(toggle);
  assert.equal(h.service.state.settings.g1.channelStatus, false);

  const reset = h.interaction({
    panelAction: 'config-reset',
    userId: 'u3',
    manageGuild: true,
  });
  await h.service.handleInteraction(reset);
  assert.equal(h.service.state.settings.g1.channelStatus, true);
  assert.deepEqual(h.service.state.settings.g1.texts, {});
  buttons = panelButtons(reset.editReplies[0]);
  assert.equal(buttons['config-toggle'].disabled, false);
});

test('パネル: 操作権限判定（VC外からの偽装ボタンは効かない）', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(h.interaction({ panelAction: 'start' }));
  const session = h.service.state.sessions['g1:v1'];
  assert.ok(session);

  // VC外の他人が一時停止ボタンを押しても止まらない
  const outsider = h.interaction({
    panelAction: 'pause',
    userId: 'u9',
    voiceChannelId: null,
  });
  await h.service.handleInteraction(outsider);
  assert.equal(session.paused, false);
  assert.match(outsider.editReplies[0].content, /VCに入ってから/);

  // 同じVCのメンバーはパネルから一時停止・再開できる
  const pause = h.interaction({ panelAction: 'pause', userId: 'u2' });
  await h.service.handleInteraction(pause);
  assert.equal(session.paused, true);
  assert.match(pause.editReplies[0].content, /一時停止した/);
  let buttons = panelButtons(pause.editReplies[0]);
  assert.equal(buttons.resume.disabled, false);
  assert.equal(buttons.pause.disabled, true);

  const resume = h.interaction({ panelAction: 'resume', userId: 'u2' });
  await h.service.handleInteraction(resume);
  assert.equal(session.paused, false);
  buttons = panelButtons(resume.editReplies[0]);
  assert.equal(buttons.pause.disabled, false);
});

function makeLevelServiceMock({ enabled = true } = {}) {
  const grantCalls = [];
  return {
    grantCalls,
    isPomodoroXpEnabled: () => enabled,
    grantPomodoroXp: async (args) => {
      grantCalls.push(args);
      return {
        enabled,
        grants: enabled
          ? args.entries.map((entry) => ({
              userId: entry.userId,
              displayName: `${entry.userId}さん`,
              xp: 10,
            }))
          : [],
      };
    },
  };
}

function checkinButtonOf(post) {
  const rows = post?.payload.components ?? [];
  for (const row of rows) {
    for (const component of row.components ?? []) {
      if (String(component.data.custom_id).startsWith('pomodoro-checkin:')) {
        return component.data;
      }
    }
  }
  return null;
}

test('完遂EXP: 休憩チェックイン→集中へ引き継ぎ→完了で付与と列挙', async () => {
  const levelService = makeLevelServiceMock();
  const h = makeHarness({ levelService });
  await h.start();
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      options: { work: 1, break: 1, long_break: 1, cycles: 2 },
    }),
  );
  const session = h.service.state.sessions['g1:v1'];
  assert.deepEqual(session.presentMemberIds, ['u1']);

  // 集中1終了 → 休憩通知にチェックインボタン、機会1
  h.setNow(T0 + MIN);
  await h.fireTimer();
  assert.equal(session.phase, 'break');
  assert.equal(session.participants.u1.focusSeconds, 60);
  assert.equal(session.checkinOpportunities, 1);
  let post = h.channel.posts().at(-1);
  assert.equal(checkinButtonOf(post)?.custom_id, 'pomodoro-checkin:v1:1');
  assert.match(post.payload.content, /いるよ/);

  // VC外は拒否、VC内は受付、二重押下は済み表示
  const outsider = h.interaction({ checkinCycle: 1, userId: 'u2', voiceChannelId: null });
  await h.service.handleInteraction(outsider);
  assert.match(outsider.replies[0].content, /VCにいる人だけ/);
  const checkin = h.interaction({ checkinCycle: 1 });
  await h.service.handleInteraction(checkin);
  assert.match(checkin.replies[0].content, /受け付けた/);
  const again = h.interaction({ checkinCycle: 1 });
  await h.service.handleInteraction(again);
  assert.match(again.replies[0].content, /チェックイン済み/);
  assert.deepEqual(session.participants.u1.checkins, [1]);

  // 休憩終了 → 集中2開始通知にも同じボタンが引き継がれ、機会は増えない
  h.setNow(T0 + 2 * MIN);
  await h.fireTimer();
  assert.equal(session.phase, 'work');
  assert.equal(session.checkinOpportunities, 1);
  post = h.channel.posts().at(-1);
  assert.equal(checkinButtonOf(post)?.custom_id, 'pomodoro-checkin:v1:1');

  // 集中2終了 → 長休憩で新しい機会、チェックインして完了
  h.setNow(T0 + 3 * MIN);
  await h.fireTimer();
  assert.equal(session.phase, 'long_break');
  assert.equal(session.participants.u1.focusSeconds, 120);
  assert.equal(session.checkinOpportunities, 2);
  post = h.channel.posts().at(-1);
  assert.equal(checkinButtonOf(post)?.custom_id, 'pomodoro-checkin:v1:2');
  await h.service.handleInteraction(h.interaction({ checkinCycle: 2 }));

  h.setNow(T0 + 4 * MIN);
  await h.fireTimer();
  assert.deepEqual(h.service.state.sessions, {});
  assert.equal(levelService.grantCalls.length, 1);
  assert.equal(levelService.grantCalls[0].guildId, 'g1');
  assert.deepEqual(
    levelService.grantCalls[0].entries.map((entry) => [
      entry.userId,
      entry.focusSeconds,
    ]),
    [['u1', 120]],
  );
  const donePost = h.channel.posts().at(-1);
  assert.match(donePost.payload.content, /ポモドーロ完了/);
  assert.match(donePost.payload.content, /完遂EXP: u1さん \+10 XP/);
  assert.deepEqual(donePost.payload.allowedMentions, { users: [] });
  assert.equal(checkinButtonOf(donePost), null);
});

test('完遂EXP: 無効時はチェックインボタンを出さず付与もしない', async () => {
  const levelService = makeLevelServiceMock({ enabled: false });
  const h = makeHarness({ levelService });
  await h.start();
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      options: { work: 1, break: 1, long_break: 1, cycles: 1 },
    }),
  );
  h.setNow(T0 + MIN);
  await h.fireTimer();
  const session = h.service.state.sessions['g1:v1'];
  assert.equal(session.phase, 'long_break');
  assert.equal(session.checkinOpportunities, 0);
  assert.equal(checkinButtonOf(h.channel.posts().at(-1)), null);
  h.setNow(T0 + 2 * MIN);
  await h.fireTimer();
  assert.equal(levelService.grantCalls.length, 0);
  assert.doesNotMatch(h.channel.posts().at(-1).payload.content, /完遂EXP/);
});

test('完遂EXP: 途中stopでは付与しない', async () => {
  const levelService = makeLevelServiceMock();
  const h = makeHarness({ levelService });
  await h.start();
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      options: { work: 1, break: 1, long_break: 1, cycles: 2 },
    }),
  );
  h.setNow(T0 + MIN);
  await h.fireTimer();
  await h.service.handleInteraction(h.interaction({ checkinCycle: 1 }));
  await h.service.handleInteraction(
    h.interaction({ subcommand: 'stop' }),
  );
  assert.deepEqual(h.service.state.sessions, {});
  assert.equal(levelService.grantCalls.length, 0);
});

test('完遂EXP: チェックイン不足だと資格なしで付与されない', async () => {
  const levelService = makeLevelServiceMock();
  const h = makeHarness({ levelService });
  await h.start();
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      options: { work: 1, break: 1, long_break: 1, cycles: 2 },
    }),
  );
  // 休憩・長休憩ともチェックインしない（機会2、必要1）
  for (let i = 1; i <= 4; i += 1) {
    h.setNow(T0 + i * MIN);
    await h.fireTimer();
  }
  assert.deepEqual(h.service.state.sessions, {});
  // 資格者ゼロなら level への依頼自体をしない
  assert.equal(levelService.grantCalls.length, 0);
  assert.doesNotMatch(h.channel.posts().at(-1).payload.content, /完遂EXP/);
});

test('滞在計測: voiceStateUpdateの入退室で区間を精算する', async () => {
  const h = makeHarness();
  await h.start();
  await h.service.handleInteraction(
    h.interaction({
      subcommand: 'start',
      options: { work: 25, break: 5, long_break: 15, cycles: 1 },
    }),
  );
  const session = h.service.state.sessions['g1:v1'];
  const voiceState = (userId, channelId, bot = false) => ({
    id: userId,
    channelId,
    guild: { id: 'g1' },
    member: { user: { id: userId, bot } },
  });

  h.setNow(T0 + 2 * MIN);
  h.client.emit('voiceStateUpdate', voiceState('u2', null), voiceState('u2', 'v1'));
  h.setNow(T0 + 5 * MIN);
  h.client.emit('voiceStateUpdate', voiceState('u2', 'v1'), voiceState('u2', null));
  // Botの入室は数えない
  h.client.emit('voiceStateUpdate', voiceState('bot9', null, true), voiceState('bot9', 'v1', true));

  assert.equal(session.participants.u1.focusSeconds, 300);
  assert.equal(session.participants.u2.focusSeconds, 180);
  assert.equal(session.participants.bot9, undefined);
  assert.deepEqual(session.presentMemberIds, ['u1']);
});

test('復元: 停止中の空白は滞在に数えず基準点を取り直す', async () => {
  const seeded = seedSession({
    participants: { u1: { focusSeconds: 60, checkins: [] } },
    presentMemberIds: ['u1'],
    attendanceSettledAt: T0,
    checkinOpportunities: 0,
    checkinWindow: null,
    expGranted: false,
  });
  const h = makeHarness({ seedSessions: { 'g1:v1': seeded } });
  h.setNow(T0 + 10 * MIN);
  await h.start();
  const session = h.service.state.sessions['g1:v1'];
  assert.equal(session.participants.u1.focusSeconds, 60);
  assert.equal(session.attendanceSettledAt, T0 + 10 * MIN);
});

// ---- 一時VC入室時ダッシュボード ----

const TEMP_ROOM = {
  guildId: 'g1',
  voiceChannelId: 'v1',
  textChannelId: 't1',
  mode: 'owner',
  ownerId: 'u1',
};

function dashboardMessages(channel) {
  return channel.sent.filter(
    (message) =>
      message.payload.embeds?.[0]?.data?.title === '🍅 ポモドーロやる？',
  );
}

function liveDashboards(channel) {
  return dashboardMessages(channel).filter((message) => !message.deleted);
}

// 空室の生成部屋で起動したハーネス（復元表示と入室表示を分けるため）
async function makeDashboardHarness(opts = {}) {
  const h = makeHarness({ tempRooms: [{ ...TEMP_ROOM }], ...opts });
  h.voiceChannel.setHumans([]);
  await h.start();
  return h;
}

async function joinRoom(h, userIds = ['u1']) {
  h.voiceChannel.setHumans(userIds);
  await h.voiceMove(userIds.at(-1), null, 'v1');
}

test('ダッシュボード: 最初の入室で聞き専テキストへ表示、2人目では出ない', async () => {
  const h = await makeDashboardHarness();
  await joinRoom(h);
  const shown = liveDashboards(h.channel);
  assert.equal(shown.length, 1);
  const buttons = shown[0].payload.components.flatMap((row) =>
    row.components.map((button) => button.data),
  );
  assert.deepEqual(
    buttons.map((button) => button.custom_id),
    [
      'pomodoro-dash:start:v1:cuckoo:guild',
      'pomodoro-dash:custom:v1:cuckoo:guild',
      'pomodoro-dash:dismiss:v1:cuckoo:guild',
      'pomodoro-dash:toggle-sound:v1:cuckoo:guild',
      'pomodoro-dash:toggle-status:v1:cuckoo:guild',
    ],
  );
  assert.match(buttons[0].label, /開始（既定25\/5\/15×4）/);
  const entry = h.service.state.dashboards['g1:v1'];
  assert.equal(entry.messageId, shown[0].id);
  assert.equal(entry.textChannelId, 't1');
  assert.equal(entry.suppressed, false);
  // 状態ファイルにも保存される（再起動後の掃除・抑制用）
  const saved = JSON.parse(
    fs.readFileSync(path.join(h.dataDir, 'state.json'), 'utf8'),
  );
  assert.equal(saved.dashboards['g1:v1'].messageId, shown[0].id);

  // 2人目の入室では増えない
  await joinRoom(h, ['u1', 'u2']);
  assert.equal(dashboardMessages(h.channel).length, 1);
});

test('ダッシュボード: 聞き専テキストが無ければVCのテキストチャットへ表示', async () => {
  const h = await makeDashboardHarness({
    tempRooms: [{ ...TEMP_ROOM, textChannelId: null, mode: 'overflow', ownerId: null }],
  });
  await joinRoom(h);
  assert.equal(liveDashboards(h.voiceChannel).length, 1);
  assert.equal(h.service.state.dashboards['g1:v1'].textChannelId, 'v1');
});

test('ダッシュボード: 通常VC・temp-channels未配線では出ない', async () => {
  const normal = await makeDashboardHarness({ tempRooms: [] });
  await joinRoom(normal);
  assert.equal(dashboardMessages(normal.channel).length, 0);
  assert.deepEqual(normal.service.state.dashboards, {});

  const unwired = makeHarness();
  unwired.voiceChannel.setHumans([]);
  await unwired.start();
  await joinRoom(unwired);
  assert.equal(dashboardMessages(unwired.channel).length, 0);
});

test('ダッシュボード: セッション実行中は入室しても出ない', async () => {
  const h = await makeDashboardHarness();
  h.voiceChannel.setHumans(['u1']);
  await h.service.handleInteraction(h.interaction({ panelAction: 'start' }));
  assert.ok(h.service.state.sessions['g1:v1']);
  await joinRoom(h, ['u1', 'u2']);
  assert.equal(dashboardMessages(h.channel).length, 0);
});

test('ダッシュボード: 同時入室でも二重投稿されない', async () => {
  const h = await makeDashboardHarness();
  h.voiceChannel.setHumans(['u1', 'u2']);
  await Promise.all([
    h.voiceMove('u1', null, 'v1'),
    h.voiceMove('u2', null, 'v1'),
  ]);
  assert.equal(dashboardMessages(h.channel).length, 1);
});

test('ダッシュボード: 表示処理と開始操作が競合しても消し残らない', async () => {
  const h = await makeDashboardHarness();
  // 投稿をゲートで止めて「表示中」に開始操作を割り込ませる
  let release;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  const originalSend = h.channel.send.bind(h.channel);
  h.channel.send = async (payload) => {
    await gate;
    return originalSend(payload);
  };
  h.voiceChannel.setHumans(['u1']);
  const joinPromise = h.voiceMove('u1', null, 'v1');
  await flush();
  const startPromise = h.service.handleInteraction(
    h.interaction({ panelAction: 'start' }),
  );
  await flush();
  release();
  await Promise.all([joinPromise, startPromise]);
  assert.ok(h.service.state.sessions['g1:v1'], 'セッションは開始している');
  assert.equal(liveDashboards(h.channel).length, 0, 'ダッシュボードは削除済み');
  assert.equal(h.service.state.dashboards['g1:v1'].messageId, null);
});

test('ダッシュボード: やらないで削除＋抑制、空室でリセットして再表示', async () => {
  const h = await makeDashboardHarness();
  await joinRoom(h);
  const shown = liveDashboards(h.channel)[0];

  // VC外の人は消せない
  const outsider = h.interaction({
    dashboardAction: 'dismiss',
    userId: 'u9',
    voiceChannelId: null,
  });
  await h.service.handleInteraction(outsider);
  assert.match(outsider.replies[0].content, /VCにいるメンバーだけ/);
  assert.equal(shown.deleted, undefined);

  const dismiss = h.interaction({ dashboardAction: 'dismiss', message: shown });
  await h.service.handleInteraction(dismiss);
  assert.equal(shown.deleted, true);
  assert.match(dismiss.followUps[0].content, /空になるまで/);
  assert.equal(h.service.state.dashboards['g1:v1'].suppressed, true);

  // 抑制中は2人目が入っても出ない
  await joinRoom(h, ['u1', 'u2']);
  assert.equal(dashboardMessages(h.channel).length, 1);

  // 空になったら抑制リセット（エントリごと消える）
  h.voiceChannel.setHumans([]);
  await h.voiceMove('u1', 'v1', null);
  assert.equal(h.service.state.dashboards['g1:v1'], undefined);

  // 次の入室でまた出る
  await joinRoom(h, ['u2']);
  assert.equal(liveDashboards(h.channel).length, 1);
  assert.equal(dashboardMessages(h.channel).length, 2);
});

test('ダッシュボード: 空室で削除、部屋削除でも状態を掃除する', async () => {
  const h = await makeDashboardHarness();
  await joinRoom(h);
  const shown = liveDashboards(h.channel)[0];
  h.voiceChannel.setHumans([]);
  await h.voiceMove('u1', 'v1', null);
  assert.equal(shown.deleted, true);
  assert.equal(h.service.state.dashboards['g1:v1'], undefined);

  // 部屋自体が削除された場合
  await joinRoom(h);
  const shownAgain = liveDashboards(h.channel)[0];
  await h.service.handleDashboardChannelDelete({
    id: 'v1',
    guild: { id: 'g1' },
  });
  assert.equal(shownAgain.deleted, true);
  assert.equal(h.service.state.dashboards['g1:v1'], undefined);
});

test('ダッシュボード: 開始で削除（ダッシュボード経由・パネル経由とも）', async () => {
  const h = await makeDashboardHarness();
  await joinRoom(h);
  const shown = liveDashboards(h.channel)[0];

  // トグルは公開メッセージを更新し、状態にも残る
  const toggle = h.interaction({ dashboardAction: 'toggle-sound' });
  await h.service.handleInteraction(toggle);
  const toggleButtons = toggle.updates[0].components.flatMap((row) =>
    row.components.map((button) => button.data),
  );
  assert.match(
    toggleButtons.find((button) => button.custom_id.includes('toggle-sound'))
      .label,
    /音: なし/,
  );
  assert.equal(h.service.state.dashboards['g1:v1'].prefs.sound, 'none');

  // VC外は開始できない
  const outsider = h.interaction({
    dashboardAction: 'start',
    userId: 'u9',
    voiceChannelId: null,
  });
  await h.service.handleInteraction(outsider);
  assert.match(outsider.replies[0].content, /VCにいるメンバーだけ/);
  assert.deepEqual(h.service.state.sessions, {});

  const start = h.interaction({
    dashboardAction: 'start',
    prefs: { sound: 'none', statusMode: 'guild' },
  });
  await h.service.handleInteraction(start);
  const session = h.service.state.sessions['g1:v1'];
  assert.ok(session);
  assert.equal(session.workMinutes, 25);
  assert.equal(session.breakMinutes, 5);
  assert.equal(session.longBreakMinutes, 15);
  assert.equal(session.cycles, 4);
  assert.equal(session.sound, 'none', 'トグルが開始に反映される');
  assert.equal(shown.deleted, true, '開始でダッシュボード削除');
  assert.match(start.followUps[0].content, /開始したよ/);

  // パネル経由の開始でも消える
  const h2 = await makeDashboardHarness();
  await joinRoom(h2);
  const shown2 = liveDashboards(h2.channel)[0];
  await h2.service.handleInteraction(h2.interaction({ panelAction: 'start' }));
  assert.equal(shown2.deleted, true);
  assert.ok(h2.service.state.sessions['g1:v1']);
});

test('ダッシュボード: カスタム開始の一般ユーザー制限が効く', async () => {
  const h = await makeDashboardHarness();
  await joinRoom(h, ['u2']);
  const modal = h.interaction({
    dashboardModal: true,
    userId: 'u2',
    fields: { work: '1', break: '1', long_break: '1', cycles: '1', volume: '15' },
  });
  await h.service.handleInteraction(modal);
  assert.match(modal.followUps[0].content, /一般ユーザー/);
  assert.deepEqual(h.service.state.sessions, {});
  assert.equal(liveDashboards(h.channel).length, 1, '失敗時は残る');
});

test('ダッシュボード: 完了で再表示、手動stopでは再表示しない', async () => {
  const h = await makeDashboardHarness();
  await joinRoom(h);
  // オーナーの短時間カスタム開始（集中1分→長休憩1分→完了）
  await h.service.handleInteraction(
    h.interaction({
      dashboardModal: true,
      fields: { work: '1', break: '1', long_break: '1', cycles: '1', volume: '15' },
    }),
  );
  assert.ok(h.service.state.sessions['g1:v1']);
  assert.equal(liveDashboards(h.channel).length, 0);

  h.setNow(T0 + MIN);
  await h.fireTimer();
  assert.equal(h.service.state.sessions['g1:v1'].phase, 'long_break');
  h.setNow(T0 + 2 * MIN);
  await h.fireTimer();
  assert.deepEqual(h.service.state.sessions, {});
  assert.equal(liveDashboards(h.channel).length, 1, '完了で再表示');

  // 再表示から開始して手動stop → 再表示なし・抑制される
  await h.service.handleInteraction(
    h.interaction({ dashboardAction: 'start' }),
  );
  assert.ok(h.service.state.sessions['g1:v1']);
  await h.service.handleInteraction(h.interaction({ panelAction: 'stop' }));
  assert.deepEqual(h.service.state.sessions, {});
  assert.equal(liveDashboards(h.channel).length, 0, 'stopでは再表示しない');
  assert.equal(h.service.state.dashboards['g1:v1'].suppressed, true);

  // その後ほかの人が入っても出ない（空になるまで）
  await joinRoom(h, ['u1', 'u2']);
  assert.equal(liveDashboards(h.channel).length, 0);
});

test('ダッシュボード: 設定OFFで出ず、ON/OFF切替が即時反映される', async () => {
  const h = await makeDashboardHarness({
    seedSettings: { g1: { autoDashboard: false } },
  });
  await joinRoom(h);
  assert.equal(dashboardMessages(h.channel).length, 0, 'OFFでは出ない');

  // 非管理者は切り替えられない
  const denied = h.interaction({
    panelAction: 'config-toggle-auto',
    userId: 'u2',
  });
  await h.service.handleInteraction(denied);
  assert.match(denied.replies[0].content, /ManageGuild/);
  assert.equal(h.service.state.settings.g1.autoDashboard, false);

  // ONにすると在室中の部屋へ表示される
  const enable = h.interaction({
    panelAction: 'config-toggle-auto',
    userId: 'u3',
    manageGuild: true,
  });
  await h.service.handleInteraction(enable);
  assert.equal(h.service.state.settings.g1.autoDashboard, true);
  assert.match(enable.editReplies[0].content, /自動表示を有効/);
  assert.equal(liveDashboards(h.channel).length, 1);

  // OFFにすると表示中が削除される
  const disable = h.interaction({
    panelAction: 'config-toggle-auto',
    userId: 'u3',
    manageGuild: true,
  });
  await h.service.handleInteraction(disable);
  assert.equal(h.service.state.settings.g1.autoDashboard, false);
  assert.equal(liveDashboards(h.channel).length, 0);
  assert.equal(h.service.state.dashboards['g1:v1'].messageId, null);

  // 既定に戻すと自動表示も有効へ戻り、再表示される
  const reset = h.interaction({
    panelAction: 'config-reset',
    userId: 'u3',
    manageGuild: true,
  });
  await h.service.handleInteraction(reset);
  assert.equal(h.service.state.settings.g1.autoDashboard, true);
  assert.equal(liveDashboards(h.channel).length, 1);
});

test('ダッシュボード: 表示先へ送れない場合はVCへフォールバック、両方失敗でも落ちない', async () => {
  const h = await makeDashboardHarness();
  h.channel.send = async () => {
    throw new Error('Missing Permissions');
  };
  await joinRoom(h);
  assert.equal(liveDashboards(h.voiceChannel).length, 1);
  assert.equal(h.service.state.dashboards['g1:v1'].textChannelId, 'v1');

  const h2 = await makeDashboardHarness();
  h2.channel.send = async () => {
    throw new Error('Missing Permissions');
  };
  h2.voiceChannel.send = async () => {
    throw new Error('Missing Permissions');
  };
  await joinRoom(h2);
  assert.deepEqual(h2.service.state.dashboards, {});
});

test('ダッシュボード: 再起動復元（在室中は表示・抑制尊重・空室と残骸は掃除）', async () => {
  // 在室中・状態なし → 表示する（停止中の入室を拾う）
  const occupied = makeHarness({ tempRooms: [{ ...TEMP_ROOM }] });
  await occupied.start();
  assert.equal(liveDashboards(occupied.channel).length, 1);

  // 抑制が保存されていれば出さない
  const suppressed = makeHarness({
    tempRooms: [{ ...TEMP_ROOM }],
    seedDashboards: {
      'g1:v1': {
        guildId: 'g1',
        voiceChannelId: 'v1',
        textChannelId: 't1',
        messageId: null,
        suppressed: true,
        prefs: { sound: 'cuckoo', statusMode: 'guild' },
      },
    },
  });
  await suppressed.start();
  assert.equal(dashboardMessages(suppressed.channel).length, 0);
  assert.equal(suppressed.service.state.dashboards['g1:v1'].suppressed, true);

  // 空室なら表示中メッセージごと掃除する
  const empty = makeHarness({
    tempRooms: [{ ...TEMP_ROOM }],
    seedDashboards: {
      'g1:v1': {
        guildId: 'g1',
        voiceChannelId: 'v1',
        textChannelId: 't1',
        messageId: 'm-old',
        suppressed: false,
        prefs: { sound: 'cuckoo', statusMode: 'guild' },
      },
    },
  });
  const oldMessage = new FakeMessage(empty.channel, { content: 'old' });
  oldMessage.id = 'm-old';
  empty.channel.messageMap.set('m-old', oldMessage);
  empty.channel.sent.push(oldMessage);
  empty.voiceChannel.setHumans([]);
  await empty.start();
  assert.equal(oldMessage.deleted, true);
  assert.deepEqual(empty.service.state.dashboards, {});

  // 表示中のはずのメッセージが消えていたら出し直す
  const stale = makeHarness({
    tempRooms: [{ ...TEMP_ROOM }],
    seedDashboards: {
      'g1:v1': {
        guildId: 'g1',
        voiceChannelId: 'v1',
        textChannelId: 't1',
        messageId: 'm-gone',
        suppressed: false,
        prefs: { sound: 'none', statusMode: 'off' },
      },
    },
  });
  await stale.start();
  assert.equal(liveDashboards(stale.channel).length, 1);
  assert.notEqual(stale.service.state.dashboards['g1:v1'].messageId, 'm-gone');
  assert.equal(
    stale.service.state.dashboards['g1:v1'].prefs.sound,
    'none',
    'トグル状態を引き継ぐ',
  );

  // 生成部屋でなくなったエントリは掃除する
  const orphan = makeHarness({
    tempRooms: [],
    seedDashboards: {
      'g1:v1': {
        guildId: 'g1',
        voiceChannelId: 'v1',
        textChannelId: 't1',
        messageId: 'm-orphan',
        suppressed: false,
        prefs: { sound: 'cuckoo', statusMode: 'guild' },
      },
    },
  });
  const orphanMessage = new FakeMessage(orphan.channel, { content: 'old' });
  orphanMessage.id = 'm-orphan';
  orphan.channel.messageMap.set('m-orphan', orphanMessage);
  orphan.channel.sent.push(orphanMessage);
  await orphan.start();
  assert.equal(orphanMessage.deleted, true);
  assert.deepEqual(orphan.service.state.dashboards, {});
});

test('ダッシュボード: 再起動時にセッション実行中なら表示中を消す', async () => {
  const h = makeHarness({
    tempRooms: [{ ...TEMP_ROOM }],
    seedSessions: { 'g1:v1': seedSession() },
    seedDashboards: {
      'g1:v1': {
        guildId: 'g1',
        voiceChannelId: 'v1',
        textChannelId: 't1',
        messageId: 'm-dash',
        suppressed: false,
        prefs: { sound: 'cuckoo', statusMode: 'guild' },
      },
    },
  });
  const dashMessage = new FakeMessage(h.channel, { content: 'dash' });
  dashMessage.id = 'm-dash';
  h.channel.messageMap.set('m-dash', dashMessage);
  h.channel.sent.push(dashMessage);
  await h.start();
  assert.ok(h.service.state.sessions['g1:v1'], 'セッションは復元される');
  assert.equal(dashMessage.deleted, true);
  assert.equal(h.service.state.dashboards['g1:v1'].messageId, null);
});

test('ダッシュボード: 同時操作で先に消えていても開始操作は壊れない', async () => {
  const h = await makeDashboardHarness();
  await joinRoom(h);
  const start = h.interaction({ dashboardAction: 'start' });
  start.deferUpdate = async () => {
    throw new Error('Unknown Message');
  };
  await h.service.handleInteraction(start);
  assert.ok(h.service.state.sessions['g1:v1']);
  assert.match(start.editReplies[0].content, /開始したよ/);
  assert.equal(liveDashboards(h.channel).length, 0);
});
