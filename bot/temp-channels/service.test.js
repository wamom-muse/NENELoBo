import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { ChannelType, PermissionFlagsBits } from 'discord.js';
import { createTempChannelsService } from './service.js';
import { createIdentityService } from '../identity/service.js';

const P = PermissionFlagsBits;
let channelSeq = 1000;
let messageSeq = 5000;

class FakeMessage {
  constructor(channel, payload) {
    this.id = String(messageSeq++);
    this.channel = channel;
    this.content = payload.content ?? '';
    this.embeds = payload.embeds ?? [];
    this.components = payload.components ?? [];
    this.files = payload.files ?? [];
    this.author = { id: 'bot', username: 'NENELoBo', tag: 'NENELoBo#0001', bot: true };
    this.createdTimestamp = Date.now();
    this.attachments = new Map();
  }
  async pin() {}
}

class FakeChannel {
  constructor(guild, { id, name, type, parentId = null, userLimit = 0, overwrites = [] }) {
    this.guild = guild;
    this.id = id ?? String(channelSeq++);
    this.name = name;
    this.type = type;
    this.parentId = parentId;
    this.userLimit = userLimit;
    this.bitrate = 64000;
    this.members = new Map();
    this.sent = [];
    this.deleted = false;
    this.overwriteEdits = [];
    this.overwriteSets = [];
    const toEntry = (o) => ({
      id: o.id,
      type: o.type,
      allow: { bitfield: (o.allow ?? []).reduce((bits, f) => bits | BigInt(f), 0n) },
      deny: { bitfield: (o.deny ?? []).reduce((bits, f) => bits | BigInt(f), 0n) },
    });
    this.permissionOverwrites = {
      cache: new Map(overwrites.map((o) => [o.id, toEntry(o)])),
      edit: async (targetId, options) => {
        this.overwriteEdits.push({ targetId, options });
      },
      delete: async (targetId) => {
        this.overwriteEdits.push({ targetId, options: null });
        this.permissionOverwrites.cache.delete(targetId);
      },
      set: async (list) => {
        this.overwriteSets.push(list);
        this.permissionOverwrites.cache = new Map(list.map((o) => [o.id, toEntry(o)]));
      },
    };
    const channel = this;
    this.messages = {
      fetch: async (arg) => {
        if (typeof arg === 'string') {
          const message = channel.sent.find((m) => m.id === arg);
          if (!message) throw new Error('Unknown Message');
          return message;
        }
        const sorted = [...channel.sent].reverse();
        const filtered = arg?.before
          ? sorted.filter((m) => m.id < arg.before)
          : sorted;
        return new Map(filtered.slice(0, arg?.limit ?? 50).map((m) => [m.id, m]));
      },
    };
  }
  get parent() {
    return this.parentId ? this.guild.channels.cache.get(this.parentId) : null;
  }
  async send(payload) {
    const message = new FakeMessage(this, typeof payload === 'string' ? { content: payload } : payload);
    this.sent.push(message);
    return message;
  }
  async delete() {
    this.deleted = true;
    this.guild.channels.cache.delete(this.id);
  }
  async setName(name) {
    this.name = name;
    return this;
  }
  async setUserLimit(number) {
    this.userLimit = number;
    return this;
  }
  async setBitrate(bitrate) {
    this.bitrate = bitrate;
    return this;
  }
}

class FakeMember {
  constructor(guild, { id, username, displayName, admin = false, roles = [], bot = false }) {
    this.guild = guild;
    this.id = id;
    this.displayName = displayName ?? username;
    this.user = { id, username, tag: `${username}#0001`, bot };
    this.roles = { cache: new Map(roles.map((roleId) => [roleId, { id: roleId }])) };
    this.permissions = {
      has: (flag) => admin && (flag === P.Administrator || flag === P.ManageChannels),
    };
    const member = this;
    this.voice = {
      channelId: null,
      setChannel: async (channel) => {
        if (member.voice.channelId) {
          guild.channels.cache.get(member.voice.channelId)?.members.delete(member.id);
        }
        member.voice.channelId = channel?.id ?? null;
        if (channel) channel.members.set(member.id, member);
      },
    };
    this.dmSent = [];
  }
  async send(payload) {
    this.dmSent.push(payload);
    return payload;
  }
}

function makeWorld(ttsLink = null, extraDeps = {}) {
  const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'temp-channels-test-'));
  const guild = {
    id: 'guild1',
    roles: { everyone: { id: 'everyone' } },
    members: { me: null },
    channels: null,
  };
  const cache = new Map();
  guild.channels = {
    cache,
    create: async (options) => {
      const channel = new FakeChannel(guild, {
        name: options.name,
        type: options.type,
        parentId: options.parent ?? null,
        userLimit: options.userLimit ?? 0,
        overwrites: options.permissionOverwrites ?? [],
      });
      if (options.bitrate) channel.bitrate = options.bitrate;
      channel.createOptions = options;
      cache.set(channel.id, channel);
      return channel;
    },
    fetch: async (id) => {
      const channel = cache.get(id);
      if (!channel) throw new Error('Unknown Channel');
      return channel;
    },
  };
  const bot = new FakeMember(guild, { id: 'bot', username: 'NENELoBo', admin: true, bot: true });
  guild.members.me = bot;

  const addChannel = (name, type, parentId = null, overwrites = []) => {
    const channel = new FakeChannel(guild, { name, type, parentId, overwrites });
    cache.set(channel.id, channel);
    return channel;
  };
  const category = addChannel('カテゴリ', ChannelType.GuildCategory);
  const panelChannel = addChannel('相談受付', ChannelType.GuildText, category.id);
  const logChannel = addChannel('チケット記録', ChannelType.GuildText, category.id);
  const trigger = addChannel('VC1', ChannelType.GuildVoice, category.id, [
    { id: 'everyone', type: 0, allow: [P.Connect], deny: [P.ViewChannel, P.Speak] },
    { id: 'verified-role', type: 0, allow: [P.ViewChannel, P.Speak], deny: [] },
  ]);

  const admin = new FakeMember(guild, { id: 'admin', username: 'admin', admin: true });
  const staff = new FakeMember(guild, { id: 'staff', username: 'staff', roles: ['staff-role'] });
  const user1 = new FakeMember(guild, { id: 'user1', username: 'wamom', displayName: 'わも' });
  const user2 = new FakeMember(guild, { id: 'user2', username: 'guest', displayName: 'ゲスト' });
  const members = { admin, staff, user1, user2 };

  const client = new EventEmitter();
  client.isReady = () => false;
  client.guilds = { cache: new Map([[guild.id, guild]]) };
  client.users = {
    fetch: async (id) => {
      const member = Object.values(members).find((m) => m.id === id);
      return {
        id,
        send: async (payload) => {
          if (member) member.dmSent.push(payload);
        },
      };
    },
  };

  const service = createTempChannelsService(
    client,
    {
      dataDir,
      guildIds: [],
      token: 't',
      clientId: '111',
      emptyGraceSeconds: 0,
    },
    {
      registerGuildCommands: async () => {},
      emptyGraceMs: 0,
      ...(ttsLink ? { ttsLink } : {}),
      ...extraDeps,
    },
  );
  service.store.load();

  return { dataDir, guild, category, panelChannel, logChannel, trigger, members, client, service };
}

function fakeInteraction(world, { member, channel, commandName, subcommand, options = {}, button = null }) {
  const interaction = {
    guild: world.guild,
    guildId: world.guild.id,
    channel,
    channelId: channel?.id,
    member,
    user: member.user,
    commandName,
    customId: button,
    deferred: false,
    replied: false,
    replies: [],
    modal: null,
    options: {
      getSubcommand: () => subcommand,
      getChannel: (name) => options[name] ?? null,
      getRole: (name) => options[name] ?? null,
      getString: (name) => options[name] ?? null,
      getInteger: (name) => options[name] ?? null,
      getBoolean: (name) => options[name] ?? null,
      getUser: (name) => options[name]?.user ?? options[name] ?? null,
    },
    isButton: () => Boolean(button),
    isModalSubmit: () => false,
    isChatInputCommand: () => Boolean(commandName),
    isRepliable: () => true,
    reply: async (payload) => {
      interaction.replied = true;
      interaction.replies.push(payload);
      return payload;
    },
    deferReply: async () => {
      interaction.deferred = true;
    },
    editReply: async (payload) => {
      interaction.replies.push(payload);
      return payload;
    },
    update: async (payload) => {
      interaction.replies.push(payload);
      return payload;
    },
    showModal: async (modal) => {
      interaction.modal = modal;
    },
  };
  return interaction;
}

function overwriteFor(channel, id) {
  const entry = channel.permissionOverwrites.cache.get(id);
  if (!entry) return null;
  return {
    allow: entry.allow.bitfield,
    deny: entry.deny.bitfield,
    allows: (flag) => (entry.allow.bitfield & flag) === flag,
    denies: (flag) => (entry.deny.bitfield & flag) === flag,
  };
}

async function setupTempVoice(world, options) {
  const interaction = fakeInteraction(world, {
    member: world.members.admin,
    channel: world.panelChannel,
    commandName: 'temp-voice',
    subcommand: 'setup',
    options: { channel: world.trigger, ...options },
  });
  await world.service.handleInteraction(interaction);
  return interaction;
}

async function joinVoice(world, member, channel) {
  const oldChannelId = member.voice.channelId;
  if (oldChannelId) {
    world.guild.channels.cache.get(oldChannelId)?.members.delete(member.id);
  }
  member.voice.channelId = channel.id;
  channel.members.set(member.id, member);
  await world.service.handleVoiceStateUpdate(
    { guild: world.guild, member, channelId: oldChannelId },
    { guild: world.guild, member, channelId: channel.id },
  );
}

async function leaveVoice(world, member) {
  const oldChannelId = member.voice.channelId;
  world.guild.channels.cache.get(oldChannelId)?.members.delete(member.id);
  member.voice.channelId = null;
  await world.service.handleVoiceStateUpdate(
    { guild: world.guild, member, channelId: oldChannelId },
    { guild: world.guild, member, channelId: null },
  );
}

test('他機能のコマンドは無視する（サブコマンドなしでも例外・返信しない）', async () => {
  const world = makeWorld();
  const { service, members, panelChannel } = world;
  try {
    // /pomodoro のようなサブコマンドなしコマンドでは、discord.js の
    // getSubcommand()（引数なし＝必須）が例外を投げる。再現する。
    const pomodoro = fakeInteraction(world, {
      member: members.user1,
      channel: panelChannel,
      commandName: 'pomodoro',
    });
    pomodoro.options.getSubcommand = (required = true) => {
      if (required) {
        const err = new Error('No subcommand');
        err.code = 'CommandInteractionOptionNoSubcommand';
        throw err;
      }
      return null;
    };
    await service.handleInteraction(pomodoro);
    assert.equal(pomodoro.replied, false);
    assert.equal(pomodoro.replies.length, 0);

    // サブコマンド持ちの他機能コマンドも同様に素通りさせる
    const level = fakeInteraction(world, {
      member: members.user1,
      channel: panelChannel,
      commandName: 'level',
      subcommand: 'rank',
    });
    await service.handleInteraction(level);
    assert.equal(level.replied, false);
    assert.equal(level.replies.length, 0);
  } finally {
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('チケット: パネル投稿→作成（重複防止）→担当→クローズで記録が残る', async () => {
  const world = makeWorld();
  const { service, members, panelChannel, logChannel, category } = world;
  try {
    // 非管理者はパネルを投稿できない
    const denied = fakeInteraction(world, {
      member: members.user1,
      channel: panelChannel,
      commandName: 'ticket',
      subcommand: 'panel',
    });
    await service.handleInteraction(denied);
    assert.match(denied.replies[0].content, /管理者/);
    assert.equal(panelChannel.sent.length, 0);

    const panelInteraction = fakeInteraction(world, {
      member: members.admin,
      channel: panelChannel,
      commandName: 'ticket',
      subcommand: 'panel',
      options: {
        category,
        staff_role: { id: 'staff-role' },
        log_channel: logChannel,
      },
    });
    await service.handleInteraction(panelInteraction);
    assert.equal(panelChannel.sent.length, 1);
    const panelMessage = panelChannel.sent[0];
    const embed = panelMessage.embeds[0].toJSON();
    assert.equal(embed.title, 'あなたと管理者のみが見れるチャットを作成します。');
    const button = panelMessage.components[0].toJSON().components[0];
    assert.equal(button.label, '相談チャットの作成');
    assert.match(button.custom_id, /^ticket:create:/);

    // ボタンでチケット作成
    const create = fakeInteraction(world, {
      member: members.user1,
      channel: panelChannel,
      button: button.custom_id,
    });
    await service.handleInteraction(create);
    const ticketEntries = Object.entries(service.state.tickets);
    assert.equal(ticketEntries.length, 1);
    const [ticketChannelId, ticket] = ticketEntries[0];
    assert.equal(ticket.number, 1);
    const ticketChannel = world.guild.channels.cache.get(ticketChannelId);
    assert.equal(ticketChannel.name, 'ticket-wamom-0001');
    const overwrites = ticketChannel.createOptions.permissionOverwrites;
    const everyone = overwrites.find((o) => o.id === 'everyone');
    assert.ok(everyone.deny.includes(P.ViewChannel), '@everyone は見られない');
    assert.ok(overwrites.some((o) => o.id === 'user1'));
    assert.ok(overwrites.some((o) => o.id === 'staff-role'));
    assert.ok(ticketChannel.sent.length >= 1, '案内が投稿される');

    // 連打しても2つ目は作られない
    const again = fakeInteraction(world, {
      member: members.user1,
      channel: panelChannel,
      button: button.custom_id,
    });
    await service.handleInteraction(again);
    assert.equal(Object.keys(service.state.tickets).length, 1);
    assert.match(again.replies[0].content, /すでに開いている/);

    // 担当ロールが claim できる
    const claim = fakeInteraction(world, {
      member: members.staff,
      channel: ticketChannel,
      button: `ticket:claim:${ticketChannelId}`,
    });
    await service.handleInteraction(claim);
    assert.equal(service.state.tickets[ticketChannelId].claimedBy, 'staff');

    // 相談内容を書いてから作成者がクローズ
    await ticketChannel.send('相談内容です');
    const close = fakeInteraction(world, {
      member: members.user1,
      channel: ticketChannel,
      commandName: 'ticket',
      subcommand: 'close',
      options: { reason: '解決しました' },
    });
    await service.handleInteraction(close);
    assert.equal(ticketChannel.deleted, true);
    assert.equal(Object.keys(service.state.tickets).length, 0);
    assert.equal(logChannel.sent.length, 1, '記録がログチャンネルへ送られる');
    assert.equal(logChannel.sent[0].files.length, 1);
    assert.equal(members.user1.dmSent.length, 1, '作成者へも記録がDMされる');
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('一時VC ownerモード: 入口→個人部屋＋聞き専、所有権移譲、空で削除', async () => {
  const world = makeWorld();
  const { service, members, trigger } = world;
  try {
    const setup = fakeInteraction(world, {
      member: members.admin,
      channel: world.panelChannel,
      commandName: 'temp-voice',
      subcommand: 'setup',
      options: { channel: trigger, mode: 'owner' },
    });
    await service.handleInteraction(setup);
    assert.equal(service.state.voiceSetups[trigger.id].mode, 'owner');

    await joinVoice(world, members.user1, trigger);
    const rooms = Object.entries(service.state.tempVoices);
    assert.equal(rooms.length, 1);
    const [roomId, record] = rooms[0];
    const room = world.guild.channels.cache.get(roomId);
    assert.equal(room.name, 'わもの部屋');
    assert.equal(members.user1.voice.channelId, roomId, '部屋へ移動している');
    assert.ok(record.textChannelId, '聞き専テキストがセットで作られる');
    const text = world.guild.channels.cache.get(record.textChannelId);
    assert.equal(text.name, 'わもの部屋-chat');
    const textOverwrites = text.createOptions.permissionOverwrites;
    assert.ok(
      textOverwrites.find((o) => o.id === 'everyone').deny.includes(P.ViewChannel),
      '聞き専は既定で参加者だけ',
    );
    assert.ok(textOverwrites.some((o) => o.id === 'user1'));

    // ゲストが部屋に入ると聞き専が見られるようになる
    await joinVoice(world, members.user2, room);
    assert.ok(
      text.overwriteEdits.some(
        (edit) => edit.targetId === 'user2' && edit.options?.ViewChannel === true,
      ),
    );

    // 所有者が抜けたら残った人に所有権が移る
    await leaveVoice(world, members.user1);
    assert.equal(service.state.tempVoices[roomId].ownerId, 'user2');
    assert.equal(room.deleted, false);

    // 全員抜けたら部屋も聞き専も消える
    await leaveVoice(world, members.user2);
    assert.equal(room.deleted, true);
    assert.equal(text.deleted, true);
    assert.equal(Object.keys(service.state.tempVoices).length, 0);
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('一時VC overflowモード: VC1が埋まるとVC2、埋まるとVC3、空くと整理', async () => {
  const world = makeWorld();
  const { service, members, trigger } = world;
  try {
    const setup = fakeInteraction(world, {
      member: members.admin,
      channel: world.panelChannel,
      commandName: 'temp-voice',
      subcommand: 'setup',
      options: { channel: trigger, mode: 'overflow' },
    });
    await service.handleInteraction(setup);
    const setupRecord = service.state.voiceSetups[trigger.id];
    assert.ok(setupRecord.baseTextChannelId, '入口VCにも聞き専が付く');
    assert.equal(Object.keys(service.state.tempVoices).length, 0, '誰もいなければ増設なし');

    // VC1に人が入る -> 空きのVC2が用意される
    await joinVoice(world, members.user1, trigger);
    let clones = Object.entries(service.state.tempVoices);
    assert.equal(clones.length, 1);
    const vc2 = world.guild.channels.cache.get(clones[0][0]);
    assert.equal(vc2.name, 'VC2');
    assert.ok(clones[0][1].textChannelId, 'VC2にも聞き専が付く');

    // VC2にも人が入る -> VC3が用意される
    await joinVoice(world, members.user2, vc2);
    clones = Object.entries(service.state.tempVoices);
    assert.equal(clones.length, 2);
    const vc3Entry = clones.find(([, record]) => record.number === 3);
    const vc3 = world.guild.channels.cache.get(vc3Entry[0]);
    assert.equal(vc3.name, 'VC3');

    // VC1が空く -> 入口自体が空きになるのでVC3は整理される
    await leaveVoice(world, members.user1);
    assert.equal(vc3.deleted, true);
    assert.equal(vc2.deleted, false);
    assert.equal(Object.keys(service.state.tempVoices).length, 1);

    // 全員いなくなる -> 増設分は全部消える
    await leaveVoice(world, members.user2);
    assert.equal(vc2.deleted, true);
    assert.equal(Object.keys(service.state.tempVoices).length, 0);
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('一時VC owner操作: rename/lock/limit/owner と権限チェック', async () => {
  const world = makeWorld();
  const { service, members, trigger } = world;
  try {
    await service.handleInteraction(
      fakeInteraction(world, {
        member: members.admin,
        channel: world.panelChannel,
        commandName: 'temp-voice',
        subcommand: 'setup',
        options: { channel: trigger, mode: 'owner' },
      }),
    );
    await joinVoice(world, members.user1, trigger);
    const [roomId] = Object.keys(service.state.tempVoices);
    const room = world.guild.channels.cache.get(roomId);
    await joinVoice(world, members.user2, room);

    // 所有者以外は操作できない
    const denied = fakeInteraction(world, {
      member: members.user2,
      channel: world.panelChannel,
      commandName: 'temp-voice',
      subcommand: 'lock',
    });
    await service.handleInteraction(denied);
    assert.match(denied.replies[0].content, /所有者/);
    assert.equal(service.state.tempVoices[roomId].locked, false);

    const rename = fakeInteraction(world, {
      member: members.user1,
      channel: world.panelChannel,
      commandName: 'temp-voice',
      subcommand: 'rename',
      options: { name: 'プロセカ部屋' },
    });
    await service.handleInteraction(rename);
    assert.equal(room.name, 'プロセカ部屋');

    const lock = fakeInteraction(world, {
      member: members.user1,
      channel: world.panelChannel,
      commandName: 'temp-voice',
      subcommand: 'lock',
    });
    await service.handleInteraction(lock);
    assert.equal(service.state.tempVoices[roomId].locked, true);
    // 鍵付きでは引き継いだ認証済みロールの接続も塞がれ、参加者は入れる
    assert.ok(overwriteFor(room, 'verified-role').denies(P.Connect));
    assert.ok(overwriteFor(room, 'everyone').denies(P.Connect));
    assert.ok(overwriteFor(room, 'user1').allows(P.Connect));

    const limit = fakeInteraction(world, {
      member: members.user1,
      channel: world.panelChannel,
      commandName: 'temp-voice',
      subcommand: 'limit',
      options: { number: 5 },
    });
    await service.handleInteraction(limit);
    assert.equal(room.userLimit, 5);

    const transfer = fakeInteraction(world, {
      member: members.user1,
      channel: world.panelChannel,
      commandName: 'temp-voice',
      subcommand: 'owner',
      options: { user: members.user2 },
    });
    await service.handleInteraction(transfer);
    assert.equal(service.state.tempVoices[roomId].ownerId, 'user2');
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('一時VC access既定: 入口VCの権限を引き継ぎ認証済みロールが入れる', async () => {
  const world = makeWorld();
  const { service, members, trigger } = world;
  try {
    await setupTempVoice(world, { mode: 'owner', text_visibility: 'everyone' });
    await joinVoice(world, members.user1, trigger);
    const [roomId, record] = Object.entries(service.state.tempVoices)[0];
    const room = world.guild.channels.cache.get(roomId);
    // 入口VCの上書き（everyoneは見えない・認証済みは見えて話せる）を引き継ぐ
    assert.ok(overwriteFor(room, 'everyone').denies(P.ViewChannel));
    assert.ok(overwriteFor(room, 'verified-role').allows(P.ViewChannel));
    assert.ok(overwriteFor(room, 'verified-role').allows(P.Speak));
    // 所有者は接続も発言もできる
    assert.ok(overwriteFor(room, 'user1').allows(P.Connect));
    assert.ok(overwriteFor(room, 'user1').allows(P.Speak));
    // 聞き専（VCに入れる人全員）も認証済みだけが見て書ける
    const text = world.guild.channels.cache.get(record.textChannelId);
    assert.ok(overwriteFor(text, 'everyone').denies(P.ViewChannel));
    assert.ok(overwriteFor(text, 'verified-role').allows(P.SendMessages));
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('一時VC access指定: allowed_role/staff_role/bitrateと鍵の付け外し', async () => {
  const world = makeWorld();
  const { service, members, trigger } = world;
  try {
    // allowed_role 無しの access=role は弾かれる
    const rejected = await setupTempVoice(world, { mode: 'owner', access: 'role' });
    assert.match(rejected.replies[0].content, /allowed_role/);
    assert.equal(service.state.voiceSetups[trigger.id], undefined);

    await setupTempVoice(world, {
      mode: 'owner',
      access: 'role',
      allowed_role: { id: 'verified-role' },
      staff_role: { id: 'staff-role' },
      bitrate: 96,
    });
    await joinVoice(world, members.user1, trigger);
    const [roomId] = Object.entries(service.state.tempVoices)[0];
    const room = world.guild.channels.cache.get(roomId);
    assert.equal(room.bitrate, 96000);
    assert.ok(overwriteFor(room, 'everyone').denies(P.ViewChannel));
    assert.ok(overwriteFor(room, 'everyone').denies(P.Connect));
    assert.ok(overwriteFor(room, 'verified-role').allows(P.Connect));
    assert.ok(overwriteFor(room, 'staff-role').allows(P.Connect));

    // 担当ロールは所有者でなくても操作できる。鍵で許可ロールも塞がれる
    await joinVoice(world, members.staff, room);
    const lock = fakeInteraction(world, {
      member: members.staff,
      channel: world.panelChannel,
      commandName: 'temp-voice',
      subcommand: 'lock',
    });
    await service.handleInteraction(lock);
    assert.ok(overwriteFor(room, 'verified-role').denies(P.Connect));
    assert.ok(overwriteFor(room, 'staff-role').allows(P.Connect));
    assert.ok(overwriteFor(room, 'user1').allows(P.Connect));

    // 鍵を外すと access 設定どおりに戻る
    const unlock = fakeInteraction(world, {
      member: members.staff,
      channel: world.panelChannel,
      commandName: 'temp-voice',
      subcommand: 'unlock',
    });
    await service.handleInteraction(unlock);
    assert.ok(overwriteFor(room, 'verified-role').allows(P.Connect));
    assert.ok(!overwriteFor(room, 'verified-role').denies(P.Connect));
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('一時VC access修理: 旧記録の部屋は起動時整合で入口VCの権限を引き継ぐ', async () => {
  const world = makeWorld();
  const { service, members, trigger } = world;
  try {
    await setupTempVoice(world, { mode: 'overflow' });
    await joinVoice(world, members.user1, trigger);
    const [cloneId, record] = Object.entries(service.state.tempVoices)[0];
    const clone = world.guild.channels.cache.get(cloneId);
    assert.ok(overwriteFor(clone, 'verified-role').allows(P.ViewChannel));

    // access 導入前の状態（Botだけの上書き・版数なし）を再現する
    delete service.state.voiceSetups[trigger.id].accessVersion;
    delete record.accessVersion;
    clone.permissionOverwrites.cache = new Map([
      [
        'bot',
        {
          id: 'bot',
          type: 1,
          allow: { bitfield: P.ViewChannel },
          deny: { bitfield: 0n },
        },
      ],
    ]);
    await service.reconcileGuild(world.guild);
    assert.ok(overwriteFor(clone, 'verified-role').allows(P.ViewChannel));
    assert.ok(overwriteFor(clone, 'everyone').denies(P.ViewChannel));
    assert.equal(record.accessVersion, 1);
    assert.equal(service.state.voiceSetups[trigger.id].accessVersion, 1);
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});


function fakeTtsLink(botUserIds = []) {
  const calls = [];
  return {
    enabled: true,
    botUserIds,
    calls,
    async notifyStart(guildId, voiceChannelId, textChannelId) {
      calls.push(['start', guildId, voiceChannelId, textChannelId]);
      return { ok: true, status: 'started' };
    },
    async notifyStop(guildId, voiceChannelId) {
      calls.push(['stop', guildId, voiceChannelId]);
      return { ok: true, status: 'stopped' };
    },
  };
}

test('TTS連携 overflow: VC1参加でvc1-chat、VC2参加でvc2-chat、退出で停止', async () => {
  const ttsLink = fakeTtsLink(['tts-parent', 'tts-child']);
  const world = makeWorld(ttsLink);
  const { service, members, trigger } = world;
  try {
    await setupTempVoice(world, { mode: 'overflow' });
    const setup = service.state.voiceSetups[trigger.id];
    assert.ok(setup.baseTextChannelId);

    await joinVoice(world, members.user1, trigger);
    assert.deepEqual(ttsLink.calls, [
      ['start', 'guild1', trigger.id, setup.baseTextChannelId],
    ]);

    // 空きのVC2が用意されるが、人が入るまでは開始通知しない
    const [cloneId, record] = Object.entries(service.state.tempVoices)[0];
    const clone = world.guild.channels.cache.get(cloneId);
    assert.equal(ttsLink.calls.length, 1);
    // TTS親＋子はVCへ接続・発言でき、聞き専テキストも読める
    assert.ok(overwriteFor(clone, 'tts-child').allows(P.Connect));
    assert.ok(overwriteFor(clone, 'tts-child').allows(P.Speak));
    const cloneText = world.guild.channels.cache.get(record.textChannelId);
    assert.ok(overwriteFor(cloneText, 'tts-parent').allows(P.ViewChannel));

    await joinVoice(world, members.user2, clone);
    assert.deepEqual(ttsLink.calls.at(-1), [
      'start',
      'guild1',
      cloneId,
      record.textChannelId,
    ]);

    await leaveVoice(world, members.user2);
    assert.ok(
      ttsLink.calls.some((call) => call[0] === 'stop' && call[2] === cloneId),
    );

    await leaveVoice(world, members.user1);
    assert.ok(
      ttsLink.calls.some(
        (call) => call[0] === 'stop' && call[2] === trigger.id,
      ),
    );
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('TTS連携 owner: 個人部屋へ移動したら開始、全員抜けたら停止', async () => {
  const ttsLink = fakeTtsLink();
  const world = makeWorld(ttsLink);
  const { service, members, trigger } = world;
  try {
    await setupTempVoice(world, { mode: 'owner' });
    await joinVoice(world, members.user1, trigger);
    const [roomId, record] = Object.entries(service.state.tempVoices)[0];
    assert.deepEqual(ttsLink.calls, [
      ['start', 'guild1', roomId, record.textChannelId],
    ]);
    await leaveVoice(world, members.user1);
    assert.ok(
      ttsLink.calls.some((call) => call[0] === 'stop' && call[2] === roomId),
    );
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('TTS連携: 聞き専なし・Bot参加では開始通知しない', async () => {
  const ttsLink = fakeTtsLink();
  const world = makeWorld(ttsLink);
  const { service, members, trigger } = world;
  try {
    await setupTempVoice(world, { mode: 'overflow', paired_text: false });
    await joinVoice(world, members.user1, trigger);
    assert.deepEqual(ttsLink.calls, []);
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('TTS連携: /child addで増えた子が既存部屋の上書きへ自動追随する', async () => {
  const calls = [];
  let ids = ['tts-parent'];
  let changed = false;
  const ttsLink = {
    enabled: true,
    get botUserIds() {
      return [...ids];
    },
    calls,
    async refreshBotUserIds() {
      const wasChanged = changed;
      changed = false;
      return { ids: [...ids], changed: wasChanged, ok: true };
    },
    async notifyStart(guildId, voiceChannelId, textChannelId) {
      calls.push(['start', guildId, voiceChannelId, textChannelId]);
      return { ok: true, status: 'started' };
    },
    async notifyStop(guildId, voiceChannelId) {
      calls.push(['stop', guildId, voiceChannelId]);
      return { ok: true, status: 'stopped' };
    },
  };
  const world = makeWorld(ttsLink);
  const { service, members, trigger } = world;
  try {
    await setupTempVoice(world, { mode: 'overflow' });
    await joinVoice(world, members.user1, trigger);
    const [cloneId, record] = Object.entries(service.state.tempVoices)[0];
    const clone = world.guild.channels.cache.get(cloneId);
    assert.ok(overwriteFor(clone, 'tts-parent').allows(P.Connect));
    assert.equal(overwriteFor(clone, 'tts-child2'), null);

    // /child add で子が増えた想定。NENELoBo側の設定変更・再起動なしで、
    // 次の参加（開始通知の前）に既存部屋の上書きへ反映される
    ids = ['tts-parent', 'tts-child2'];
    changed = true;
    await joinVoice(world, members.user2, clone);
    await new Promise((resolve) => setTimeout(resolve, 0));

    assert.ok(overwriteFor(clone, 'tts-child2').allows(P.Connect));
    assert.ok(overwriteFor(clone, 'tts-child2').allows(P.Speak));
    const cloneText = world.guild.channels.cache.get(record.textChannelId);
    assert.ok(overwriteFor(cloneText, 'tts-child2').allows(P.ViewChannel));
    // 入口VC自体にも新しい子の接続許可が足される
    assert.ok(
      trigger.overwriteEdits.some(
        (edit) => edit.targetId === 'tts-child2' && edit.options?.Connect === true,
      ),
    );
    assert.deepEqual(calls.at(-1), ['start', 'guild1', cloneId, record.textChannelId]);
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('部屋照会口: getTempVoiceRoom/listTempVoiceRoomsは生成部屋だけ返す', async () => {
  const world = makeWorld();
  const { service, members, trigger } = world;
  try {
    await setupTempVoice(world, { mode: 'owner' });
    // 入口VC自体は生成部屋ではない
    assert.equal(service.getTempVoiceRoom(world.guild.id, trigger.id), null);
    assert.deepEqual(service.listTempVoiceRooms(world.guild.id), []);

    await joinVoice(world, members.user1, trigger);
    const [roomId, record] = Object.entries(service.state.tempVoices)[0];
    const room = service.getTempVoiceRoom(world.guild.id, roomId);
    assert.deepEqual(room, {
      guildId: world.guild.id,
      voiceChannelId: roomId,
      textChannelId: record.textChannelId,
      mode: 'owner',
      ownerId: 'user1',
    });
    assert.deepEqual(service.listTempVoiceRooms(world.guild.id), [room]);
    // 別ギルド・不明チャンネルは null / 空
    assert.equal(service.getTempVoiceRoom('other-guild', roomId), null);
    assert.equal(service.getTempVoiceRoom(world.guild.id, 'nope'), null);
    assert.deepEqual(service.listTempVoiceRooms('other-guild'), []);
    // 戻り値はコピー（書き換えても内部レコードに影響しない）
    room.textChannelId = 'tampered';
    assert.equal(
      service.getTempVoiceRoom(world.guild.id, roomId).textChannelId,
      record.textChannelId,
    );
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
  }
});

test('一時VC アカウント統合: サブ垢入室でメイン垢も聞き専・所有者扱い、1人1部屋', async () => {
  const identityDir = fs.mkdtempSync(path.join(os.tmpdir(), 'identity-test-'));
  const identityClient = new EventEmitter();
  identityClient.isReady = () => false;
  identityClient.guilds = { cache: new Map() };
  const identity = createIdentityService(
    identityClient,
    { dataDir: identityDir, guildIds: [], token: 't', clientId: '111' },
    { registerGuildCommands: async () => {} },
  );
  identity.store.load();
  // user1 = メイン、user2 = サブ
  const started = identity.startLink('user1');
  assert.equal(identity.confirmLink('user2', started.code).ok, true);

  const world = makeWorld(null, { identity });
  const { service, members, trigger } = world;
  try {
    await setupTempVoice(world, { mode: 'owner' });

    // サブ垢で入口に入ると部屋ができ、所有者は代表（メイン）で記録される
    await joinVoice(world, members.user2, trigger);
    const rooms = Object.entries(service.state.tempVoices);
    assert.equal(rooms.length, 1);
    const [roomId, record] = rooms[0];
    const room = world.guild.channels.cache.get(roomId);
    assert.equal(record.ownerId, 'user1');
    // 聞き専はメイン垢・サブ垢どちらでも見られる
    const text = world.guild.channels.cache.get(record.textChannelId);
    const textIds = text.createOptions.permissionOverwrites.map((o) => o.id);
    assert.ok(textIds.includes('user1'), 'メイン垢にも聞き専アクセス');
    assert.ok(textIds.includes('user2'), 'サブ垢にも聞き専アクセス');
    // VC自体も両アカウント入れる
    const roomIds = room.createOptions.permissionOverwrites.map((o) => o.id);
    assert.ok(roomIds.includes('user1') && roomIds.includes('user2'));

    // メイン垢が入口に入っても2部屋目は作られず、同じ部屋へ移動する
    await joinVoice(world, members.user1, trigger);
    assert.equal(Object.keys(service.state.tempVoices).length, 1);
    assert.equal(members.user1.voice.channelId, roomId);

    // サブ垢からでも所有者操作できる
    const rename = fakeInteraction(world, {
      member: members.user2,
      channel: text,
      commandName: 'temp-voice',
      subcommand: 'rename',
      options: { name: '統合部屋' },
    });
    await service.handleInteraction(rename);
    assert.equal(room.name, '統合部屋');

    // 鍵をかけても連携アカウントは締め出されない
    const lock = fakeInteraction(world, {
      member: members.user1,
      channel: text,
      commandName: 'temp-voice',
      subcommand: 'lock',
    });
    await service.handleInteraction(lock);
    const lockedOverwrites = room.overwriteSets.at(-1);
    for (const id of ['user1', 'user2']) {
      const entry = lockedOverwrites.find((o) => o.id === id);
      assert.ok(entry?.allow.includes(P.Connect), `${id} は鍵付きでも接続できる`);
    }

    // メイン垢が抜けてもサブ垢が残っていれば所有権は移らず、聞き専も剥奪されない
    await leaveVoice(world, members.user1);
    assert.equal(service.state.tempVoices[roomId].ownerId, 'user1');
    assert.equal(room.deleted, false);
    assert.equal(
      text.overwriteEdits.filter((edit) => edit.options === null).length,
      0,
      '連携アカウント在室中は聞き専アクセスを剥奪しない',
    );

    // 全員抜けたら部屋ごと消える
    await leaveVoice(world, members.user2);
    assert.equal(room.deleted, true);

    // 他人の部屋では、連携アカウントが誰も残らなければ両方とも剥奪される
    await joinVoice(world, members.staff, trigger);
    const [staffRoomId, staffRecord] = Object.entries(service.state.tempVoices)[0];
    const staffRoom = world.guild.channels.cache.get(staffRoomId);
    const staffText = world.guild.channels.cache.get(staffRecord.textChannelId);
    await joinVoice(world, members.user2, staffRoom);
    assert.ok(
      staffText.overwriteEdits.some(
        (edit) => edit.targetId === 'user1' && edit.options?.ViewChannel === true,
      ),
      'サブ垢入室でメイン垢にも聞き専アクセスが付く',
    );
    await leaveVoice(world, members.user2);
    const revokedIds = staffText.overwriteEdits
      .filter((edit) => edit.options === null)
      .map((edit) => edit.targetId);
    assert.ok(revokedIds.includes('user1') && revokedIds.includes('user2'));
  } finally {
    service.stop();
    fs.rmSync(world.dataDir, { recursive: true, force: true });
    fs.rmSync(identityDir, { recursive: true, force: true });
  }
});
