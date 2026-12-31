// 設定UI・コマンド・ボタン等のインタラクション処理。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  MessageFlags,
  PermissionsBitField,
} from 'discord.js';
import { buildAnnouncementCommands } from './commands.js';
import { canEnableAction } from './store.js';
import {
  TARGETS,
  buildDmSubscribePanel,
  buildNotifyPanel,
  buildSettingsPanel,
} from './ui.js';
import {
  ACTION_LABELS,
  buildMyRankPayload,
  formatMyRank,
  rankingKind,
} from './logic.js';

export function createInteractions(ctx) {
  const { config, logger, nowFn, registerGuildCommandsFn, store, rankingRowsCache, ensureLoaded, fetchChannel } = ctx;
  const maybeSyncDashboard = (...args) => ctx.maybeSyncDashboard(...args);
  const trackDmButtonMessage = (...args) => ctx.trackDmButtonMessage(...args);
  const boardUrl = (...args) => ctx.boardUrl(...args);
  const aggregateForRanking = (...args) => ctx.aggregateForRanking(...args);
  const activeRankings = (...args) => ctx.activeRankings(...args);
  const fetchBoardImage = (...args) => ctx.fetchBoardImage(...args);
  const refreshRankings = (...args) => ctx.refreshRankings(...args);

  // ---- 設定UI / コマンド ----

  function isAdmin(interaction) {
    return Boolean(interaction.member?.permissions
      ?.has(PermissionsBitField.Flags.Administrator));
  }

  function setDestination(settings, target, id) {
    switch (target) {
      case 'announcementChannel':
        settings.announcement.channelId = id;
        break;
      case 'broadcastVoice':
        settings.broadcast.voiceChannelId = id;
        break;
      case 'spoilerChannel':
        settings.spoiler.channelId = id;
        break;
      case 'spoilerRole':
        settings.spoiler.roleId = id;
        break;
      case 'spoilerNoticeChannel':
        settings.spoiler.noticeChannelId = id;
        break;
      case 'mysekaiChannel':
        settings.mysekai.channelId = id;
        break;
      case 'rankingResultChannel':
        settings.ranking.resultChannelId = id;
        break;
      case 'rankingBoardChannel':
        settings.ranking.boardChannelId = id;
        break;
      default:
        break;
    }
  }

  async function replyEphemeral(interaction, content) {
    const payload = { content, flags: [MessageFlags.Ephemeral] };
    if (interaction.deferred || interaction.replied) {
      await interaction.followUp(payload);
    } else {
      await interaction.reply(payload);
    }
  }

  async function handleSettingsComponent(interaction) {
    const guildId = String(interaction.guildId);
    const [, action, arg] = interaction.customId.split(':');
    let selectedTarget = null;
    let note = null;

    if (action === 'toggle') {
      const key = interaction.values?.[0];
      const settings = store.guildSettings(guildId);
      if (!settings[key]) return;
      if (!settings[key].enabled) {
        const check = canEnableAction(settings, key);
        if (!check.ok) {
          note = `⚠️ ${check.reason}。先にチャンネルを設定してね。`;
          await interaction.update(buildSettingsPanel(settings, null, note));
          return;
        }
      }
      store.updateGuildSettings(guildId, (s) => {
        s[key].enabled = !s[key].enabled;
      }, interaction.user.id);
      note = `${ACTION_LABELS[key]}を${store.guildSettings(guildId)[key].enabled ? 'ON' : 'OFF'}にしたよ。`;
    } else if (action === 'target') {
      selectedTarget = interaction.values?.[0] ?? null;
      if (!TARGETS[selectedTarget]) selectedTarget = null;
    } else if (action === 'channel' || action === 'role') {
      selectedTarget = arg;
      const id = interaction.values?.[0] ?? null;
      if (id && TARGETS[selectedTarget]) {
        store.updateGuildSettings(guildId, (s) => {
          setDestination(s, selectedTarget, String(id));
        }, interaction.user.id);
        note = `${TARGETS[selectedTarget].label}を設定したよ。`;
      }
    } else if (action === 'dm-panel') {
      const result = await postDmSubscribePanel(guildId);
      note = result.ok
        ? 'DM購読パネルをお知らせチャンネルへ投稿したよ。'
        : `⚠️ ${result.reason}`;
    } else {
      return;
    }
    await interaction.update(
      buildSettingsPanel(store.guildSettings(guildId), selectedTarget, note));
    // ランキングON/OFFやリザルトチャンネル変更を台帳許可リストへ
    // 即時反映する（失敗しても次回 tick で再試行）
    maybeSyncDashboard().catch((err) => {
      logger.error(
        '[announcement-ranking] dashboard 同期に失敗: '
        + `${err?.name || 'Error'}: ${err?.message || err}`);
    });
  }

  /**
   * DM購読パネルをお知らせチャンネルへ投稿する。
   * ボタン付き投稿は常に最新1つだけになるよう、旧ボタンは
   * trackDmButtonMessage 経由で外れる（旧パネルは削除される）。
   * お知らせ投稿OFFでもパネルと /notify の導線は使える。
   */
  async function postDmSubscribePanel(guildId) {
    const settings = store.guildSettings(guildId);
    const channelId = settings.announcement.channelId;
    if (!channelId) {
      return { ok: false, reason: 'お知らせ投稿先チャンネルが未設定だよ。/notify でも購読できるよ。' };
    }
    const channel = await fetchChannel(channelId);
    if (!channel) {
      return { ok: false, reason: 'お知らせ投稿先チャンネルが見つからないよ。' };
    }
    const message = await channel.send(buildDmSubscribePanel());
    await trackDmButtonMessage(guildId, channelId, message, 'panel');
    return { ok: true, message };
  }

  async function handleDmToggle(interaction) {
    if (!interaction.guildId) {
      await replyEphemeral(interaction, 'サーバー内で操作してね。');
      return;
    }
    ensureLoaded();
    const guildId = String(interaction.guildId);
    const enabled = !store.isDmSubscribed(guildId, interaction.user.id);
    store.setDmSubscription(guildId, interaction.user.id, enabled);
    await replyEphemeral(
      interaction,
      enabled
        ? '🔔 お知らせDM通知をONにしたよ。次のお知らせからDMで送るね。'
        : '🔕 お知らせDM通知をOFFにしたよ。',
    );
  }

  async function handleDmSet(interaction, enabled) {
    if (!interaction.guildId) {
      await replyEphemeral(interaction, 'サーバー内で操作してね。');
      return;
    }
    ensureLoaded();
    store.setDmSubscription(
      String(interaction.guildId), interaction.user.id, enabled);
    await interaction.update(buildNotifyPanel(enabled));
  }

  async function handleDmUnsubscribe(interaction, guildId) {
    ensureLoaded();
    store.setDmSubscription(guildId, interaction.user.id, false);
    await replyEphemeral(
      interaction,
      '🔕 お知らせDM通知を解除したよ。また受け取りたくなったら /notify でONにしてね。',
    );
  }


  async function handleExclude(interaction, exclude) {
    const guildId = String(interaction.guildId);
    const messageId = String(interaction.options.getString('message_id') ?? '')
      .trim();
    if (!/^\d+$/.test(messageId)) {
      await replyEphemeral(interaction, 'メッセージIDは数字で指定してね。');
      return;
    }
    const state = ensureLoaded();
    const rankings = Object.values(state.rankings)
      .filter((r) => r.guildId === guildId && r.phase !== 'final');
    if (!rankings.length) {
      await replyEphemeral(interaction, '開催中のランキングがないよ。');
      return;
    }
    for (const ranking of rankings) {
      const ids = ranking.exclusions.messageIds;
      if (exclude && !ids.includes(messageId)) ids.push(messageId);
      if (!exclude) {
        ranking.exclusions.messageIds = ids.filter((id) => id !== messageId);
      }
    }
    store.save();
    await refreshRankings({ force: true }).catch((err) => {
      logger.error('[announcement-ranking] 除外後の更新に失敗:', err);
    });
    await replyEphemeral(
      interaction,
      exclude
        ? `メッセージ ${messageId} を開催中ランキングから除外したよ。`
        : `メッセージ ${messageId} の除外を解除したよ。`,
    );
  }

  async function handleInteraction(interaction) {
    try {
      const isComponent = interaction.isStringSelectMenu?.()
        || interaction.isChannelSelectMenu?.()
        || interaction.isRoleSelectMenu?.()
        || interaction.isButton?.();
      if (isComponent && interaction.customId === 'annrank:myrank') {
        if (!interaction.guildId) return;
        const state = ensureLoaded();
        await interaction.deferReply({ flags: [MessageFlags.Ephemeral] });
        // 押されたボード投稿から、その曲のランキングを特定する
        const messageId = interaction.message?.id
          ? String(interaction.message.id) : null;
        const board = Object.values(state.boards).find(
          (b) => b.messageId && String(b.messageId) === messageId);
        let ranking = board?.rankingId
          ? state.rankings[board.rankingId] : null;
        if (!ranking || ranking.guildId !== String(interaction.guildId)) {
          // 旧集約ボード等で特定できない場合は、このチャンネルの
          // 開催中ランキングが1曲だけならそれを使う
          const active = activeRankings(
            interaction.guildId, interaction.channelId);
          ranking = active.length === 1 ? active[0] : null;
        }
        if (!ranking) {
          await interaction.editReply({
            content: 'このボードの曲を特定できなかったよ。'
              + 'ボードが更新されてからもう一度押してね。',
            allowedMentions: { parse: [] },
          });
          return;
        }
        let rows = rankingRowsCache.get(ranking.id);
        if (!rows) {
          rows = await aggregateForRanking(ranking).catch(() => null);
        }
        const items = rows ? [{ ranking, rows }] : [];
        const text = formatMyRank(items, interaction.user.id);
        let image = null;
        if (items.length) {
          const displayName = interaction.member?.displayName
            || interaction.user.username
            || 'あなた';
          const payload = buildMyRankPayload(
            items, interaction.user.id, displayName, { nowMs: nowFn() });
          image = await fetchBoardImage(
            payload, text, 'ranking-my-rank.png');
        }
        await interaction.editReply({
          content: image ? '🎵 あなたの順位だよ。' : text,
          files: image ? [image] : [],
          allowedMentions: { parse: [] },
        });
        return;
      }
      if (isComponent && interaction.customId === 'annrank:dm-toggle') {
        await handleDmToggle(interaction);
        return;
      }
      if (isComponent && interaction.customId === 'annrank:dm-on') {
        await handleDmSet(interaction, true);
        return;
      }
      if (isComponent && interaction.customId === 'annrank:dm-off') {
        await handleDmSet(interaction, false);
        return;
      }
      if (isComponent
          && interaction.customId?.startsWith('annrank:dm-unsubscribe:')) {
        await handleDmUnsubscribe(
          interaction, interaction.customId.split(':')[2]);
        return;
      }
      if (isComponent && interaction.customId?.startsWith('annrank:')) {
        if (!interaction.guildId || !isAdmin(interaction)) {
          await replyEphemeral(interaction, 'この操作は管理者のみだよ。');
          return;
        }
        ensureLoaded();
        await handleSettingsComponent(interaction);
        return;
      }
      if (!interaction.isChatInputCommand?.()) return;
      if (interaction.commandName === 'notify') {
        if (!interaction.guildId) {
          await replyEphemeral(interaction, 'サーバー内で操作してね。');
          return;
        }
        ensureLoaded();
        await interaction.reply({
          ...buildNotifyPanel(store.isDmSubscribed(
            String(interaction.guildId), interaction.user.id)),
          flags: [MessageFlags.Ephemeral],
        });
        return;
      }
      if (interaction.commandName !== 'announce') return;
      if (!interaction.guildId || !isAdmin(interaction)) {
        await replyEphemeral(interaction, 'このコマンドは管理者のみだよ。');
        return;
      }
      ensureLoaded();
      const subcommand = interaction.options.getSubcommand(false);
      if (subcommand === 'settings') {
        await interaction.reply({
          ...buildSettingsPanel(store.guildSettings(String(interaction.guildId))),
          flags: [MessageFlags.Ephemeral],
        });
      } else if (subcommand === 'notify-panel') {
        const result = await postDmSubscribePanel(String(interaction.guildId));
        await replyEphemeral(
          interaction,
          result.ok
            ? 'DM購読パネルをお知らせチャンネルへ投稿したよ。'
            : `⚠️ ${result.reason}`,
        );
      } else if (subcommand === 'ranking') {
        const guildId = String(interaction.guildId);
        const active = Object.values(ensureLoaded().rankings)
          .filter((r) => r.guildId === guildId && r.phase !== 'final');
        if (!active.length) {
          await replyEphemeral(interaction, '開催中のランキングはないよ。');
          return;
        }
        const lines = active.map((r) => {
          const link = boardUrl(
            ensureLoaded().boards[r.id]);
          return `${rankingKind(r) === 'revival' ? '復刻' : '新曲'}「${r.songTitle}」 ${link ?? '（ボード投稿準備中）'}`;
        });
        await replyEphemeral(interaction, lines.join('\n'));
      } else if (subcommand === 'exclude') {
        await handleExclude(interaction, true);
      } else if (subcommand === 'include') {
        await handleExclude(interaction, false);
      }
    } catch (err) {
      logger.error('[announcement-ranking] インタラクション処理に失敗:', err);
      await replyEphemeral(interaction, '処理に失敗したよ。ログを確認してね。')
        .catch(() => {});
    }
  }

  async function registerCommandsForGuild(guildId) {
    if (!config.token || !config.clientId) return;
    if (config.guildIds.length && !config.guildIds.includes(String(guildId))) {
      return;
    }
    await registerGuildCommandsFn({
      clientId: config.clientId,
      token: config.token,
      guildId: String(guildId),
      providerId: 'announcement-ranking',
      commands: buildAnnouncementCommands(),
    });
  }

  return { handleInteraction, registerCommandsForGuild };
}
