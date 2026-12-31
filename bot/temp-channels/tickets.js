// チケット（パネル・作成・クローズ・トランスクリプト）。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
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
import {
  formatTranscript,
  ticketChannelName,
} from './logic.js';
import { collectionValues, hasRole, isChannelAdmin, memberLabel } from './helpers.js';

const P = PermissionFlagsBits;

export function createTempChannelTickets(ctx) {
  const { client, state, save, withLock, replyEphemeral, fetchChannel } = ctx;
  const missingBotPermissions = (...args) => ctx.missingBotPermissions(...args);
  const botOverwrites = (...args) => ctx.botOverwrites(...args);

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

  return {
    isTicketStaff,
    handleTicketPanel,
    handleTicketCreate,
    fetchTranscriptMessages,
    closeTicket,
    ticketFromInteraction,
    handleTicketCloseCommand,
    handleTicketCloseButton,
    handleTicketClaim,
    handleTicketAddRemove,
    handleTicketStatus,
  };
}
