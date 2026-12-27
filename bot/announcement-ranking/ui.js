// /announce settings の設定パネル描画。
// セレクトで即保存して再描画する（下書きを持たない）。
import {
  ActionRowBuilder,
  ButtonBuilder,
  ButtonStyle,
  ChannelSelectMenuBuilder,
  ChannelType,
  EmbedBuilder,
  RoleSelectMenuBuilder,
  StringSelectMenuBuilder,
} from 'discord.js';
import { ACTION_KEYS, ACTION_LABELS } from './logic.js';

export const TARGETS = {
  announcementChannel: {
    label: 'お知らせ投稿先チャンネル',
    kind: 'channel',
    channelTypes: [ChannelType.GuildText, ChannelType.GuildAnnouncement],
  },
  mentionRole: { label: 'お知らせメンション先', kind: 'role' },
  broadcastVoice: {
    label: '放送局イベント開催VC',
    kind: 'channel',
    channelTypes: [ChannelType.GuildVoice, ChannelType.GuildStageVoice],
  },
  spoilerChannel: {
    label: 'ネタバレチャンネル',
    kind: 'channel',
    channelTypes: [ChannelType.GuildText, ChannelType.GuildAnnouncement],
  },
  spoilerRole: { label: 'ネタバレロール', kind: 'role' },
  spoilerNoticeChannel: {
    label: 'ネタバレ通知チャンネル',
    kind: 'channel',
    channelTypes: [ChannelType.GuildText, ChannelType.GuildAnnouncement],
  },
  mysekaiChannel: {
    label: 'マイセカイ投稿先チャンネル',
    kind: 'channel',
    channelTypes: [ChannelType.GuildText, ChannelType.GuildAnnouncement],
  },
  rankingChannel: {
    label: 'ランキング投稿先チャンネル',
    kind: 'channel',
    channelTypes: [ChannelType.GuildText, ChannelType.GuildAnnouncement],
  },
};

function channelText(id) {
  return id ? `<#${id}>` : '未設定';
}

function roleText(id) {
  return id ? `<@&${id}>` : '未設定';
}

function mentionText(mention) {
  if (mention?.type === 'role') return roleText(mention.roleId);
  if (mention?.type === 'none') return 'なし';
  return '@here';
}

function onOff(enabled) {
  return enabled ? 'ON' : 'OFF';
}

export function buildSettingsPanel(settings, selectedTarget = null, note = null) {
  const embed = new EmbedBuilder()
    .setTitle('お知らせ連動設定')
    .setDescription(
      '連動アクションを選ぶとON/OFFが切り替わるよ。'
      + '投稿先は下のセレクトから変更できる。'
      + (note ? `\n\n${note}` : ''),
    )
    .addFields(
      {
        name: `${ACTION_LABELS.announcement}: ${onOff(settings.announcement.enabled)}`,
        value: `投稿先 ${channelText(settings.announcement.channelId)} / メンション ${mentionText(settings.announcement.mention)}`,
      },
      {
        name: `${ACTION_LABELS.broadcast}: ${onOff(settings.broadcast.enabled)}`,
        value: `開催VC ${channelText(settings.broadcast.voiceChannelId)}`,
      },
      {
        name: `${ACTION_LABELS.spoiler}: ${onOff(settings.spoiler.enabled)}`,
        value: `チャンネル ${channelText(settings.spoiler.channelId)} / ロール ${roleText(settings.spoiler.roleId)} / 通知 ${channelText(settings.spoiler.noticeChannelId)}`,
      },
      {
        name: `${ACTION_LABELS.mysekai}: ${onOff(settings.mysekai.enabled)}`,
        value: `投稿先 ${channelText(settings.mysekai.channelId)}`,
      },
      {
        name: `${ACTION_LABELS.ranking}: ${onOff(settings.ranking.enabled)}`,
        value: `投稿先 ${channelText(settings.ranking.channelId)}`,
      },
    );

  const toggleSelect = new StringSelectMenuBuilder()
    .setCustomId('annrank:toggle')
    .setPlaceholder('ON/OFFを切り替えるアクションを選ぶ')
    .addOptions(ACTION_KEYS.map((key) => ({
      label: ACTION_LABELS[key],
      value: key,
      description: `現在 ${onOff(settings[key].enabled)}`,
    })));

  const targetSelect = new StringSelectMenuBuilder()
    .setCustomId('annrank:target')
    .setPlaceholder('投稿先・メンション先を変更する項目を選ぶ')
    .addOptions(Object.entries(TARGETS).map(([key, target]) => ({
      label: target.label,
      value: key,
      default: key === selectedTarget,
    })));

  const components = [
    new ActionRowBuilder().addComponents(toggleSelect),
    new ActionRowBuilder().addComponents(targetSelect),
  ];

  const target = selectedTarget ? TARGETS[selectedTarget] : null;
  if (target?.kind === 'channel') {
    components.push(new ActionRowBuilder().addComponents(
      new ChannelSelectMenuBuilder()
        .setCustomId(`annrank:channel:${selectedTarget}`)
        .setPlaceholder(`${target.label}を選ぶ`)
        .setChannelTypes(target.channelTypes),
    ));
  } else if (target?.kind === 'role') {
    components.push(new ActionRowBuilder().addComponents(
      new RoleSelectMenuBuilder()
        .setCustomId(`annrank:role:${selectedTarget}`)
        .setPlaceholder(`${target.label}を選ぶ`),
    ));
    if (selectedTarget === 'mentionRole') {
      components.push(new ActionRowBuilder().addComponents(
        new ButtonBuilder()
          .setCustomId('annrank:mention:here')
          .setLabel('@here にする')
          .setStyle(ButtonStyle.Secondary),
        new ButtonBuilder()
          .setCustomId('annrank:mention:none')
          .setLabel('メンションなしにする')
          .setStyle(ButtonStyle.Secondary),
      ));
    }
  }

  return { embeds: [embed], components };
}
