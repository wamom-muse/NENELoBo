// 一時チャンネル機能の本体。
//
// チケット:
//   管理者が /ticket panel で投稿したパネルのボタンから、本⼈と管理者
//   （+任意の担当ロール）だけが見られる専用チャンネルを作る。
//   クローズ時は記録（トランスクリプト）をログチャンネルと作成者DMへ
//   送ってからチャンネルを削除する。
//
// 一時VC（2モード、入口ごとに選択）:
//   owner    … 入口VCに入ると「{user}の部屋」が作られ、本人を移動する。
//              所有者は /temp-voice rename|lock|unlock|limit|owner で操作でき、
//              全員抜けると部屋ごと消える。
//   overflow … 入口VC（VC1）はそのまま使い、人が入ったら空きのVC2を
//              用意する。常に空きが1つある状態を保ち、誰もいなくなれば
//              増設分は全部消える。
//   どちらのモードでも、聞き専用のテキストチャンネルをセットで作れる
//   （スマホでVC内チャットが開きづらい問題への対処）。VCが消えると
//   テキストも一緒に消える。
//   入れる人は access で選べる（既定は入口VCの権限設定を引き継ぐので、
//   認証済みロールだけ入れる入口の隣でもそのロールが入れる）。
//
// 状態は store.js のJSONに保存し、再起動後も一時チャンネルを識別できる。
import { randomUUID } from 'node:crypto';
import {
  ActionRowBuilder,
  AttachmentBuilder,
  ButtonBuilder,
  ButtonStyle,
  ChannelType,
  EmbedBuilder,
  MessageFlags,
  ModalBuilder,
  OverwriteType,
  PermissionFlagsBits,
  TextInputBuilder,
  TextInputStyle,
} from 'discord.js';
import { registerGuildCommandProvider } from '../guild-commands.js';
import { buildTempChannelCommands } from './commands.js';
import {
  formatTranscript,
  nextOverflowNumber,
  overflowChannelName,
  pairedTextChannelName,
  renderTemplate,
  sanitizeVoiceChannelName,
  ticketChannelName,
} from './logic.js';
import { TempChannelsStore } from './store.js';
import { createTtsLink } from './tts-link.js';

const P = PermissionFlagsBits;

function collectionValues(collection) {
  if (!collection) return [];
  if (Array.isArray(collection)) return collection;
  if (typeof collection.values === 'function') return [...collection.values()];
  return [];
}

function humanMembers(channel) {
  return collectionValues(channel?.members).filter((member) => !member.user?.bot);
}

function hasRole(member, roleId) {
  if (!member || !roleId) return false;
  const cache = member.roles?.cache;
  if (cache && typeof cache.has === 'function') return cache.has(roleId);
  return false;
}

function isChannelAdmin(member) {
  return Boolean(
    member?.permissions?.has?.(P.Administrator) ||
      member?.permissions?.has?.(P.ManageChannels),
  );
}

function memberLabel(member) {
  return member?.displayName || member?.user?.username || member?.id || '不明';
}

export function createTempChannelsService(client, config, deps = {}) {
  const store = deps.store ?? new TempChannelsStore(config.dataDir);
  const emptyGraceMs =
    deps.emptyGraceMs ?? Math.max(0, (config.emptyGraceSeconds ?? 5) * 1000);
  const registerCommands =
    deps.registerGuildCommands ??
    ((guildId) =>
      registerGuildCommandProvider({
        clientId: config.clientId,
        token: config.token,
        guildId,
        providerId: 'temp-channels',
        commands: buildTempChannelCommands(),
      }));

  // TTS-Bot 内部API連携。env 未設定なら無効で、通知はすべて no-op。
  const ttsLink = deps.ttsLink ?? createTtsLink(config.ttsLink ?? {});
  // TTS親＋子BotのID。内部APIから自動取得して更新する（手書き不要）。
  // 権限上書きの組み立てはこのスナップショットを見る。
  let ttsBotUserIds = [...(ttsLink.botUserIds ?? config.ttsLink?.botUserIds ?? [])];
  // 取得済みIDで既存部屋の上書きを一度同期したギルド
  const ttsOverwritesSyncedGuilds = new Set();

  const locks = new Map();
  const deletionTimers = new Map();
  let started = false;

  const state = () => store.state;

  function save() {
    try {
      store.save();
    } catch (err) {
      console.error('[temp-channels] 状態の保存に失敗:', err);
    }
  }

  function allowedGuild(guildId) {
    return !config.guildIds?.length || config.guildIds.includes(guildId);
  }

  // TTS連携の通知。失敗しても temp-voice 本体は止めない
  // （tts-link 側でも例外を投げないが、念のためここでも握る）。
  // 既存の管理中部屋（入口VC・一時VC・聞き専テキスト）の権限上書きへ、
  // 現在のTTS親＋子BotのIDを反映する。子を追加した直後でも、開始通知
  // の前にここを通るので新しい子がそのまま入れる。
  async function syncTtsBotOverwrites(guild) {
    for (const [triggerId, setup] of setupsInGuild(guild.id)) {
      // 入口VC自体は上書きを丸ごと組み直さず、TTS Bot分だけ足す
      const trigger = await fetchChannel(guild, triggerId);
      if (trigger) {
        for (const ttsBotId of ttsBotUserIds) {
          await trigger.permissionOverwrites
            .edit(ttsBotId, {
              ViewChannel: true,
              Connect: true,
              Speak: true,
              Stream: true,
            })
            .catch(() => {});
        }
      }
      for (const [voiceId, record] of tempVoicesForSetup(triggerId)) {
        await applyVoiceAccess(guild, triggerId, setup, voiceId, record);
      }
      await syncPairedTextVisibility(guild, triggerId, setup);
    }
  }

  // TTS Bot ID一覧を自動取得し、変わっていたら（または初回なら）
  // 既存部屋の上書きへ追随させる。取得失敗時はキャッシュ済み一覧で
  // 継続し、本体は壊さない。
  async function refreshTtsBotUserIds(guild, { force = false } = {}) {
    if (typeof ttsLink.refreshBotUserIds !== 'function') return;
    try {
      const result = await ttsLink.refreshBotUserIds({ force });
      if (Array.isArray(result?.ids)) ttsBotUserIds = [...result.ids];
      if (
        guild &&
        result?.ok &&
        (result.changed || !ttsOverwritesSyncedGuilds.has(guild.id))
      ) {
        await syncTtsBotOverwrites(guild);
        ttsOverwritesSyncedGuilds.add(guild.id);
      }
    } catch (err) {
      console.error('[temp-channels] TTS Bot ID一覧の取得に失敗:', err);
    }
  }

  function notifyTtsStart(guild, voiceChannelId, textChannelId) {
    if (!textChannelId) return;
    // 開始前にID一覧を取り直し、新しい子Botの上書きを済ませてから
    // 開始を通知する（/child add 直後でも間に合うように）。
    (async () => {
      await refreshTtsBotUserIds(guild, { force: true });
      await ttsLink.notifyStart(guild.id, voiceChannelId, textChannelId);
    })().catch((err) =>
      console.error('[temp-channels] TTS開始通知に失敗:', err),
    );
  }

  function notifyTtsStop(guildId, voiceChannelId) {
    Promise.resolve(ttsLink.notifyStop(guildId, voiceChannelId)).catch((err) =>
      console.error('[temp-channels] TTS停止通知に失敗:', err),
    );
  }

  // 同じキーへの処理を直列化する（ボタン連打・VC出入り競合対策）
  function withLock(key, fn) {
    const previous = locks.get(key) ?? Promise.resolve();
    const run = previous.catch(() => {}).then(fn);
    locks.set(key, run);
    run.finally(() => {
      if (locks.get(key) === run) locks.delete(key);
    }).catch(() => {});
    return run;
  }

  async function replyEphemeral(interaction, content) {
    if (interaction.deferred || interaction.replied) {
      return interaction.editReply({ content });
    }
    return interaction.reply({ content, flags: [MessageFlags.Ephemeral] });
  }

  async function fetchChannel(guild, channelId) {
    if (!guild || !channelId) return null;
    const cached = guild.channels?.cache?.get?.(channelId);
    if (cached) return cached;
    try {
      return await guild.channels.fetch(channelId);
    } catch {
      return null;
    }
  }

  // Botに足りない権限の表示名一覧。channel を渡すとそのチャンネルでの権限で見る。
  function missingBotPermissions(guild, channel, needed) {
    const me = guild?.members?.me;
    if (!me) return needed.map(([, label]) => label);
    let permissions = me.permissions;
    if (channel && typeof me.permissionsIn === 'function') {
      try {
        permissions = me.permissionsIn(channel);
      } catch {
        /* ギルド全体の権限で代用する */
      }
    }
    if (permissions?.has?.(P.Administrator)) return [];
    return needed
      .filter(([flag]) => !permissions?.has?.(flag))
      .map(([, label]) => label);
  }

  function botOverwrites(guild) {
    return {
      id: guild.members.me.id,
      type: OverwriteType.Member,
      allow: [
        P.ViewChannel,
        P.SendMessages,
        P.ReadMessageHistory,
        P.ManageChannels,
        P.ManageMessages,
      ],
    };
  }

  // --- 権限上書きの組み立て ---
  // 一時VCは permissionOverwrites を明示して作るため、入口VCやカテゴリの
  // 上書きは自動では引き継がれない。access 設定に応じてここで組み立てる
  // （既定 inherit は入口VCの上書きをそのままコピーする。認証済みロール
  // だけ入れるVCの隣に作っても、そのロールが入れるようにするため）。
  const ALL_FLAGS = [...new Set(Object.values(P).filter((v) => typeof v === 'bigint'))];

  function overwriteBitfield(value) {
    if (typeof value === 'bigint') return value;
    if (typeof value === 'number') return BigInt(value);
    if (Array.isArray(value)) {
      return value.reduce((bits, flag) => bits | BigInt(flag), 0n);
    }
    if (value && typeof value === 'object' && 'bitfield' in value) {
      return BigInt(value.bitfield);
    }
    return 0n;
  }

  function flagsFromBitfield(bits) {
    return ALL_FLAGS.filter((flag) => (bits & flag) === flag);
  }

  // 上書きを id ごとにマージする作業用マップ
  function overwriteMap() {
    const map = new Map();
    return {
      add(id, type, allowFlags = [], denyFlags = []) {
        if (!id) return;
        const entry = map.get(id) ?? { id, type, allow: 0n, deny: 0n };
        for (const flag of allowFlags) {
          entry.allow |= BigInt(flag);
          entry.deny &= ~BigInt(flag);
        }
        for (const flag of denyFlags) {
          entry.deny |= BigInt(flag);
          entry.allow &= ~BigInt(flag);
        }
        map.set(id, entry);
      },
      addRaw(overwrite) {
        if (!overwrite?.id) return;
        const entry = map.get(overwrite.id) ?? {
          id: overwrite.id,
          type: overwrite.type,
          allow: 0n,
          deny: 0n,
        };
        const allow = overwriteBitfield(overwrite.allow);
        const deny = overwriteBitfield(overwrite.deny);
        entry.allow = (entry.allow | allow) & ~deny;
        entry.deny = (entry.deny | deny) & ~allow;
        map.set(overwrite.id, entry);
      },
      denyConnectExcept(exceptIds) {
        for (const entry of map.values()) {
          if (exceptIds.has(entry.id)) continue;
          entry.deny |= P.Connect;
          entry.allow &= ~P.Connect;
        }
      },
      list() {
        return [...map.values()].map((entry) => ({
          id: entry.id,
          type: entry.type,
          allow: flagsFromBitfield(entry.allow),
          deny: flagsFromBitfield(entry.deny),
        }));
      },
    };
  }

  function channelOverwrites(channel) {
    return collectionValues(channel?.permissionOverwrites?.cache);
  }

  const VOICE_ACCESS_FLAGS = [P.ViewChannel, P.Connect, P.Speak, P.Stream];
  const TEXT_ACCESS_FLAGS = [
    P.ViewChannel,
    P.SendMessages,
    P.ReadMessageHistory,
    P.AttachFiles,
    P.EmbedLinks,
  ];

  // 一時VCの権限上書き。locked のときは参加者・所有者・担当・Bot以外は
  // 接続できない（許可ロールや引き継いだ上書きも含めて塞ぐ）。
  function voiceAccessOverwrites(
    guild,
    setup,
    triggerChannel,
    { ownerId = null, locked = false, participantIds = [] } = {},
  ) {
    const map = overwriteMap();
    const access = setup?.access ?? 'inherit';
    if (access === 'inherit') {
      for (const overwrite of channelOverwrites(triggerChannel)) {
        map.addRaw(overwrite);
      }
    } else if (access === 'everyone') {
      map.add(guild.roles.everyone.id, OverwriteType.Role, VOICE_ACCESS_FLAGS);
    } else if (access === 'role') {
      map.add(guild.roles.everyone.id, OverwriteType.Role, [], [P.ViewChannel, P.Connect]);
      map.add(setup.allowedRoleId, OverwriteType.Role, VOICE_ACCESS_FLAGS);
    } else if (access === 'private') {
      map.add(guild.roles.everyone.id, OverwriteType.Role, [], [P.ViewChannel, P.Connect]);
    }
    if (setup?.staffRoleId) {
      map.add(setup.staffRoleId, OverwriteType.Role, [...VOICE_ACCESS_FLAGS, P.MoveMembers]);
    }
    if (ownerId) {
      map.add(ownerId, OverwriteType.Member, VOICE_ACCESS_FLAGS);
    }
    const bot = botOverwrites(guild);
    map.add(bot.id, bot.type, [...bot.allow, P.Connect, P.Speak]);
    // TTS親＋子Botは読み上げのため接続・発言できるようにする
    // （鍵をかけても締め出さない）。
    for (const ttsBotId of ttsBotUserIds) {
      map.add(ttsBotId, OverwriteType.Member, VOICE_ACCESS_FLAGS);
    }
    if (locked) {
      const except = new Set(
        [bot.id, ownerId, setup?.staffRoleId, ...participantIds, ...ttsBotUserIds].filter(Boolean),
      );
      map.denyConnectExcept(except);
      for (const userId of participantIds) {
        map.add(userId, OverwriteType.Member, VOICE_ACCESS_FLAGS);
      }
    }
    return map.list();
  }

  // チャンネルの直後に置くための position（取れない環境では指定しない）
  function positionAfter(channel) {
    return Number.isFinite(channel?.position) ? channel.position + 1 : undefined;
  }

  // チャンネルが「確実に無い」かを見る。一時的なAPIエラーでは
  // null（不明）を返し、記録を誤って消さないようにする。
  async function channelDefinitelyMissing(guild, channelId) {
    if (!channelId) return true;
    if (guild.channels?.cache?.get?.(channelId)) return false;
    try {
      await guild.channels.fetch(channelId);
      return false;
    } catch (err) {
      return err?.code === 10003; // Unknown Channel
    }
  }

  // ------------------------------------------------------------------
  // チケット
  // ------------------------------------------------------------------

  function isTicketStaff(member, ticket) {
    return isChannelAdmin(member) || hasRole(member, ticket.staffRoleId);
  }

  async function handleTicketPanel(interaction) {
    if (!isChannelAdmin(interaction.member)) {
      return replyEphemeral(interaction, 'パネルの投稿は管理者（チャンネルの管理権限）だけができるよ。');
    }
    const guild = interaction.guild;
    const panelChannel =
      interaction.options.getChannel('channel') ?? interaction.channel;
    if (panelChannel.type !== ChannelType.GuildText) {
      return replyEphemeral(interaction, 'パネルはテキストチャンネルに投稿してね。');
    }
    const category =
      interaction.options.getChannel('category') ??
      (panelChannel.parent?.type === ChannelType.GuildCategory
        ? panelChannel.parent
        : null);
    const staffRole = interaction.options.getRole('staff_role');
    const logChannel = interaction.options.getChannel('log_channel');
    if (staffRole && staffRole.id === guild.roles.everyone.id) {
      return replyEphemeral(
        interaction,
        '担当ロールに @everyone は指定できないよ（全員に見えてしまうため）。',
      );
    }

    const missing = [
      ...missingBotPermissions(guild, panelChannel, [
        [P.ViewChannel, 'チャンネルを見る'],
        [P.SendMessages, 'メッセージを送信'],
        [P.EmbedLinks, '埋め込みリンク'],
      ]),
      ...missingBotPermissions(guild, category, [[P.ManageChannels, 'チャンネルの管理']]),
    ];
    if (missing.length) {
      return replyEphemeral(
        interaction,
        `Botに権限が足りないよ: ${[...new Set(missing)].join('、')}。サーバー設定でBotのロールに付けてからもう一度試してね。`,
      );
    }

    const panelId = randomUUID().replace(/-/g, '').slice(0, 16);
    const panel = {
      guildId: guild.id,
      channelId: panelChannel.id,
      messageId: null,
      categoryId: category?.id ?? null,
      staffRoleId: staffRole?.id ?? null,
      logChannelId: logChannel?.id ?? null,
      maxOpenPerUser: interaction.options.getInteger('max_open') ?? 1,
      namePrefix: interaction.options.getString('name_prefix') ?? 'ticket',
      createdBy: interaction.user.id,
      createdAt: new Date().toISOString(),
    };

    const title =
      interaction.options.getString('title') ??
      'あなたと管理者のみが見れるチャットを作成します。';
    const description =
      interaction.options.getString('description') ?? '📩を押してチャットを作ろう。';
    const buttonLabel =
      interaction.options.getString('button_label') ?? '相談チャットの作成';

    const embed = new EmbedBuilder()
      .setColor(0x57f287)
      .setTitle(title)
      .setDescription(description)
      .setFooter({ text: 'NENELoBo チケット' });
    const row = new ActionRowBuilder().addComponents(
      new ButtonBuilder()
        .setCustomId(`ticket:create:${panelId}`)
        .setLabel(buttonLabel)
        .setEmoji('📩')
        .setStyle(ButtonStyle.Secondary),
    );

    let message;
    try {
      message = await panelChannel.send({ embeds: [embed], components: [row] });
    } catch (err) {
      console.error('[temp-channels] パネル投稿に失敗:', err);
      return replyEphemeral(interaction, 'パネルを投稿できなかったよ。権限を確認してね。');
    }
    panel.messageId = message.id;
    state().panels[panelId] = panel;
    save();

    const lines = [
      `パネルを投稿したよ: https://discord.com/channels/${guild.id}/${panelChannel.id}/${message.id}`,
      category ? `チケットはカテゴリ「${category.name}」に作られるよ。` : 'チケットはカテゴリなしで作られるよ。',
      staffRole
        ? `見られるのは本人と <@&${staffRole.id}> と管理者だよ。`
        : '見られるのは本人と管理者だけだよ。',
      logChannel
        ? `クローズ時の記録は <#${logChannel.id}> に送るよ。`
        : '記録用チャンネルが未指定だから、クローズ時の記録は作成者へのDMだけになるよ（DMが閉じてると残らない）。',
    ];
    if (logChannel) {
      const everyoneCanView = logChannel
        .permissionsFor?.(guild.roles.everyone)
        ?.has?.(P.ViewChannel);
      if (everyoneCanView) {
        lines.push(
          '⚠️ 記録用チャンネルが全員に見える設定になってるよ。相談内容が残るから、見られる人を絞るのをおすすめするよ。',
        );
      }
    }
    return replyEphemeral(interaction, lines.join('\n'));
  }

  async function handleTicketCreate(interaction, panelId) {
    const panel = state().panels[panelId];
    if (!panel || panel.guildId !== interaction.guildId) {
      return replyEphemeral(
        interaction,
        'このパネルはもう使えないみたい。管理者にパネルの再投稿を頼んでね。',
      );
    }
    const guild = interaction.guild;
    const user = interaction.user;

    return withLock(`ticket-create:${guild.id}:${user.id}`, async () => {
      const open = Object.entries(state().tickets).filter(
        ([, ticket]) =>
          ticket.panelId === panelId && ticket.openerId === user.id,
      );
      if (open.length >= (panel.maxOpenPerUser ?? 1)) {
        return replyEphemeral(
          interaction,
          `すでに開いているチケットがあるよ: <#${open[0][0]}>。そちらで続けてね。`,
        );
      }

      const category = panel.categoryId
        ? await fetchChannel(guild, panel.categoryId)
        : null;
      if (panel.categoryId && !category) {
        return replyEphemeral(
          interaction,
          'チケット用カテゴリが見つからないよ。管理者にパネルの再投稿を頼んでね。',
        );
      }
      const missing = missingBotPermissions(guild, category, [
        [P.ManageChannels, 'チャンネルの管理'],
      ]);
      if (missing.length) {
        return replyEphemeral(
          interaction,
          `Botに「${missing.join('、')}」権限が足りなくてチケットを作れないよ。管理者に伝えてね。`,
        );
      }

      const counter = (state().counters[guild.id] ??= { ticket: 0 });
      counter.ticket += 1;
      const number = counter.ticket;
      const name = ticketChannelName(panel.namePrefix, user.username, number);

      const overwrites = [
        {
          id: guild.roles.everyone.id,
          type: OverwriteType.Role,
          deny: [P.ViewChannel],
        },
        {
          id: user.id,
          type: OverwriteType.Member,
          allow: [
            P.ViewChannel,
            P.SendMessages,
            P.ReadMessageHistory,
            P.AttachFiles,
            P.EmbedLinks,
          ],
        },
        botOverwrites(guild),
      ];
      if (panel.staffRoleId) {
        overwrites.push({
          id: panel.staffRoleId,
          type: OverwriteType.Role,
          allow: [
            P.ViewChannel,
            P.SendMessages,
            P.ReadMessageHistory,
            P.AttachFiles,
            P.EmbedLinks,
            P.ManageMessages,
          ],
        });
      }

      let channel;
      try {
        channel = await guild.channels.create({
          name,
          type: ChannelType.GuildText,
          parent: category?.id ?? undefined,
          topic: `チケット #${number} / 作成者: ${user.tag ?? user.username} (${user.id})`,
          permissionOverwrites: overwrites,
          reason: `チケット #${number} 作成 (${user.id})`,
        });
      } catch (err) {
        console.error('[temp-channels] チケットチャンネル作成に失敗:', err);
        return replyEphemeral(
          interaction,
          'チケットを作れなかったよ。少し待ってからもう一度試してね。',
        );
      }

      const ticket = {
        guildId: guild.id,
        panelId,
        number,
        openerId: user.id,
        openerTag: user.tag ?? user.username,
        staffRoleId: panel.staffRoleId,
        logChannelId: panel.logChannelId,
        participants: [],
        claimedBy: null,
        createdAt: new Date().toISOString(),
      };
      state().tickets[channel.id] = ticket;
      save();

      const embed = new EmbedBuilder()
        .setColor(0x57f287)
        .setTitle(`チケット #${number}`)
        .setDescription(
          [
            '相談内容をここに書いてね。',
            'このチャンネルはあなたと管理者' +
              (panel.staffRoleId ? '・担当ロール' : '') +
              'だけが見られるよ。',
            '終わったら下の「閉じる」ボタンか `/ticket close` で閉じてね。' +
              '記録を残してからチャンネルは削除されるよ。',
            '他の人を入れたいときは `/ticket add` が使えるよ。',
          ].join('\n'),
        )
        .setTimestamp();
      const row = new ActionRowBuilder().addComponents(
        new ButtonBuilder()
          .setCustomId(`ticket:claim:${channel.id}`)
          .setLabel('担当する')
          .setEmoji('🙋')
          .setStyle(ButtonStyle.Primary),
        new ButtonBuilder()
          .setCustomId(`ticket:close:${channel.id}`)
          .setLabel('閉じる')
          .setEmoji('🔒')
          .setStyle(ButtonStyle.Danger),
      );
      const mentions = [`<@${user.id}>`];
      if (panel.staffRoleId) mentions.push(`<@&${panel.staffRoleId}>`);
      try {
        const welcome = await channel.send({
          content: mentions.join(' '),
          embeds: [embed],
          components: [row],
        });
        await welcome.pin().catch(() => {});
      } catch (err) {
        console.error('[temp-channels] チケットの案内投稿に失敗:', err);
      }

      return replyEphemeral(interaction, `チケットを作ったよ: <#${channel.id}>`);
    });
  }

  async function fetchTranscriptMessages(channel, maxMessages = 1000) {
    const collected = [];
    let before;
    while (collected.length < maxMessages) {
      const batch = await channel.messages.fetch({
        limit: Math.min(100, maxMessages - collected.length),
        ...(before ? { before } : {}),
      });
      const messages = collectionValues(batch);
      if (!messages.length) break;
      collected.push(...messages);
      before = messages[messages.length - 1].id;
      if (messages.length < 100) break;
    }
    return collected.reverse().map((message) => ({
      createdAt: message.createdTimestamp
        ? new Date(message.createdTimestamp)
        : message.createdAt,
      authorId: message.author?.id,
      authorTag: message.author?.tag ?? message.author?.username,
      content: message.content ?? '',
      attachmentUrls: collectionValues(message.attachments).map((a) => a.url),
      embeds: collectionValues(message.embeds).map((embed) => ({
        title: embed.title ?? null,
        description: embed.description ?? null,
      })),
    }));
  }

  async function closeTicket(interaction, channel, ticket, reason) {
    await interaction.deferReply({ flags: [MessageFlags.Ephemeral] });
    const guild = interaction.guild;

    let transcript;
    try {
      const messages = await fetchTranscriptMessages(channel);
      transcript = formatTranscript({
        ticket,
        channelName: channel.name,
        closedBy: { id: interaction.user.id, tag: interaction.user.tag },
        reason,
        messages,
      });
    } catch (err) {
      console.error('[temp-channels] 記録の取得に失敗:', err);
      return interaction.editReply(
        '記録を取得できなかったから、チャンネルは消さずに残してあるよ。少し待ってからもう一度試してね。',
      );
    }
    const file = new AttachmentBuilder(Buffer.from(transcript, 'utf8'), {
      name: `ticket-${String(ticket.number).padStart(4, '0')}.txt`,
    });
    const summary = new EmbedBuilder()
      .setColor(0xed4245)
      .setTitle(`チケット #${ticket.number} を閉じました`)
      .addFields(
        { name: '作成者', value: `<@${ticket.openerId}>`, inline: true },
        { name: 'クローズ', value: `<@${interaction.user.id}>`, inline: true },
        ...(reason ? [{ name: '理由', value: reason }] : []),
      )
      .setTimestamp();

    let logSent = false;
    let logMissing = false;
    if (ticket.logChannelId) {
      const logChannel = await fetchChannel(guild, ticket.logChannelId);
      if (!logChannel) {
        // 記録用チャンネル自体が消えている場合は直しようがないので、
        // DMへの記録だけでクローズを進める（チケットを詰まらせない）
        logMissing = true;
      } else {
        try {
          await logChannel.send({ embeds: [summary], files: [file] });
          logSent = true;
        } catch (err) {
          console.error('[temp-channels] 記録のログ送信に失敗:', err);
          return interaction.editReply(
            '記録をログチャンネルへ送れなかったから、チャンネルは消さずに残してあるよ。管理者に伝えてね。',
          );
        }
      }
    }

    let dmSent = false;
    try {
      const opener = await client.users.fetch(ticket.openerId);
      await opener.send({
        content: `チケット #${ticket.number} を閉じたよ。記録を添付するね。`,
        files: [
          new AttachmentBuilder(Buffer.from(transcript, 'utf8'), {
            name: `ticket-${String(ticket.number).padStart(4, '0')}.txt`,
          }),
        ],
      });
      dmSent = true;
    } catch {
      /* DMが閉じている場合は諦める */
    }

    delete state().tickets[channel.id];
    save();
    try {
      await channel.delete(`チケット #${ticket.number} クローズ (${interaction.user.id})`);
    } catch (err) {
      console.error('[temp-channels] チケットチャンネル削除に失敗:', err);
      state().tickets[channel.id] = ticket;
      save();
      return interaction.editReply(
        '記録は送れたけどチャンネルを削除できなかったよ。管理者が手動で消してね。',
      );
    }

    const where = logSent
      ? '記録はログチャンネルに残したよ。'
      : logMissing
        ? `記録用チャンネルが見つからなかったよ。${dmSent ? '記録は作成者へDMしたよ。' : '記録は残っていないよ。'}`
        : dmSent
          ? '記録は作成者へDMしたよ。'
          : '記録の送信先が無かったから、記録は残っていないよ。';
    return interaction
      .editReply(`チケット #${ticket.number} を閉じたよ。${where}`)
      .catch(() => {});
  }

  function ticketFromInteraction(interaction) {
    const ticket = state().tickets[interaction.channelId];
    if (!ticket || ticket.guildId !== interaction.guildId) return null;
    return ticket;
  }

  async function handleTicketCloseCommand(interaction) {
    const ticket = ticketFromInteraction(interaction);
    if (!ticket) {
      return replyEphemeral(interaction, 'ここはチケットチャンネルじゃないよ。');
    }
    if (interaction.user.id !== ticket.openerId && !isTicketStaff(interaction.member, ticket)) {
      return replyEphemeral(interaction, '閉じられるのは作成者と管理者・担当だけだよ。');
    }
    return closeTicket(
      interaction,
      interaction.channel,
      ticket,
      interaction.options.getString('reason'),
    );
  }

  async function handleTicketCloseButton(interaction, channelId) {
    const ticket = state().tickets[channelId];
    if (!ticket || ticket.guildId !== interaction.guildId) {
      return replyEphemeral(interaction, 'このチケットはもう閉じているみたい。');
    }
    if (interaction.user.id !== ticket.openerId && !isTicketStaff(interaction.member, ticket)) {
      return replyEphemeral(interaction, '閉じられるのは作成者と管理者・担当だけだよ。');
    }
    const modal = new ModalBuilder()
      .setCustomId(`ticket:close-modal:${channelId}`)
      .setTitle(`チケット #${ticket.number} を閉じる`)
      .addComponents(
        new ActionRowBuilder().addComponents(
          new TextInputBuilder()
            .setCustomId('reason')
            .setLabel('理由（任意・記録に残ります）')
            .setStyle(TextInputStyle.Paragraph)
            .setRequired(false)
            .setMaxLength(200),
        ),
      );
    return interaction.showModal(modal);
  }

  async function handleTicketClaim(interaction, channelId) {
    const ticket = state().tickets[channelId];
    if (!ticket || ticket.guildId !== interaction.guildId) {
      return replyEphemeral(interaction, 'このチケットはもう閉じているみたい。');
    }
    if (!isTicketStaff(interaction.member, ticket)) {
      return replyEphemeral(interaction, '担当できるのは管理者・担当ロールだけだよ。');
    }
    if (ticket.claimedBy === interaction.user.id) {
      return replyEphemeral(interaction, 'もう君が担当してるよ。');
    }
    if (ticket.claimedBy) {
      return replyEphemeral(interaction, `もう <@${ticket.claimedBy}> が担当してるよ。`);
    }
    ticket.claimedBy = interaction.user.id;
    save();
    const row = new ActionRowBuilder().addComponents(
      new ButtonBuilder()
        .setCustomId(`ticket:claim:${channelId}`)
        .setLabel(`担当: ${memberLabel(interaction.member)}`.slice(0, 80))
        .setEmoji('🙋')
        .setStyle(ButtonStyle.Primary)
        .setDisabled(true),
      new ButtonBuilder()
        .setCustomId(`ticket:close:${channelId}`)
        .setLabel('閉じる')
        .setEmoji('🔒')
        .setStyle(ButtonStyle.Danger),
    );
    await interaction.update({ components: [row] }).catch(() => {});
    await interaction.channel
      .send(`🙋 <@${interaction.user.id}> がこのチケットを担当するよ。`)
      .catch(() => {});
    return undefined;
  }

  async function handleTicketAddRemove(interaction, adding) {
    const ticket = ticketFromInteraction(interaction);
    if (!ticket) {
      return replyEphemeral(interaction, 'ここはチケットチャンネルじゃないよ。');
    }
    if (interaction.user.id !== ticket.openerId && !isTicketStaff(interaction.member, ticket)) {
      return replyEphemeral(interaction, 'メンバーを変えられるのは作成者と管理者・担当だけだよ。');
    }
    const target = interaction.options.getUser('user');
    if (target.bot) {
      return replyEphemeral(interaction, 'Botは追加・削除できないよ。');
    }
    if (!adding && target.id === ticket.openerId) {
      return replyEphemeral(interaction, '作成者は外せないよ。');
    }
    const channel = interaction.channel;
    try {
      if (adding) {
        await channel.permissionOverwrites.edit(target.id, {
          ViewChannel: true,
          SendMessages: true,
          ReadMessageHistory: true,
          AttachFiles: true,
          EmbedLinks: true,
        });
        if (!ticket.participants.includes(target.id)) {
          ticket.participants.push(target.id);
        }
      } else {
        await channel.permissionOverwrites.delete(target.id);
        ticket.participants = ticket.participants.filter((id) => id !== target.id);
      }
    } catch (err) {
      console.error('[temp-channels] チケットのメンバー変更に失敗:', err);
      return replyEphemeral(interaction, '変更できなかったよ。Botの権限を確認してね。');
    }
    save();
    await channel
      .send(
        adding
          ? `👋 <@${target.id}> をこのチケットに追加したよ。`
          : `<@${target.id}> をこのチケットから外したよ。`,
      )
      .catch(() => {});
    return replyEphemeral(
      interaction,
      adding ? `<@${target.id}> を追加したよ。` : `<@${target.id}> を外したよ。`,
    );
  }

  async function handleTicketStatus(interaction) {
    if (!isChannelAdmin(interaction.member)) {
      return replyEphemeral(interaction, '一覧を見られるのは管理者だけだよ。');
    }
    const guildId = interaction.guildId;
    const panels = Object.values(state().panels).filter((p) => p.guildId === guildId);
    const tickets = Object.entries(state().tickets).filter(
      ([, t]) => t.guildId === guildId,
    );
    const lines = ['**チケットパネル**'];
    if (!panels.length) lines.push('まだ無いよ。`/ticket panel` で投稿してね。');
    for (const panel of panels) {
      lines.push(
        `- <#${panel.channelId}>（担当: ${panel.staffRoleId ? `<@&${panel.staffRoleId}>` : '管理者のみ'} / 記録: ${panel.logChannelId ? `<#${panel.logChannelId}>` : 'DMのみ'}）`,
      );
    }
    lines.push('', `**開いているチケット（${tickets.length}件）**`);
    for (const [channelId, ticket] of tickets.slice(0, 20)) {
      lines.push(
        `- #${ticket.number} <#${channelId}> 作成者 <@${ticket.openerId}>${ticket.claimedBy ? ` 担当 <@${ticket.claimedBy}>` : ''}`,
      );
    }
    if (tickets.length > 20) lines.push(`…ほか${tickets.length - 20}件`);
    return replyEphemeral(interaction, lines.join('\n').slice(0, 1900));
  }

  // ------------------------------------------------------------------
  // 一時VC
  // ------------------------------------------------------------------

  function setupsInGuild(guildId) {
    return Object.entries(state().voiceSetups).filter(
      ([, setup]) => setup.guildId === guildId,
    );
  }

  function tempVoicesForSetup(triggerId) {
    return Object.entries(state().tempVoices).filter(
      ([, record]) => record.setupTriggerId === triggerId,
    );
  }

  // 他機能（ポモドーロの入室時ダッシュボード等）向けの照会口。
  // 生成部屋（個人部屋・増設部屋）だけを返し、入口VC自体は含めない。
  // 内部レコードの参照は渡さず、必要な項目だけをコピーして返す。
  function tempVoiceRoomView(voiceChannelId, record) {
    return {
      guildId: record.guildId,
      voiceChannelId,
      textChannelId: record.textChannelId ?? null,
      mode: record.mode,
      ownerId: record.ownerId ?? null,
    };
  }

  function getTempVoiceRoom(guildId, voiceChannelId) {
    if (!guildId || !voiceChannelId) return null;
    const record = state().tempVoices[String(voiceChannelId)];
    if (!record || String(record.guildId) !== String(guildId)) return null;
    return tempVoiceRoomView(String(voiceChannelId), record);
  }

  function listTempVoiceRooms(guildId) {
    if (!guildId) return [];
    return Object.entries(state().tempVoices)
      .filter(([, record]) => String(record.guildId) === String(guildId))
      .map(([voiceChannelId, record]) =>
        tempVoiceRoomView(voiceChannelId, record),
      );
  }

  // 聞き専テキストの権限上書き。textVisibility everyone は「VCに入れる人
  // 全員」という意味で、access に合わせて対象を決める（VCは認証済みだけ
  // なのに聞き専だけ全員に見える、というズレを防ぐ）。
  // voiceChannel は対応するVC（個人部屋・増設・入口）。inherit のときは
  // そのVCの上書きから、見える人＝書ける人として引き継ぐ。
  function pairedTextOverwrites(guild, setup, participantIds = [], voiceChannel = null) {
    const map = overwriteMap();
    const everyoneId = guild.roles.everyone.id;
    const access = setup?.access ?? 'inherit';
    if (setup.textVisibility !== 'everyone' || access === 'private') {
      map.add(everyoneId, OverwriteType.Role, [], [P.ViewChannel]);
    } else if (access === 'everyone') {
      map.add(everyoneId, OverwriteType.Role, TEXT_ACCESS_FLAGS);
    } else if (access === 'role') {
      map.add(everyoneId, OverwriteType.Role, [], [P.ViewChannel]);
      map.add(setup.allowedRoleId, OverwriteType.Role, TEXT_ACCESS_FLAGS);
    } else {
      // inherit: VCで見えるロール・メンバーは聞き専でも見て書ける
      const inherited = channelOverwrites(voiceChannel);
      if (!inherited.length) {
        map.add(everyoneId, OverwriteType.Role, TEXT_ACCESS_FLAGS);
      }
      for (const overwrite of inherited) {
        const allow = overwriteBitfield(overwrite.allow);
        const deny = overwriteBitfield(overwrite.deny);
        if ((deny & P.ViewChannel) === P.ViewChannel) {
          map.add(overwrite.id, overwrite.type, [], [P.ViewChannel]);
        } else if ((allow & P.ViewChannel) === P.ViewChannel) {
          map.add(overwrite.id, overwrite.type, TEXT_ACCESS_FLAGS);
        }
      }
    }
    if (setup?.staffRoleId) {
      map.add(setup.staffRoleId, OverwriteType.Role, TEXT_ACCESS_FLAGS);
    }
    for (const userId of participantIds) {
      map.add(userId, OverwriteType.Member, TEXT_ACCESS_FLAGS);
    }
    const bot = botOverwrites(guild);
    map.add(bot.id, bot.type, bot.allow);
    // TTS親Botが聞き専テキストを読めるようにする（子Botも同じ扱い）。
    for (const ttsBotId of ttsBotUserIds) {
      map.add(ttsBotId, OverwriteType.Member, TEXT_ACCESS_FLAGS);
    }
    return map.list();
  }

  async function createPairedText(guild, setup, voiceChannel, participantIds = []) {
    const text = await guild.channels.create({
      name: pairedTextChannelName(voiceChannel.name),
      type: ChannelType.GuildText,
      parent: setup.categoryId ?? voiceChannel.parentId ?? undefined,
      position: positionAfter(voiceChannel),
      topic: `🔊 ${voiceChannel.name} の聞き専チャット`,
      permissionOverwrites: pairedTextOverwrites(guild, setup, participantIds, voiceChannel),
      reason: `一時VC「${voiceChannel.name}」の聞き専テキスト`,
    });
    await text
      .send(
        `🔊 **${voiceChannel.name}** の聞き専チャットだよ。` +
          'スマホでVC内チャットが開きづらいときはここを使ってね。\n' +
          (setup.mode === 'owner'
            ? '部屋の所有者は `/temp-voice rename`・`lock`・`unlock`・`limit`・`owner` で操作できるよ。全員がVCから抜けると、このチャットも一緒に削除されるよ。'
            : 'VCが空になると増設分は片付けられて、このチャットも削除されるよ。'),
      )
      .catch(() => {});
    return text;
  }

  async function grantTextAccess(guild, setup, textChannelId, userId) {
    if (!setup?.pairedText || !textChannelId) return;
    const text = await fetchChannel(guild, textChannelId);
    if (!text) return;
    await text.permissionOverwrites
      .edit(userId, {
        ViewChannel: true,
        SendMessages: true,
        ReadMessageHistory: true,
        AttachFiles: true,
        EmbedLinks: true,
      })
      .catch(() => {});
  }

  async function revokeTextAccess(guild, setup, textChannelId, userId) {
    if (!setup?.pairedText || !textChannelId) return;
    const text = await fetchChannel(guild, textChannelId);
    if (!text) return;
    await text.permissionOverwrites.delete(userId).catch(() => {});
  }

  // 一時VCと聞き専テキストを削除し、記録も消す（記録を先に消して
  // channelDelete ハンドラと二重に走らないようにする）
  async function deleteTempVoice(guild, voiceChannelId, reason) {
    const record = state().tempVoices[voiceChannelId];
    if (!record) return;
    // 部屋が消えるなら読み上げも止める（手動セッションはAPI側で守られる）
    notifyTtsStop(guild.id, voiceChannelId);
    delete state().tempVoices[voiceChannelId];
    save();
    const timer = deletionTimers.get(voiceChannelId);
    if (timer) {
      clearTimeout(timer);
      deletionTimers.delete(voiceChannelId);
    }
    if (record.textChannelId) {
      const text = await fetchChannel(guild, record.textChannelId);
      await text?.delete(reason).catch(() => {});
    }
    const voice = await fetchChannel(guild, voiceChannelId);
    await voice?.delete(reason).catch(() => {});
  }

  function scheduleEmptyCleanup(guild, voiceChannelId) {
    if (deletionTimers.has(voiceChannelId)) return;
    const run = async () => {
      deletionTimers.delete(voiceChannelId);
      const record = state().tempVoices[voiceChannelId];
      if (!record || record.mode !== 'owner') return;
      const voice = await fetchChannel(guild, voiceChannelId);
      if (voice && humanMembers(voice).length > 0) return;
      await deleteTempVoice(guild, voiceChannelId, '一時VCが空になったため削除');
    };
    if (emptyGraceMs <= 0) {
      return run().catch((err) =>
        console.error('[temp-channels] 一時VC削除に失敗:', err),
      );
    }
    const timer = setTimeout(() => {
      run().catch((err) => console.error('[temp-channels] 一時VC削除に失敗:', err));
    }, emptyGraceMs);
    timer.unref?.();
    deletionTimers.set(voiceChannelId, timer);
  }

  function cancelEmptyCleanup(voiceChannelId) {
    const timer = deletionTimers.get(voiceChannelId);
    if (timer) {
      clearTimeout(timer);
      deletionTimers.delete(voiceChannelId);
    }
  }

  async function ensureBasePairedText(guild, triggerId, setup, baseChannel) {
    if (!setup.pairedText) return null;
    if (setup.baseTextChannelId) {
      const existing = await fetchChannel(guild, setup.baseTextChannelId);
      if (existing) return existing;
      setup.baseTextChannelId = null;
    }
    await refreshTtsBotUserIds(guild);
    const participants = humanMembers(baseChannel).map((member) => member.id);
    const text = await createPairedText(guild, setup, baseChannel, participants);
    setup.baseTextChannelId = text.id;
    state().voiceSetups[triggerId] = setup;
    save();
    return text;
  }

  // 聞き専テキストが手動で消されていたら作り直す
  async function ensureRecordPairedText(guild, voiceChannelId, record, setup) {
    if (!setup?.pairedText) return;
    if (record.textChannelId) {
      const existing = await fetchChannel(guild, record.textChannelId);
      if (existing) return;
      record.textChannelId = null;
    }
    const voice = await fetchChannel(guild, voiceChannelId);
    if (!voice) return;
    await refreshTtsBotUserIds(guild);
    const participants = humanMembers(voice).map((member) => member.id);
    const text = await createPairedText(guild, setup, voice, participants);
    record.textChannelId = text.id;
    save();
  }

  // 設定変更（公開範囲・access）を既存の聞き専テキストへ反映する
  async function syncPairedTextVisibility(guild, triggerId, setup) {
    if (!setup.pairedText) return;
    const pairs = [];
    if (setup.baseTextChannelId) {
      pairs.push({ textId: setup.baseTextChannelId, voiceId: triggerId, record: null });
    }
    for (const [voiceId, record] of tempVoicesForSetup(triggerId)) {
      if (record.textChannelId) pairs.push({ textId: record.textChannelId, voiceId, record });
    }
    for (const { textId, voiceId, record } of pairs) {
      const text = await fetchChannel(guild, textId);
      const voice = await fetchChannel(guild, voiceId);
      if (!text || !voice) continue;
      const participants = humanMembers(voice).map((member) => member.id);
      const effectiveSetup = record?.locked
        ? { ...setup, textVisibility: 'participants' }
        : setup;
      await text.permissionOverwrites
        .set(pairedTextOverwrites(guild, effectiveSetup, participants, voice))
        .catch(() => {});
    }
  }

  // 既存の一時VCへ access 設定を反映する（設定変更・旧記録の修理用）
  async function applyVoiceAccess(guild, triggerId, setup, voiceId, record) {
    const voice = await fetchChannel(guild, voiceId);
    if (!voice) return false;
    const trigger = await fetchChannel(guild, triggerId);
    const participants = humanMembers(voice).map((member) => member.id);
    await voice.permissionOverwrites
      .set(
        voiceAccessOverwrites(guild, setup, trigger, {
          ownerId: record?.ownerId ?? null,
          locked: Boolean(record?.locked),
          participantIds: participants,
        }),
      )
      .catch(() => {});
    if (setup?.bitrate && voice.bitrate !== setup.bitrate) {
      await voice.setBitrate?.(setup.bitrate).catch(() => {});
    }
    if (record) {
      record.accessVersion = 1;
      save();
    }
    return true;
  }

  // overflow モードの不変条件を保つ:
  // - 誰か入っている間は空きチャンネルがちょうど1つある
  // - 誰も入っていなければ増設分は無い（入口VCだけ残る）
  async function reconcileOverflow(guild, triggerId) {
    return withLock(`overflow:${triggerId}`, async () => {
      const setup = state().voiceSetups[triggerId];
      if (!setup || setup.mode !== 'overflow') return;
      const base = await fetchChannel(guild, triggerId);
      if (!base) return;

      const clones = [];
      for (const [channelId, record] of tempVoicesForSetup(triggerId).filter(
        ([, record]) => record.mode === 'overflow',
      )) {
        const channel = await fetchChannel(guild, channelId);
        if (!channel) {
          await deleteTempVoice(guild, channelId, '一時VCが見つからないため記録を削除');
          continue;
        }
        clones.push({ channelId, record, channel, humans: humanMembers(channel).length });
      }
      clones.sort((a, b) => (a.record.number ?? 0) - (b.record.number ?? 0));

      const baseHumans = humanMembers(base).length;
      const anyOccupied = baseHumans > 0 || clones.some((clone) => clone.humans > 0);
      const emptyClones = clones.filter((clone) => clone.humans === 0);

      if (!anyOccupied) {
        for (const clone of emptyClones) {
          await deleteTempVoice(guild, clone.channelId, '一時VCが空になったため削除');
        }
        return;
      }
      if (baseHumans === 0) {
        // 入口VC自体が空きとして機能するので、増設の空きは要らない
        for (const clone of emptyClones) {
          await deleteTempVoice(guild, clone.channelId, '空きの一時VCを整理');
        }
        return;
      }
      // 入口VCが埋まっている: 空きをちょうど1つ残す
      for (const clone of emptyClones.slice(1)) {
        await deleteTempVoice(guild, clone.channelId, '空きの一時VCを整理');
      }
      if (emptyClones.length === 0 && clones.length < (setup.maxRooms ?? 20)) {
        // 増設VCを作る前にID一覧を更新しておく（TTL内は再取得しない）
      await refreshTtsBotUserIds(guild);
      const number = nextOverflowNumber(clones.map((clone) => clone.record.number ?? 0));
        const name = overflowChannelName(base.name, number, setup.nameTemplate);
        let voice;
        try {
          voice = await guild.channels.create({
            name,
            type: ChannelType.GuildVoice,
            parent: setup.categoryId ?? base.parentId ?? undefined,
            position: positionAfter(clones.at(-1)?.channel ?? base),
            userLimit: setup.userLimit || undefined,
            bitrate: setup.bitrate || base.bitrate || undefined,
            permissionOverwrites: voiceAccessOverwrites(guild, setup, base),
            reason: `一時VCの増設（${base.name} が使用中のため）`,
          });
        } catch (err) {
          console.error('[temp-channels] 増設VCの作成に失敗:', err);
          return;
        }
        const record = {
          guildId: guild.id,
          setupTriggerId: triggerId,
          mode: 'overflow',
          ownerId: null,
          number,
          textChannelId: null,
          locked: false,
          accessVersion: 1,
          createdAt: new Date().toISOString(),
        };
        state().tempVoices[voice.id] = record;
        save();
        if (setup.pairedText) {
          try {
            const text = await createPairedText(guild, setup, voice, []);
            record.textChannelId = text.id;
            save();
          } catch (err) {
            console.error('[temp-channels] 聞き専テキスト作成に失敗:', err);
          }
        }
      }
    });
  }

  async function createOwnerRoom(guild, triggerId, setup, member) {
    const existing = tempVoicesForSetup(triggerId).find(
      ([, record]) => record.mode === 'owner' && record.ownerId === member.id,
    );
    if (existing) {
      const room = await fetchChannel(guild, existing[0]);
      if (room) {
        cancelEmptyCleanup(room.id);
        await member.voice.setChannel(room).catch(() => {});
        if (setup.pairedText) {
          notifyTtsStart(guild, room.id, existing[1].textChannelId);
        }
        return room;
      }
      await deleteTempVoice(guild, existing[0], '一時VCが見つからないため記録を削除');
    }
    const ownerRooms = tempVoicesForSetup(triggerId).filter(
      ([, record]) => record.mode === 'owner',
    );
    if (ownerRooms.length >= (setup.maxRooms ?? 20)) {
      await member
        .send('一時VCが上限まで作られているから、今は部屋を作れないよ。少し待ってね。')
        .catch(() => {});
      return null;
    }

    const template = setup.nameTemplate || '{user}の部屋';
    const name = sanitizeVoiceChannelName(
      renderTemplate(template, {
        user: memberLabel(member),
        username: member.user?.username ?? member.id,
      }),
    );
    const trigger = await fetchChannel(guild, triggerId);
    // 部屋を作る前にID一覧を更新しておく（TTL内は再取得しない）
    await refreshTtsBotUserIds(guild);
    let voice;
    try {
      voice = await guild.channels.create({
        name,
        type: ChannelType.GuildVoice,
        parent: setup.categoryId ?? trigger?.parentId ?? undefined,
        position: positionAfter(trigger),
        userLimit: setup.userLimit || undefined,
        bitrate: setup.bitrate || trigger?.bitrate || undefined,
        permissionOverwrites: voiceAccessOverwrites(guild, setup, trigger, {
          ownerId: member.id,
        }),
        reason: `一時VC作成 (${member.id})`,
      });
    } catch (err) {
      console.error('[temp-channels] 個人部屋の作成に失敗:', err);
      await member
        .send('一時VCを作れなかったよ。Botの権限かカテゴリの上限を確認してね。')
        .catch(() => {});
      return null;
    }

    const record = {
      guildId: guild.id,
      setupTriggerId: triggerId,
      mode: 'owner',
      ownerId: member.id,
      number: null,
      textChannelId: null,
      locked: false,
      accessVersion: 1,
      createdAt: new Date().toISOString(),
    };
    state().tempVoices[voice.id] = record;
    save();

    if (setup.pairedText) {
      try {
        const text = await createPairedText(guild, setup, voice, [member.id]);
        record.textChannelId = text.id;
        save();
      } catch (err) {
        console.error('[temp-channels] 聞き専テキスト作成に失敗:', err);
      }
    }

    try {
      await member.voice.setChannel(voice);
      if (setup.pairedText) {
        notifyTtsStart(guild, voice.id, record.textChannelId);
      }
    } catch (err) {
      // 作成中に切断された等。空の部屋を残さない
      console.error('[temp-channels] 一時VCへの移動に失敗:', err);
      await deleteTempVoice(guild, voice.id, '移動に失敗したため一時VCを削除');
      return null;
    }
    return voice;
  }

  async function handleVoiceJoin(newState) {
    const guild = newState.guild;
    const member = newState.member;
    const channelId = newState.channelId;
    if (!guild || !member || member.user?.bot || !channelId) return;
    if (!allowedGuild(guild.id)) return;

    cancelEmptyCleanup(channelId);

    // 聞き専テキストへの参加者アクセス付与
    const record = state().tempVoices[channelId];
    if (record) {
      const setup = state().voiceSetups[record.setupTriggerId];
      await ensureRecordPairedText(guild, channelId, record, setup).catch((err) =>
        console.error('[temp-channels] 聞き専テキスト作成に失敗:', err),
      );
      await grantTextAccess(guild, setup, record.textChannelId, member.id);
      if (setup?.pairedText) {
        notifyTtsStart(guild, channelId, record.textChannelId);
      }
      if (record.mode === 'overflow') {
        await reconcileOverflow(guild, record.setupTriggerId);
      }
      return;
    }

    const setup = state().voiceSetups[channelId];
    if (!setup || setup.guildId !== guild.id) return;

    if (setup.mode === 'owner') {
      await withLock(`owner-room:${channelId}:${member.id}`, () =>
        createOwnerRoom(guild, channelId, setup, member),
      );
    } else {
      const base = await fetchChannel(guild, channelId);
      if (base) {
        await ensureBasePairedText(guild, channelId, setup, base).catch((err) =>
          console.error('[temp-channels] 聞き専テキスト作成に失敗:', err),
        );
        await grantTextAccess(guild, setup, setup.baseTextChannelId, member.id);
        if (setup.pairedText) {
          notifyTtsStart(guild, channelId, setup.baseTextChannelId);
        }
      }
      await reconcileOverflow(guild, channelId);
    }
  }

  async function handleVoiceLeave(oldState) {
    const guild = oldState.guild;
    const member = oldState.member;
    const channelId = oldState.channelId;
    if (!guild || !member || member.user?.bot || !channelId) return;
    if (!allowedGuild(guild.id)) return;

    const record = state().tempVoices[channelId];
    if (record) {
      const setup = state().voiceSetups[record.setupTriggerId];
      const channel = await fetchChannel(guild, channelId);
      const humans = channel ? humanMembers(channel) : [];

      if (record.mode === 'owner') {
        if (humans.length === 0) {
          notifyTtsStop(guild.id, channelId);
          await scheduleEmptyCleanup(guild, channelId);
          return;
        }
        await revokeTextAccess(guild, setup, record.textChannelId, member.id);
        if (record.ownerId === member.id) {
          const nextOwner = humans[0];
          record.ownerId = nextOwner.id;
          save();
          await applyVoiceAccess(guild, record.setupTriggerId, setup ?? {}, channelId, record);
          await grantTextAccess(guild, setup, record.textChannelId, nextOwner.id);
          if (record.textChannelId) {
            const text = await fetchChannel(guild, record.textChannelId);
            await text
              ?.send(`👑 所有者が抜けたから、<@${nextOwner.id}> がこの部屋の所有者になったよ。`)
              .catch(() => {});
          }
        }
        return;
      }

      // overflow の増設分から抜けた場合
      await revokeTextAccess(guild, setup, record.textChannelId, member.id);
      if (humans.length === 0) {
        // 空きとして残る場合でも読み上げは止める
        notifyTtsStop(guild.id, channelId);
      }
      await reconcileOverflow(guild, record.setupTriggerId);
      return;
    }

    const setup = state().voiceSetups[channelId];
    if (setup && setup.mode === 'overflow') {
      await revokeTextAccess(guild, setup, setup.baseTextChannelId, member.id);
      const base = await fetchChannel(guild, channelId);
      if (!base || humanMembers(base).length === 0) {
        notifyTtsStop(guild.id, channelId);
      }
      await reconcileOverflow(guild, channelId);
    }
  }

  async function handleVoiceStateUpdate(oldState, newState) {
    try {
      // メンバーがキャッシュに無い場合は取得を試みる
      for (const voiceState of [oldState, newState]) {
        if (!voiceState.member && voiceState.guild && voiceState.id) {
          voiceState.member = await voiceState.guild.members
            .fetch(voiceState.id)
            .catch(() => null);
        }
      }
      if (oldState.channelId && oldState.channelId !== newState.channelId) {
        await handleVoiceLeave(oldState);
      }
      if (newState.channelId && oldState.channelId !== newState.channelId) {
        await handleVoiceJoin(newState);
      }
    } catch (err) {
      console.error('[temp-channels] voiceStateUpdate の処理に失敗:', err);
    }
  }

  async function handleVoiceSetup(interaction) {
    if (!isChannelAdmin(interaction.member)) {
      return replyEphemeral(interaction, '設定は管理者（チャンネルの管理権限）だけができるよ。');
    }
    const guild = interaction.guild;
    const channel = interaction.options.getChannel('channel');
    if (channel.type !== ChannelType.GuildVoice) {
      return replyEphemeral(interaction, '入口はボイスチャンネルを指定してね。');
    }
    const mode = interaction.options.getString('mode');
    const category =
      interaction.options.getChannel('category') ??
      (channel.parent?.type === ChannelType.GuildCategory ? channel.parent : null);

    const needed = [[P.ManageChannels, 'チャンネルの管理']];
    if (mode === 'owner') needed.push([P.MoveMembers, 'メンバーを移動']);
    const missing = missingBotPermissions(guild, category, needed);
    if (missing.length) {
      return replyEphemeral(
        interaction,
        `Botに権限が足りないよ: ${missing.join('、')}。サーバー設定でBotのロールに付けてからもう一度試してね。`,
      );
    }

    const allowedRole = interaction.options.getRole?.('allowed_role') ?? null;
    const staffRole = interaction.options.getRole?.('staff_role') ?? null;
    const access =
      interaction.options.getString('access') ?? (allowedRole ? 'role' : 'inherit');
    if (access === 'role' && !allowedRole) {
      return replyEphemeral(
        interaction,
        'access が「指定ロールだけ」のときは allowed_role も指定してね。',
      );
    }
    if (allowedRole?.id === guild.roles.everyone.id) {
      return replyEphemeral(
        interaction,
        'allowed_role に @everyone は指定できないよ。全員入れるなら access を「全員」にしてね。',
      );
    }
    if (staffRole?.id === guild.roles.everyone.id) {
      return replyEphemeral(interaction, 'staff_role に @everyone は指定できないよ。');
    }
    const bitrateKbps = interaction.options.getInteger('bitrate');

    const previous = state().voiceSetups[channel.id];
    const setup = {
      guildId: guild.id,
      mode,
      categoryId: category?.id ?? null,
      access,
      allowedRoleId: allowedRole?.id ?? null,
      staffRoleId: staffRole?.id ?? null,
      pairedText: interaction.options.getBoolean('paired_text') ?? true,
      textVisibility: interaction.options.getString('text_visibility') ?? 'participants',
      nameTemplate: interaction.options.getString('name_template'),
      userLimit:
        interaction.options.getInteger('user_limit') ??
        (mode === 'overflow' ? channel.userLimit || 0 : 0),
      maxRooms: interaction.options.getInteger('max_rooms') ?? 20,
      bitrate: bitrateKbps ? bitrateKbps * 1000 : null,
      accessVersion: 1,
      baseTextChannelId: previous?.baseTextChannelId ?? null,
      createdBy: interaction.user.id,
      createdAt: previous?.createdAt ?? new Date().toISOString(),
    };
    state().voiceSetups[channel.id] = setup;
    save();

    // 聞き専テキスト（入口VC分）の付け外し
    if (mode === 'overflow' && setup.pairedText) {
      await ensureBasePairedText(guild, channel.id, setup, channel).catch((err) =>
        console.error('[temp-channels] 聞き専テキスト作成に失敗:', err),
      );
      await reconcileOverflow(guild, channel.id);
    } else if (setup.baseTextChannelId) {
      notifyTtsStop(guild.id, channel.id);
      const text = await fetchChannel(guild, setup.baseTextChannelId);
      await text?.delete('一時VC設定の変更により聞き専テキストを削除').catch(() => {});
      setup.baseTextChannelId = null;
      save();
    }
    if (!setup.pairedText) {
      // 聞き専なしに変えたら既存の部屋の自動読み上げも止める
      for (const [voiceId] of tempVoicesForSetup(channel.id)) {
        notifyTtsStop(guild.id, voiceId);
      }
    }
    // 既存の部屋にも新しい access 設定を反映する
    for (const [voiceId, record] of tempVoicesForSetup(channel.id)) {
      await applyVoiceAccess(guild, channel.id, setup, voiceId, record);
    }
    if (setup.pairedText) {
      await syncPairedTextVisibility(guild, channel.id, setup);
    }

    const modeText =
      mode === 'owner'
        ? `<#${channel.id}> に入ると、その人の名前の部屋が作られて移動するよ。全員抜けると部屋は消えるよ。`
        : `<#${channel.id}> に人が入ったら、空きの増設VCを用意するよ。誰もいなくなれば増設分は消えるよ。`;
    const accessText = {
      inherit: '入れる人は入口VCと同じ権限設定を引き継ぐよ。',
      role: `入れるのは <@&${setup.allowedRoleId}> だけだよ。`,
      everyone: '誰でも入れるよ。',
      private: '入れるのは部屋の所有者だけだよ。',
    }[setup.access];
    const staffText = setup.staffRoleId
      ? `担当ロール <@&${setup.staffRoleId}> は鍵付きでも入れて操作もできるよ。`
      : '';
    const textText = setup.pairedText
      ? `聞き専テキストもセットで作るよ（見られる人: ${setup.textVisibility === 'everyone' ? 'VCに入れる人全員' : 'VC参加者だけ'}）。`
      : '聞き専テキストは作らないよ。';
    return replyEphemeral(
      interaction,
      `${previous ? '設定を更新したよ。' : '設定したよ。'}\n${modeText}\n${accessText}${staffText}\n${textText}`,
    );
  }

  async function handleVoiceDisable(interaction) {
    if (!isChannelAdmin(interaction.member)) {
      return replyEphemeral(interaction, '解除は管理者（チャンネルの管理権限）だけができるよ。');
    }
    const guild = interaction.guild;
    const channel = interaction.options.getChannel('channel');
    const setup = state().voiceSetups[channel.id];
    if (!setup || setup.guildId !== guild.id) {
      return replyEphemeral(interaction, 'そのチャンネルには一時VCの設定が無いよ。');
    }
    delete state().voiceSetups[channel.id];
    save();
    notifyTtsStop(guild.id, channel.id);

    if (setup.baseTextChannelId) {
      const text = await fetchChannel(guild, setup.baseTextChannelId);
      await text?.delete('一時VC設定の解除により聞き専テキストを削除').catch(() => {});
    }
    // 空の増設分はすぐ片付け、使用中の部屋は空になった時点で消える
    // （記録が残っている間は handleVoiceLeave が掃除する）
    let kept = 0;
    for (const [channelId] of tempVoicesForSetup(channel.id)) {
      const voice = await fetchChannel(guild, channelId);
      if (!voice || humanMembers(voice).length === 0) {
        await deleteTempVoice(guild, channelId, '一時VC設定の解除により削除');
      } else {
        kept += 1;
        notifyTtsStop(guild.id, channelId);
      }
    }
    return replyEphemeral(
      interaction,
      `設定を解除したよ。${kept ? `使用中の部屋が${kept}件あるから、空になった時点で片付けるよ。` : ''}`,
    );
  }

  async function handleVoiceStatus(interaction) {
    if (!isChannelAdmin(interaction.member)) {
      return replyEphemeral(interaction, '一覧を見られるのは管理者だけだよ。');
    }
    const setups = setupsInGuild(interaction.guildId);
    if (!setups.length) {
      return replyEphemeral(
        interaction,
        '一時VCの設定はまだ無いよ。`/temp-voice setup` で入口を設定してね。',
      );
    }
    const lines = ['**一時VCの設定**'];
    for (const [triggerId, setup] of setups) {
      const rooms = tempVoicesForSetup(triggerId);
      const accessLabel = {
        inherit: '入口VCと同じ',
        role: `<@&${setup.allowedRoleId}>だけ`,
        everyone: '全員',
        private: '所有者だけ',
      }[setup.access ?? 'inherit'];
      lines.push(
        `- <#${triggerId}>: ${setup.mode === 'owner' ? '個人部屋' : '増設'} / 入れる人 ${accessLabel}${setup.staffRoleId ? ` / 担当 <@&${setup.staffRoleId}>` : ''}${setup.bitrate ? ` / ${Math.round(setup.bitrate / 1000)}kbps` : ''} / 聞き専テキスト${setup.pairedText ? `あり（${setup.textVisibility === 'everyone' ? 'VCに入れる人全員' : '参加者だけ'}）` : 'なし'} / 稼働中 ${rooms.length}部屋`,
      );
      for (const [channelId, record] of rooms.slice(0, 10)) {
        lines.push(
          `  - <#${channelId}>${record.ownerId ? ` 所有者 <@${record.ownerId}>` : ''}${record.textChannelId ? ` 聞き専 <#${record.textChannelId}>` : ''}`,
        );
      }
    }
    return replyEphemeral(interaction, lines.join('\n').slice(0, 1900));
  }

  // 所有者操作（rename / lock / unlock / limit / owner）
  async function handleVoiceOwnerCommand(interaction, subcommand) {
    const guild = interaction.guild;
    const voiceChannelId = interaction.member?.voice?.channelId;
    const record = voiceChannelId ? state().tempVoices[voiceChannelId] : null;
    if (!record || record.mode !== 'owner' || record.guildId !== guild.id) {
      return replyEphemeral(
        interaction,
        'この操作は、参加中の個人部屋（入口VCから作られた部屋）の中でだけ使えるよ。',
      );
    }
    const setup = state().voiceSetups[record.setupTriggerId];
    const isStaff = setup?.staffRoleId && hasRole(interaction.member, setup.staffRoleId);
    if (
      record.ownerId !== interaction.user.id &&
      !isChannelAdmin(interaction.member) &&
      !isStaff
    ) {
      return replyEphemeral(
        interaction,
        `この部屋の所有者は <@${record.ownerId}> だよ。操作できるのは所有者と管理者${setup?.staffRoleId ? 'と担当ロール' : ''}だけだよ。`,
      );
    }
    const channel = await fetchChannel(guild, voiceChannelId);
    if (!channel) {
      return replyEphemeral(interaction, '部屋が見つからないよ。');
    }

    try {
      if (subcommand === 'rename') {
        const name = sanitizeVoiceChannelName(interaction.options.getString('name'));
        await channel.setName(name);
        if (record.textChannelId) {
          const text = await fetchChannel(guild, record.textChannelId);
          await text
            ?.setName(pairedTextChannelName(name))
            .catch(() => {});
        }
        return replyEphemeral(interaction, `部屋名を「${name}」にしたよ。`);
      }
      if (subcommand === 'lock') {
        record.locked = true;
        save();
        await applyVoiceAccess(guild, record.setupTriggerId, setup ?? {}, voiceChannelId, record);
        if (setup) await syncPairedTextVisibility(guild, record.setupTriggerId, setup);
        return replyEphemeral(interaction, '鍵をかけたよ。今いる人以外は入れないよ。');
      }
      if (subcommand === 'unlock') {
        record.locked = false;
        save();
        await applyVoiceAccess(guild, record.setupTriggerId, setup ?? {}, voiceChannelId, record);
        if (setup) await syncPairedTextVisibility(guild, record.setupTriggerId, setup);
        return replyEphemeral(interaction, '鍵を外したよ。設定どおり入れるようになったよ。');
      }
      if (subcommand === 'limit') {
        const number = interaction.options.getInteger('number');
        await channel.setUserLimit(number);
        return replyEphemeral(
          interaction,
          number === 0 ? '人数上限を無制限にしたよ。' : `人数上限を${number}人にしたよ。`,
        );
      }
      if (subcommand === 'owner') {
        const target = interaction.options.getUser('user');
        if (target.bot) return replyEphemeral(interaction, 'Botには渡せないよ。');
        const inRoom = humanMembers(channel).some((member) => member.id === target.id);
        if (!inRoom) {
          return replyEphemeral(interaction, '新しい所有者は同じ部屋にいる人を指定してね。');
        }
        record.ownerId = target.id;
        save();
        await applyVoiceAccess(guild, record.setupTriggerId, setup ?? {}, voiceChannelId, record);
        await grantTextAccess(guild, setup, record.textChannelId, target.id);
        if (record.textChannelId) {
          const text = await fetchChannel(guild, record.textChannelId);
          await text
            ?.send(`👑 <@${target.id}> がこの部屋の所有者になったよ。`)
            .catch(() => {});
        }
        return replyEphemeral(interaction, `所有者を <@${target.id}> に渡したよ。`);
      }
    } catch (err) {
      console.error(`[temp-channels] /temp-voice ${subcommand} に失敗:`, err);
      return replyEphemeral(
        interaction,
        '操作できなかったよ。チャンネル名の変更はDiscord側で回数制限があるから、少し待って試してね。',
      );
    }
    return undefined;
  }

  // ------------------------------------------------------------------
  // イベント振り分け・起動時整合
  // ------------------------------------------------------------------

  async function handleInteraction(interaction) {
    try {
      if (!interaction.guildId || !allowedGuild(interaction.guildId)) return;

      if (interaction.isButton?.()) {
        const [kind, action, id] = String(interaction.customId).split(':');
        if (kind !== 'ticket') return;
        if (action === 'create') return await handleTicketCreate(interaction, id);
        if (action === 'close') return await handleTicketCloseButton(interaction, id);
        if (action === 'claim') return await handleTicketClaim(interaction, id);
        return undefined;
      }

      if (interaction.isModalSubmit?.()) {
        const [kind, action, id] = String(interaction.customId).split(':');
        if (kind !== 'ticket' || action !== 'close-modal') return undefined;
        const ticket = state().tickets[id];
        if (!ticket || ticket.guildId !== interaction.guildId) {
          return replyEphemeral(interaction, 'このチケットはもう閉じているみたい。');
        }
        if (
          interaction.user.id !== ticket.openerId &&
          !isTicketStaff(interaction.member, ticket)
        ) {
          return replyEphemeral(interaction, '閉じられるのは作成者と管理者・担当だけだよ。');
        }
        const channel = await fetchChannel(interaction.guild, id);
        if (!channel) {
          return replyEphemeral(interaction, 'チケットチャンネルが見つからないよ。');
        }
        const reason = interaction.fields.getTextInputValue('reason')?.trim() || null;
        return await closeTicket(interaction, channel, ticket, reason);
      }

      if (!interaction.isChatInputCommand?.()) return undefined;
      // 自分のコマンド以外は素通りさせる。他機能のサブコマンドなし
      // コマンド（/pomodoro 等）で getSubcommand() を呼ぶと例外になり、
      // catch のエラー返信が interaction を消費してしまうため、
      // コマンド名の確認を先に行う。
      if (
        interaction.commandName !== 'ticket' &&
        interaction.commandName !== 'temp-voice'
      ) {
        return undefined;
      }
      const subcommand = interaction.options.getSubcommand(false);

      if (interaction.commandName === 'ticket') {
        if (subcommand === 'panel') return await handleTicketPanel(interaction);
        if (subcommand === 'close') return await handleTicketCloseCommand(interaction);
        if (subcommand === 'add') return await handleTicketAddRemove(interaction, true);
        if (subcommand === 'remove') return await handleTicketAddRemove(interaction, false);
        if (subcommand === 'status') return await handleTicketStatus(interaction);
      }
      if (interaction.commandName === 'temp-voice') {
        if (subcommand === 'setup') return await handleVoiceSetup(interaction);
        if (subcommand === 'disable') return await handleVoiceDisable(interaction);
        if (subcommand === 'status') return await handleVoiceStatus(interaction);
        return await handleVoiceOwnerCommand(interaction, subcommand);
      }
      return undefined;
    } catch (err) {
      console.error('[temp-channels] interaction の処理に失敗:', err);
      if (interaction.isRepliable?.() && !interaction.replied && !interaction.deferred) {
        await replyEphemeral(
          interaction,
          '処理に失敗したよ。少し待ってからもう一度試してね。',
        ).catch(() => {});
      }
      return undefined;
    }
  }

  async function handleChannelDelete(channel) {
    try {
      const guild = channel.guild;
      if (!guild || !allowedGuild(guild.id)) return;

      if (state().tickets[channel.id]) {
        delete state().tickets[channel.id];
        save();
        return;
      }
      const record = state().tempVoices[channel.id];
      if (record) {
        // 一時VCが手動で消されたら聞き専テキストも片付ける
        await deleteTempVoice(guild, channel.id, '一時VCが削除されたため聞き専テキストも削除');
        if (record.mode === 'overflow') {
          await reconcileOverflow(guild, record.setupTriggerId);
        }
        return;
      }
      // 聞き専テキストだけ消された場合は記録から外す（次回参加時に作り直す）
      for (const [voiceId, record] of Object.entries(state().tempVoices)) {
        if (record.textChannelId === channel.id) {
          record.textChannelId = null;
          save();
          notifyTtsStop(guild.id, voiceId);
        }
      }
      const setup = state().voiceSetups[channel.id];
      if (setup) {
        // 入口VC自体が消えたら設定を解除し、空の増設分・聞き専を片付ける
        notifyTtsStop(guild.id, channel.id);
        delete state().voiceSetups[channel.id];
        save();
        if (setup.baseTextChannelId) {
          const text = await fetchChannel(guild, setup.baseTextChannelId);
          await text?.delete('入口VCが削除されたため聞き専テキストも削除').catch(() => {});
        }
        for (const [voiceId] of tempVoicesForSetup(channel.id)) {
          const voice = await fetchChannel(guild, voiceId);
          if (!voice || humanMembers(voice).length === 0) {
            await deleteTempVoice(guild, voiceId, '入口VCが削除されたため一時VCも削除');
          }
        }
      }
      for (const [triggerId, setupRecord] of Object.entries(state().voiceSetups)) {
        if (setupRecord.baseTextChannelId === channel.id) {
          setupRecord.baseTextChannelId = null;
          save();
          notifyTtsStop(guild.id, triggerId);
        }
      }
    } catch (err) {
      console.error('[temp-channels] channelDelete の処理に失敗:', err);
    }
  }

  async function handleGuildMemberRemove(member) {
    try {
      const guild = member.guild;
      if (!guild || !allowedGuild(guild.id)) return;
      for (const [channelId, ticket] of Object.entries(state().tickets)) {
        if (ticket.guildId === guild.id && ticket.openerId === member.id) {
          const channel = await fetchChannel(guild, channelId);
          await channel
            ?.send('⚠️ チケットの作成者がサーバーを退出したよ。対応が終わったら閉じてね。')
            .catch(() => {});
        }
      }
    } catch (err) {
      console.error('[temp-channels] guildMemberRemove の処理に失敗:', err);
    }
  }

  // 起動時・参加時に、記録と実際のチャンネルの食い違いを直す
  async function reconcileGuild(guild) {
    if (!guild || !allowedGuild(guild.id)) return;
    // 再起動整合の前にTTS Bot ID一覧を取り直し、既存部屋へ追随させる
    await refreshTtsBotUserIds(guild, { force: true });
    try {
      await registerCommands(guild.id);
    } catch (err) {
      console.error(`[temp-channels] ギルドコマンド登録に失敗 (${guild.id}):`, err);
    }

    // パネル: メッセージが消えていれば記録も消す
    // （一時的なAPIエラーでは消さない）
    for (const [panelId, panel] of Object.entries(state().panels)) {
      if (panel.guildId !== guild.id) continue;
      if (await channelDefinitelyMissing(guild, panel.channelId)) {
        delete state().panels[panelId];
        save();
        continue;
      }
      // 消えたカテゴリ・担当ロールへの参照は外す
      if (panel.categoryId && (await channelDefinitelyMissing(guild, panel.categoryId))) {
        panel.categoryId = null;
        save();
      }
      if (panel.staffRoleId && guild.roles?.cache && !guild.roles.cache.get(panel.staffRoleId)) {
        panel.staffRoleId = null;
        save();
      }
      const channel = await fetchChannel(guild, panel.channelId);
      if (channel && panel.messageId) {
        const messageMissing = await channel.messages
          .fetch(panel.messageId)
          .then(() => false)
          .catch((err) => err?.code === 10008); // Unknown Message
        if (messageMissing) {
          delete state().panels[panelId];
          save();
        }
      }
    }

    // チケット: チャンネルが消えていれば記録も消す
    for (const [channelId, ticket] of Object.entries(state().tickets)) {
      if (ticket.guildId !== guild.id) continue;
      if (await channelDefinitelyMissing(guild, channelId)) {
        delete state().tickets[channelId];
        save();
      }
    }

    // 一時VC: 消えた部屋の記録掃除、空の個人部屋の削除、増設の整合
    for (const [channelId, record] of Object.entries(state().tempVoices)) {
      if (record.guildId !== guild.id) continue;
      if (await channelDefinitelyMissing(guild, channelId)) {
        await deleteTempVoice(guild, channelId, '一時VCが見つからないため記録を削除');
        continue;
      }
      const channel = await fetchChannel(guild, channelId);
      if (channel && record.mode === 'owner' && humanMembers(channel).length === 0) {
        await scheduleEmptyCleanup(guild, channelId);
      }
      // 再起動後も読み上げを追随させる（使用中なら開始、空なら停止）
      const setup = state().voiceSetups[record.setupTriggerId];
      if (channel && humanMembers(channel).length > 0 && setup?.pairedText) {
        notifyTtsStart(guild, channelId, record.textChannelId);
      } else if (channel && humanMembers(channel).length === 0) {
        notifyTtsStop(guild.id, channelId);
      }
    }
    for (const [triggerId, setup] of setupsInGuild(guild.id)) {
      if (setup.categoryId && (await channelDefinitelyMissing(guild, setup.categoryId))) {
        setup.categoryId = null;
        save();
      }
      const base = await fetchChannel(guild, triggerId);
      if (!base) continue;
      if (setup.mode === 'overflow') {
        await ensureBasePairedText(guild, triggerId, setup, base).catch((err) =>
          console.error('[temp-channels] 聞き専テキスト作成に失敗:', err),
        );
        if (humanMembers(base).length > 0 && setup.pairedText) {
          notifyTtsStart(guild, triggerId, setup.baseTextChannelId);
        } else if (humanMembers(base).length === 0) {
          notifyTtsStop(guild.id, triggerId);
        }
        await reconcileOverflow(guild, triggerId);
      }
      // access 導入前の設定・部屋は、入口VCの権限を引き継ぐ形に修理する
      // （Bot製VCに管理者しか入れなかった問題への対処。一度だけ実行）
      const rooms = tempVoicesForSetup(triggerId);
      if (setup.accessVersion !== 1 || rooms.some(([, record]) => record.accessVersion !== 1)) {
        for (const [voiceId, record] of rooms) {
          await applyVoiceAccess(guild, triggerId, setup, voiceId, record);
        }
        await syncPairedTextVisibility(guild, triggerId, setup);
        setup.accessVersion = 1;
        save();
      }
    }
  }

  async function onReady() {
    for (const guild of collectionValues(client.guilds?.cache)) {
      await reconcileGuild(guild);
    }
    console.log('[temp-channels] 一時チャンネル機能を有効化しました');
  }

  const onInteractionCreate = (interaction) => {
    handleInteraction(interaction);
  };
  const onVoiceStateUpdate = (oldState, newState) => {
    handleVoiceStateUpdate(oldState, newState);
  };
  const onChannelDelete = (channel) => {
    handleChannelDelete(channel);
  };
  const onGuildCreate = (guild) => {
    reconcileGuild(guild).catch((err) =>
      console.error('[temp-channels] guildCreate の処理に失敗:', err),
    );
  };
  const onGuildMemberRemove = (member) => {
    handleGuildMemberRemove(member);
  };

  function start() {
    if (started) return;
    started = true;
    store.load();
    client.on('interactionCreate', onInteractionCreate);
    client.on('voiceStateUpdate', onVoiceStateUpdate);
    client.on('channelDelete', onChannelDelete);
    client.on('guildCreate', onGuildCreate);
    client.on('guildMemberRemove', onGuildMemberRemove);
    if (typeof client.isReady === 'function' && client.isReady()) {
      onReady().catch((err) =>
        console.error('[temp-channels] 起動処理で予期しないエラー:', err),
      );
    } else {
      client.once('clientReady', () => {
        onReady().catch((err) =>
          console.error('[temp-channels] 起動処理で予期しないエラー:', err),
        );
      });
    }
  }

  function stop() {
    for (const timer of deletionTimers.values()) clearTimeout(timer);
    deletionTimers.clear();
    client.off?.('interactionCreate', onInteractionCreate);
    client.off?.('voiceStateUpdate', onVoiceStateUpdate);
    client.off?.('channelDelete', onChannelDelete);
    client.off?.('guildCreate', onGuildCreate);
    client.off?.('guildMemberRemove', onGuildMemberRemove);
    started = false;
  }

  return {
    start,
    stop,
    // 他機能向け照会口（生成部屋の有無・聞き専テキストID）
    getTempVoiceRoom,
    listTempVoiceRooms,
    // テスト・確認用
    handleInteraction,
    handleVoiceStateUpdate,
    handleChannelDelete,
    reconcileGuild,
    reconcileOverflow,
    ttsLink,
    get state() {
      return store.state;
    },
    store,
  };
}
