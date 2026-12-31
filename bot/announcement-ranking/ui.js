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
import { ACTION_KEYS, ACTION_LABELS, EVENT_NAME } from './logic.js';

export const TARGETS = {
  announcementChannel: {
    label: 'お知らせ投稿先チャンネル',
    kind: 'channel',
    channelTypes: [ChannelType.GuildText, ChannelType.GuildAnnouncement],
  },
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
  rankingResultChannel: {
    label: `${EVENT_NAME} リザルトチャンネル`,
    kind: 'channel',
    channelTypes: [ChannelType.GuildText, ChannelType.GuildAnnouncement],
  },
  rankingBoardChannel: {
    label: `${EVENT_NAME} ボードチャンネル`,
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

function onOff(enabled) {
  return enabled ? 'ON' : 'OFF';
}

export function buildSettingsPanel(settings, selectedTarget = null, note = null) {
  const embed = new EmbedBuilder()
    .setTitle('お知らせ連動設定')
    .setDescription(
      '連動アクションを選ぶとON/OFFが切り替わるよ。'
      + 'チャンネルは下のセレクトから変更できる。'
      + (note ? `\n\n${note}` : ''),
    )
    .addFields(
      {
        name: `${ACTION_LABELS.announcement}: ${onOff(settings.announcement.enabled)}`,
        value: `投稿先 ${channelText(settings.announcement.channelId)}（メンションなし）`,
      },
      {
        name: `${ACTION_LABELS.dm}: ${onOff(settings.dm?.enabled !== false)}`,
        value: '購読したメンバーへDMで送る（/notify または購読パネルで各自ON/OFF）',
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
        value: `リザルトチャンネル ${channelText(settings.ranking.resultChannelId)}\n`
          + `ボードチャンネル ${channelText(settings.ranking.boardChannelId)}`,
      },
      {
        name: `${ACTION_LABELS.revival}: ${onOff(settings.revival?.enabled)}`,
        value: '最後の新曲追加から7日後に既存曲を完全ランダムで1曲選び、'
          + '過去の自己ベストを初期順位に入れて開催する',
      },
    );

  const toggleSelect = new StringSelectMenuBuilder()
    .setCustomId('annrank:toggle')
    .setPlaceholder('ON/OFFを切り替えるアクションを選ぶ')
    .addOptions(ACTION_KEYS.map((key) => ({
      label: ACTION_LABELS[key],
      value: key,
      description: `現在 ${onOff(key === 'dm' ? settings.dm?.enabled !== false : settings[key]?.enabled)}`,
    })));

  const targetSelect = new StringSelectMenuBuilder()
    .setCustomId('annrank:target')
    .setPlaceholder('チャンネルを変更する項目を選ぶ')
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
  }

  components.push(new ActionRowBuilder().addComponents(
    new ButtonBuilder()
      .setCustomId('annrank:dm-panel')
      .setLabel('DM購読パネルをお知らせチャンネルへ投稿')
      .setStyle(ButtonStyle.Secondary),
  ));

  return { embeds: [embed], components };
}

/** お知らせチャンネルへ置くDM購読パネル。再投稿しても同じボタンで動く。 */
export function buildDmSubscribePanel() {
  return {
    content: '🔔 お知らせDM通知\n'
      + 'ゲーム内お知らせをDMで受け取りたい人は下のボタンで購読できるよ。'
      + 'もう一度押すと解除される。ロールは付かないよ。',
    components: [new ActionRowBuilder().addComponents(
      new ButtonBuilder()
        .setCustomId('annrank:dm-toggle')
        .setLabel('DM通知を受け取る / 解除する')
        .setStyle(ButtonStyle.Primary),
    )],
    allowedMentions: { parse: [] },
  };
}

/** /notify の本人向け表示。現在の状態とON/OFFボタン。 */
export function buildNotifyPanel(enabled) {
  return {
    content: enabled
      ? '🔔 お知らせDM通知は **ON** だよ。新しいお知らせをDMで送るね。'
      : '🔕 お知らせDM通知は **OFF** だよ。受け取りたいときはONにしてね。',
    components: [new ActionRowBuilder().addComponents(
      new ButtonBuilder()
        .setCustomId('annrank:dm-on')
        .setLabel('ONにする')
        .setStyle(ButtonStyle.Success)
        .setDisabled(enabled),
      new ButtonBuilder()
        .setCustomId('annrank:dm-off')
        .setLabel('OFFにする')
        .setStyle(ButtonStyle.Secondary)
        .setDisabled(!enabled),
    )],
    allowedMentions: { parse: [] },
  };
}
