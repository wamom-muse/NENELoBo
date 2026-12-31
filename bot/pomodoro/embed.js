// ポモドーロのセッションEmbed表示（生成・編集・投稿し直し）。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  ActionRowBuilder,
  ButtonBuilder,
  ButtonStyle,
  EmbedBuilder,
} from 'discord.js';
import {
  PHASE_LABELS,
  formatRemainingMs,
} from './logic.js';

export const PHASE_COLORS = {
  work: 0xe74c3c,
  break: 0x2ecc71,
  long_break: 0x3498db,
  paused: 0x95a5a6,
  done: 0xf1c40f,
  stopped: 0x7f8c8d,
};

const BUTTON_ACTIONS = ['pause', 'resume', 'skip', 'stop'];

export function collectionValues(collection) {
  if (!collection) return [];
  if (Array.isArray(collection)) return collection;
  if (typeof collection.values === 'function') return [...collection.values()];
  return [];
}

export function createPomodoroEmbed(ctx) {
  const { client, logger, nowFn, save, expEnabledFor } = ctx;

  function sanitizeDisplayName(name) {
    return String(name ?? '')
      .replaceAll('@', '@\u200b')
      .replace(/([\\`*_~|>])/g, '\\$1')
      .slice(0, 40);
  }

  // ---- 表示 ----

  function buildEmbed(session, { finished = null } = {}) {
    const now = nowFn();
    const label = PHASE_LABELS[session.phase];
    let title;
    let color;
    let statusLine;
    if (finished === 'done') {
      title = '🍅 ポモドーロ完了';
      color = PHASE_COLORS.done;
      statusLine = `全${session.cycles}サイクル完了。おつかれさま！`;
    } else if (finished === 'stopped') {
      title = '🍅 ポモドーロ終了';
      color = PHASE_COLORS.stopped;
      statusLine = `${label}（${session.cycle}/${session.cycles}サイクル目）の途中で終了したよ。`;
    } else if (session.paused) {
      title = `🍅 ポモドーロ一時停止中（${label} ${session.cycle}/${session.cycles}）`;
      color = PHASE_COLORS.paused;
      statusLine = `残り ${formatRemainingMs(session.remainingMs ?? 0)} で止まってるよ。`;
    } else {
      title = `🍅 ${label}中（${session.cycle}/${session.cycles}サイクル目）`;
      color = PHASE_COLORS[session.phase];
      const endsSec = Math.floor(session.endsAt / 1000);
      statusLine = `残り <t:${endsSec}:R>（終了 <t:${endsSec}:T>）`;
    }

    const soundLine =
      session.sound === 'none'
        ? 'なし（テキスト通知だけ）'
        : `鳩時計（音量${session.volumePercent}%）`;
    const embed = new EmbedBuilder()
      .setTitle(title)
      .setColor(color)
      .setDescription(statusLine);
    if (!finished && expEnabledFor(session.guildId)) {
      embed.addFields({
        name: '完遂EXP',
        value: 'あり（休憩中の🙋チェックインと集中滞在で判定）',
        inline: true,
      });
    }
    return embed
      .addFields(
        {
          name: '設定',
          value:
            `集中${session.workMinutes}分 / 休憩${session.breakMinutes}分 / ` +
            `長休憩${session.longBreakMinutes}分 × ${session.cycles}サイクル`,
          inline: true,
        },
        { name: '音', value: soundLine, inline: true },
        {
          name: 'ステータス表示',
          value: session.channelStatus === false ? 'なし' : 'VCに表示中',
          inline: true,
        },
        {
          name: '場所',
          value: `<#${session.voiceChannelId}>（開始: <@${session.startedBy}>）`,
          inline: true,
        },
      )
      .setFooter({
        text: '操作は同じVCのメンバーだけ（停止は開始者・管理者も可）',
      })
      .setTimestamp(now);
  }

  function buildButtons(session) {
    const button = (action, label, style) =>
      new ButtonBuilder()
        .setCustomId(`pomodoro:${action}:${session.voiceChannelId}`)
        .setLabel(label)
        .setStyle(style);
    const buttons = session.paused
      ? [button('resume', '再開', ButtonStyle.Primary)]
      : [button('pause', '一時停止', ButtonStyle.Secondary)];
    buttons.push(
      button('skip', 'スキップ', ButtonStyle.Secondary),
      button('stop', '終了', ButtonStyle.Danger),
    );
    return [new ActionRowBuilder().addComponents(buttons)];
  }

  function embedPayload(session, options = {}) {
    return {
      embeds: [buildEmbed(session, options)],
      components: options.finished ? [] : buildButtons(session),
      allowedMentions: { parse: [] },
    };
  }

  async function fetchTextChannel(channelId) {
    if (!channelId) return null;
    const cached = client.channels?.cache?.get?.(channelId);
    if (cached) return cached;
    try {
      return (await client.channels?.fetch?.(channelId)) ?? null;
    } catch {
      return null;
    }
  }

  // Embedメッセージを編集する。消えていたら投稿し直して messageId を更新。
  async function refreshEmbedMessage(session, options = {}) {
    const channel = await fetchTextChannel(session.textChannelId);
    if (!channel?.send) return false;
    if (session.messageId && channel.messages?.fetch) {
      try {
        const message = await channel.messages.fetch(session.messageId);
        await message.edit(embedPayload(session, options));
        return true;
      } catch {
        /* 消えている・編集できない場合は投稿し直す */
      }
    }
    try {
      const message = await channel.send(embedPayload(session, options));
      if (!options.finished) {
        session.messageId = message.id;
        save();
      }
      return true;
    } catch (err) {
      logger.warn?.('[pomodoro] Embedの投稿・編集に失敗:', err?.message ?? err);
      return false;
    }
  }

  return { buildButtons, buildEmbed, embedPayload, fetchTextChannel, refreshEmbedMessage, sanitizeDisplayName };
}
