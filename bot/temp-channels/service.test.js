import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { ChannelType, PermissionFlagsBits } from 'discord.js';
import { createTempChannelsService } from './service.js';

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
  constructor(guild, { id, name, type, parentId = null, userLimit = 0 }) {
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
    this.permissionOverwrites = {
      edit: async (targetId, options) => {
        this.overwriteEdits.push({ targetId, options });
      },
      delete: async (targetId) => {
        this.overwriteEdits.push({ targetId, options: null });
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

function makeWorld() {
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
      });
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

  const addChannel = (name, type, parentId = null) => {
    const channel = new FakeChannel(guild, { name, type, parentId });
    cache.set(channel.id, channel);
    return channel;
  };
  const category = addChannel('カテゴリ', ChannelType.GuildCategory);
  const panelChannel = addChannel('相談受付', ChannelType.GuildText, category.id);
  const logChannel = addChannel('チケット記録', ChannelType.GuildText, category.id);
  const trigger = addChannel('VC1', ChannelType.GuildVoice, category.id);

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
    { registerGuildCommands: async () => {}, emptyGraceMs: 0 },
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
    assert.ok(
      room.overwriteEdits.some(
        (edit) => edit.targetId === 'everyone' && edit.options?.Connect === false,
      ),
    );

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
