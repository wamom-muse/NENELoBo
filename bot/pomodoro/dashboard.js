// 一時VC入室時ダッシュボードの表示・抑制・掃除・復元。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  ActionRowBuilder,
  ButtonBuilder,
  ButtonStyle,
  EmbedBuilder,
} from 'discord.js';
import {
  DEFAULT_PANEL_PREFS,
  STATUS_MODE_LABELS,
  encodeDashboardCustomId,
  normalizePanelPrefs,
} from './panel.js';
import {
  humanMemberIds,
  sessionKey,
} from './logic.js';
import { PHASE_COLORS, collectionValues } from './embed.js';

export function createPomodoroDashboard(ctx) {
  const { fetchTextChannel, client, logger, nowFn, store, tempChannels, sessions, save, allowedGuild } = ctx;
  const guildSettings = (...args) => ctx.guildSettings(...args);

  // ---- 一時VC入室時ダッシュボード ----
  //
  // 状態は store.state.dashboards[`${guildId}:${voiceChannelId}`] に持つ。
  //   messageId あり        … 表示中（二重投稿しない）
  //   suppressed: true      … 「やらない」/手動stop後。部屋が空になるまで出さない
  //   messageId なし・抑制なし … セッション中（開始で消し、完了で再表示）等
  // 部屋が空になる・部屋が消えるとエントリごと削除して抑制もリセットする。
  // 表示・削除・抑制の遷移は部屋ごとの直列化（withDashboardLock）で守り、
  // 同時入室や開始操作と競合しても二重投稿・消し残しにならないようにする。

  const dashboardLocks = new Map(); // sessionKey -> Promise（直列化用）

  function dashboards() {
    if (!store.state.dashboards || typeof store.state.dashboards !== 'object') {
      store.state.dashboards = {};
    }
    return store.state.dashboards;
  }

  function withDashboardLock(key, fn) {
    const previous = dashboardLocks.get(key) ?? Promise.resolve();
    const run = previous.then(fn, fn);
    const tracked = run.catch(() => {});
    dashboardLocks.set(key, tracked);
    tracked.then(() => {
      if (dashboardLocks.get(key) === tracked) dashboardLocks.delete(key);
    });
    return run;
  }

  // 生成部屋（個人部屋・増設部屋）かどうかと聞き専テキストIDの照会。
  // temp-channels 無効・未配線・照会失敗はすべて null（＝対象外）。
  function tempRoom(guildId, voiceChannelId) {
    try {
      return tempChannels?.getTempVoiceRoom?.(guildId, voiceChannelId) ?? null;
    } catch (err) {
      logger.warn?.(
        '[pomodoro] 一時VCの照会に失敗（ダッシュボードは出さない）:',
        err?.message ?? err,
      );
      return null;
    }
  }

  function listTempRooms(guildId) {
    try {
      return tempChannels?.listTempVoiceRooms?.(guildId) ?? [];
    } catch (err) {
      logger.warn?.(
        '[pomodoro] 一時VC一覧の取得に失敗:',
        err?.message ?? err,
      );
      return [];
    }
  }

  // ダッシュボードメッセージを1件削除する。既に消えている等は握る。
  async function deleteDashboardMessage(entry) {
    if (!entry?.messageId || !entry?.textChannelId) return true;
    const channel = await fetchTextChannel(entry.textChannelId);
    if (!channel) return false;
    try {
      if (typeof channel.messages?.delete === 'function') {
        await channel.messages.delete(entry.messageId);
      } else if (channel.messages?.fetch) {
        const message = await channel.messages.fetch(entry.messageId);
        await message.delete();
      } else {
        return false;
      }
      return true;
    } catch (err) {
      logger.warn?.(
        '[pomodoro] ダッシュボードの削除に失敗（継続します）:',
        err?.message ?? err,
      );
      return false;
    }
  }

  function dashboardButton(action, label, style, voiceChannelId, prefs) {
    return new ButtonBuilder()
      .setCustomId(encodeDashboardCustomId(action, voiceChannelId, prefs))
      .setLabel(label)
      .setStyle(style);
  }

  function buildDashboardPayload({ guildId, voiceChannelId, prefs }) {
    const normalized = normalizePanelPrefs(prefs);
    const guildStatus = guildSettings(guildId).channelStatus;
    const statusLine =
      normalized.statusMode === 'guild'
        ? `${STATUS_MODE_LABELS.guild}（今は${guildStatus ? '表示する' : '表示しない'}）`
        : STATUS_MODE_LABELS[normalized.statusMode];
    const embed = new EmbedBuilder()
      .setTitle('🍅 ポモドーロやる？')
      .setColor(PHASE_COLORS.done)
      .setDescription(
        `<#${voiceChannelId}> に入ったね。集中25分 / 休憩5分 / ` +
          '長休憩15分 × 4サイクルが既定だよ。やらないときは「やらない」で消せるよ。',
      )
      .addFields(
        {
          name: '開始時の音',
          value: normalized.sound === 'none' ? 'なし（テキスト通知だけ）' : '鳩時計',
          inline: true,
        },
        { name: '開始時のステータス表示', value: statusLine, inline: true },
      )
      .setFooter({
        text: '操作はこのVCのメンバーだけ（/pomodoro パネルからも開始できるよ）',
      });
    const rows = [
      new ActionRowBuilder().addComponents(
        dashboardButton(
          'start',
          '開始（既定25/5/15×4）',
          ButtonStyle.Primary,
          voiceChannelId,
          normalized,
        ),
        dashboardButton(
          'custom',
          'カスタム開始',
          ButtonStyle.Secondary,
          voiceChannelId,
          normalized,
        ),
        dashboardButton(
          'dismiss',
          'やらない',
          ButtonStyle.Secondary,
          voiceChannelId,
          normalized,
        ),
      ),
      new ActionRowBuilder().addComponents(
        dashboardButton(
          'toggle-sound',
          `音: ${normalized.sound === 'none' ? 'なし' : '鳩時計'}`,
          ButtonStyle.Secondary,
          voiceChannelId,
          normalized,
        ),
        dashboardButton(
          'toggle-status',
          `表示: ${STATUS_MODE_LABELS[normalized.statusMode]}`,
          ButtonStyle.Secondary,
          voiceChannelId,
          normalized,
        ),
      ),
    ];
    return { embeds: [embed], components: rows, allowedMentions: { parse: [] } };
  }

  /**
   * ダッシュボードを表示する（表示できたら true）。
   * 生成部屋でない・設定OFF・セッション実行中・表示中・抑制中
   * （force 時は抑制を無視）・空室では出さない。
   * 表示先は聞き専テキスト優先、無ければ（消えている・送れない場合も）
   * VCのテキストチャットへフォールバックする。
   */
  async function showDashboard(guildId, voiceChannelId, { force = false } = {}) {
    const key = sessionKey(guildId, voiceChannelId);
    return withDashboardLock(key, async () => {
      if (!allowedGuild(guildId)) return false;
      const room = tempRoom(guildId, voiceChannelId);
      if (!room) return false;
      if (!guildSettings(guildId).autoDashboard) return false;
      if (sessions()[key]) return false;
      const entry = dashboards()[key];
      if (entry?.messageId) return false; // 表示中（二重投稿防止）
      if (entry?.suppressed && !force) return false;

      const voiceChannel = await fetchTextChannel(voiceChannelId);
      if (!voiceChannel) {
        logger.warn?.(
          `[pomodoro] ダッシュボード表示先のVCが見つからない (channel=${voiceChannelId})`,
        );
        return false;
      }
      if (humanMemberIds(voiceChannel.members).length === 0) return false;

      const prefs = normalizePanelPrefs(entry?.prefs ?? DEFAULT_PANEL_PREFS);
      const payload = buildDashboardPayload({ guildId, voiceChannelId, prefs });
      const candidates = [...new Set([room.textChannelId, voiceChannelId])].filter(
        Boolean,
      );
      let message = null;
      let targetId = null;
      for (const candidateId of candidates) {
        const channel =
          String(candidateId) === String(voiceChannelId)
            ? voiceChannel
            : await fetchTextChannel(candidateId);
        if (!channel?.send) continue;
        try {
          message = await channel.send(payload);
          targetId = candidateId;
          break;
        } catch (err) {
          logger.warn?.(
            `[pomodoro] ダッシュボードの投稿に失敗 (channel=${candidateId}):`,
            err?.message ?? err,
          );
        }
      }
      if (!message) return false;
      dashboards()[key] = {
        guildId: String(guildId),
        voiceChannelId: String(voiceChannelId),
        textChannelId: String(targetId),
        messageId: message.id,
        suppressed: false,
        prefs,
        updatedAt: nowFn(),
      };
      save();
      return true;
    });
  }

  // 「やらない」/手動stop: メッセージを消して、部屋が空になるまで抑制する。
  // 生成部屋でも既存エントリも無い場合は何もしない（通常VCに状態を残さない）。
  async function suppressDashboard(guildId, voiceChannelId) {
    const key = sessionKey(guildId, voiceChannelId);
    return withDashboardLock(key, async () => {
      const entry = dashboards()[key];
      if (!entry && !tempRoom(guildId, voiceChannelId)) return false;
      await deleteDashboardMessage(entry);
      dashboards()[key] = {
        guildId: String(guildId),
        voiceChannelId: String(voiceChannelId),
        textChannelId: entry?.textChannelId ?? null,
        messageId: null,
        suppressed: true,
        prefs: normalizePanelPrefs(entry?.prefs ?? DEFAULT_PANEL_PREFS),
        updatedAt: nowFn(),
      };
      save();
      return true;
    });
  }

  // セッション開始時: メッセージを消し、抑制は解除する（完了時の再表示用に
  // トグル状態だけ残す）。通常VCでエントリが無ければ何もしない。
  async function clearDashboardForStart(guildId, voiceChannelId, prefs) {
    const key = sessionKey(guildId, voiceChannelId);
    return withDashboardLock(key, async () => {
      const entry = dashboards()[key];
      if (!entry && !tempRoom(guildId, voiceChannelId)) return false;
      await deleteDashboardMessage(entry);
      dashboards()[key] = {
        guildId: String(guildId),
        voiceChannelId: String(voiceChannelId),
        textChannelId: entry?.textChannelId ?? null,
        messageId: null,
        suppressed: false,
        prefs: normalizePanelPrefs(prefs ?? entry?.prefs ?? DEFAULT_PANEL_PREFS),
        updatedAt: nowFn(),
      };
      save();
      return true;
    });
  }

  // 部屋が空になった・部屋が消えた: メッセージと状態を掃除する。
  async function cleanupDashboard(guildId, voiceChannelId) {
    const key = sessionKey(guildId, voiceChannelId);
    return withDashboardLock(key, async () => {
      const entry = dashboards()[key];
      if (!entry) return false;
      await deleteDashboardMessage(entry);
      delete dashboards()[key];
      save();
      return true;
    });
  }

  // 入退室に伴うダッシュボード遷移。表示中・抑制・セッション有無で
  // 「最初の入室だけ出す」を担保する（在室人数の厳密判定は同時入室の
  // 競合で両方取りこぼすため使わない。2人目以降は表示中/抑制/実行中の
  // いずれかで止まる）。
  async function handleDashboardVoiceState(oldState, newState) {
    const guildId = newState?.guild?.id ?? oldState?.guild?.id;
    const userId = newState?.id ?? oldState?.id;
    if (!guildId || !userId || !allowedGuild(guildId)) return;
    if (newState?.member?.user?.bot ?? oldState?.member?.user?.bot) return;
    const oldChannelId = oldState?.channelId ?? null;
    const newChannelId = newState?.channelId ?? null;
    if (String(oldChannelId) === String(newChannelId)) return;

    if (oldChannelId) {
      const key = sessionKey(guildId, oldChannelId);
      if (dashboards()[key]) {
        const channel = await fetchTextChannel(oldChannelId);
        // チャンネル自体が無い（削除済み）か、空になったら掃除する
        if (!channel || humanMemberIds(channel.members).length === 0) {
          await cleanupDashboard(guildId, oldChannelId);
        }
      }
    }
    if (newChannelId) {
      await showDashboard(guildId, newChannelId);
    }
  }

  // 部屋（VC）自体が削除されたら状態を掃除する。聞き専テキストだけ
  // 消えた場合は表示中メッセージの記録を外す（次回入室・再起動で出し直す）。
  async function handleDashboardChannelDelete(channel) {
    const guildId = channel?.guild?.id;
    if (!guildId || !channel?.id || !allowedGuild(guildId)) return;
    const key = sessionKey(guildId, channel.id);
    if (dashboards()[key]) {
      await cleanupDashboard(guildId, channel.id);
      return;
    }
    for (const entry of Object.values(dashboards())) {
      if (
        String(entry.guildId) === String(guildId) &&
        String(entry.textChannelId) === String(channel.id) &&
        String(entry.voiceChannelId) !== String(channel.id)
      ) {
        await withDashboardLock(
          sessionKey(entry.guildId, entry.voiceChannelId),
          async () => {
            entry.messageId = null;
            entry.textChannelId = null;
            save();
          },
        );
      }
    }
  }

  // ギルド設定の自動表示ON/OFFを既存ダッシュボードへ即時反映する。
  // OFF: 表示中を全部消す（抑制状態は保持）。ON: 在室中の生成部屋へ出す。
  async function applyAutoDashboardSetting(guildId, enabled) {
    if (!enabled) {
      let removed = 0;
      for (const entry of Object.values(dashboards())) {
        if (String(entry.guildId) !== String(guildId) || !entry.messageId) {
          continue;
        }
        await withDashboardLock(
          sessionKey(entry.guildId, entry.voiceChannelId),
          async () => {
            if (!entry.messageId) return;
            await deleteDashboardMessage(entry);
            entry.messageId = null;
            entry.updatedAt = nowFn();
            save();
            removed += 1;
          },
        );
      }
      return removed;
    }
    let shown = 0;
    for (const room of listTempRooms(guildId)) {
      if (await showDashboard(guildId, room.voiceChannelId)) shown += 1;
    }
    return shown;
  }

  /**
   * 再起動時のダッシュボード復元・掃除。
   * - 生成部屋でなくなった／空室のエントリはメッセージごと掃除する
   * - セッション実行中・設定OFFなら表示中メッセージを消す
   * - 在室中でセッションなし・抑制なしなら表示する（表示中メッセージが
   *   消えていたら出し直す）。Bot停止中の入室や、再起動で消えた
   *   ダッシュボードを拾うため。「やらない」抑制と手動stop後の抑制は
   *   保存済み状態で尊重される。
   */
  async function restoreDashboards() {
    if (!tempChannels) {
      // temp-channels 無効時はダッシュボードも無効。残骸があれば掃除する。
      for (const entry of Object.values(dashboards())) {
        await cleanupDashboard(entry.guildId, entry.voiceChannelId);
      }
      return;
    }
    for (const guild of collectionValues(client.guilds?.cache)) {
      if (!allowedGuild(guild.id)) continue;
      const rooms = listTempRooms(guild.id);
      const roomIds = new Set(rooms.map((room) => String(room.voiceChannelId)));
      // 生成部屋でなくなったエントリの掃除
      for (const entry of Object.values(dashboards())) {
        if (
          String(entry.guildId) === String(guild.id) &&
          !roomIds.has(String(entry.voiceChannelId))
        ) {
          await cleanupDashboard(entry.guildId, entry.voiceChannelId);
        }
      }
      for (const room of rooms) {
        const key = sessionKey(guild.id, room.voiceChannelId);
        const entry = dashboards()[key];
        const channel = await fetchTextChannel(room.voiceChannelId);
        const humans = channel ? humanMemberIds(channel.members).length : 0;
        if (!channel || humans === 0) {
          if (entry) await cleanupDashboard(guild.id, room.voiceChannelId);
          continue;
        }
        if (sessions()[key] || !guildSettings(guild.id).autoDashboard) {
          if (entry?.messageId) {
            await withDashboardLock(key, async () => {
              await deleteDashboardMessage(entry);
              entry.messageId = null;
              save();
            });
          }
          continue;
        }
        if (entry?.suppressed) continue;
        if (entry?.messageId) {
          // 表示中のはずのメッセージが実在するか確かめ、消えていたら出し直す
          const target = await fetchTextChannel(entry.textChannelId);
          let exists = false;
          try {
            exists = Boolean(
              target?.messages?.fetch &&
                (await target.messages.fetch(entry.messageId)),
            );
          } catch {
            exists = false;
          }
          if (exists) continue;
          await withDashboardLock(key, async () => {
            entry.messageId = null;
            save();
          });
        }
        await showDashboard(guild.id, room.voiceChannelId);
      }
    }
  }


  return { applyAutoDashboardSetting, buildDashboardPayload, cleanupDashboard, clearDashboardForStart, dashboardButton, dashboards, deleteDashboardMessage, handleDashboardChannelDelete, handleDashboardVoiceState, listTempRooms, restoreDashboards, showDashboard, suppressDashboard, tempRoom, withDashboardLock };
}
