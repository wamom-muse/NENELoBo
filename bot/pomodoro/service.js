// ポモドーロ機能の本体。
//
// - コマンドは単一の /pomodoro で、実行すると ephemeral パネル
//   （ボタン選択）が出る。開始・一時停止・設定はパネルから操作する。
// - VC単位の共有タイマー。同じVCでは1つだけ動く。
// - 表示は Embed 1枚を編集し続け、フェーズ切替時だけテキスト
//   チャンネルへ新規投稿する（メンションは開始者のみ）。
// - 音は TTS-Bot 内部APIへ鳩時計の再生を依頼するだけ。TTS-Bot が
//   そのVCに入っていない・連携未設定・到達不可でもテキスト通知で
//   動き続ける（開始時にだけ警告を出す）。
// - 状態は store.js のJSONに保存し、再起動後は endsAt から残りを
//   再計算して復元する。停止中に期限を過ぎていたら、連投せず
//   1回だけ通知して現在あるべきフェーズへ進める。
import {
  ActionRowBuilder,
  ButtonBuilder,
  ButtonStyle,
  EmbedBuilder,
  MessageFlags,
  ModalBuilder,
  PermissionFlagsBits,
  TextInputBuilder,
  TextInputStyle,
} from 'discord.js';
import { registerGuildCommandProvider } from '../guild-commands.js';
import { createTtsLink } from '../temp-channels/tts-link.js';
import { buildPomodoroCommands } from './commands.js';
import {
  STATUS_TEXT_MAX_LENGTH,
  createChannelStatusClient,
  missingStatusPermissions,
  resolveGuildSettings,
  statusTextForSession,
  validateConfigInput,
} from './channel-status.js';
import {
  CONFIG_TEXT_FIELDS,
  CUSTOM_START_FIELDS,
  DEFAULT_PANEL_PREFS,
  STATUS_MODE_LABELS,
  decodePanelCustomId,
  encodePanelCustomId,
  encodePanelModalCustomId,
  normalizePanelPrefs,
  panelButtonStates,
  panelStateOf,
  parseCustomStartInput,
  prefsToStartInput,
  toggleSoundPref,
  toggleStatusPref,
} from './panel.js';
import {
  DEFAULT_OPTIONS,
  PHASE_LABELS,
  START_SOUND_REPEAT,
  buildMentions,
  canOperate,
  canUseExtendedSettings,
  catchUpSession,
  createSession,
  formatRemainingMs,
  humanMemberIds,
  isValidSession,
  pauseSession,
  resumeSession,
  sessionKey,
  skipSession,
  soundRepeatForTransition,
  validateStartOptions,
  volumePercentToGain,
} from './logic.js';
import { PomodoroStore } from './store.js';

const PHASE_COLORS = {
  work: 0xe74c3c,
  break: 0x2ecc71,
  long_break: 0x3498db,
  paused: 0x95a5a6,
  done: 0xf1c40f,
  stopped: 0x7f8c8d,
};

const BUTTON_ACTIONS = ['pause', 'resume', 'skip', 'stop'];

function collectionValues(collection) {
  if (!collection) return [];
  if (Array.isArray(collection)) return collection;
  if (typeof collection.values === 'function') return [...collection.values()];
  return [];
}

export function createPomodoroService(client, config, deps = {}) {
  const logger = deps.logger ?? console;
  const nowFn = deps.nowFn ?? (() => Date.now());
  const setTimeoutFn = deps.setTimeoutFn ?? ((cb, ms) => setTimeout(cb, ms));
  const clearTimeoutFn = deps.clearTimeoutFn ?? ((handle) => clearTimeout(handle));
  const store = deps.store ?? new PomodoroStore(config.dataDir);
  const ttsLink = deps.ttsLink ?? createTtsLink(config.ttsLink ?? {});
  const channelStatus =
    deps.channelStatus ?? createChannelStatusClient(client, { logger });
  const registerCommands =
    deps.registerGuildCommands ??
    ((guildId) =>
      registerGuildCommandProvider({
        clientId: config.clientId,
        token: config.token,
        guildId,
        providerId: 'pomodoro',
        commands: buildPomodoroCommands(),
      }));

  const timers = new Map(); // sessionKey -> timeout handle
  let started = false;

  const sessions = () => store.state.sessions;

  function save() {
    try {
      store.save();
    } catch (err) {
      logger.error('[pomodoro] 状態の保存に失敗:', err);
    }
  }

  function allowedGuild(guildId) {
    return !config.guildIds?.length || config.guildIds.includes(String(guildId));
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
    return new EmbedBuilder()
      .setTitle(title)
      .setColor(color)
      .setDescription(statusLine)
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

  // ---- 音 ----

  // 鳩時計の再生依頼。失敗しても本体は止めない。
  async function playSound(session, repeat) {
    if (session.sound === 'none') return { ok: false, status: 'muted' };
    if (!ttsLink?.announce) return { ok: false, status: 'disabled' };
    try {
      return await ttsLink.announce(session.guildId, session.voiceChannelId, {
        repeat,
        volume: volumePercentToGain(session.volumePercent),
      });
    } catch (err) {
      logger.warn?.('[pomodoro] 鳩時計の再生依頼に失敗:', err?.message ?? err);
      return { ok: false, status: 'unreachable' };
    }
  }

  function soundWarning(result) {
    if (result.ok || result.status === 'muted') return null;
    if (result.status === 'no_session') {
      return '⚠️ TTS-BotがこのVCに入っていないので、音声通知は出ないよ（テキスト通知だけになる）。';
    }
    return '⚠️ TTS-Botへ接続できないので、音声通知は出ないよ（テキスト通知だけになる）。';
  }

  // ---- VCチャンネルステータス ----

  function guildSettings(guildId) {
    return resolveGuildSettings(store.state.settings?.[String(guildId)]);
  }

  // Bot自身の権限ビットフィールド。VCが分かればチャンネル上書き込み、
  // 分からなければギルド単位。判定できなければ null（不明）。
  function botPermissionBitfield(guildId, voiceChannelId = null) {
    try {
      const guild = client.guilds?.cache?.get?.(String(guildId));
      const me = guild?.members?.me;
      if (!me) return null;
      if (voiceChannelId) {
        const channel = client.channels?.cache?.get?.(String(voiceChannelId));
        const perms = channel?.permissionsFor?.(me);
        if (perms != null) return perms.bitfield ?? perms;
      }
      return me.permissions?.bitfield ?? me.permissions ?? null;
    } catch {
      return null;
    }
  }

  function missingPermissionNames(guildId, voiceChannelId = null) {
    const missing = missingStatusPermissions(
      botPermissionBitfield(guildId, voiceChannelId),
    );
    if (missing == null) return null; // 判定不能
    return missing.map((perm) => `${perm.name}（${perm.code}）`);
  }

  // ステータス設定失敗のテキスト警告はセッションで1回だけ。
  async function warnStatusFailureOnce(session) {
    if (session.statusWarned) return;
    session.statusWarned = true;
    save();
    const channel = await fetchTextChannel(session.textChannelId);
    if (!channel?.send) return;
    const missing = missingPermissionNames(
      session.guildId,
      session.voiceChannelId,
    );
    const detail =
      missing?.length > 0
        ? `Botに「${missing.join('」「')}」権限が足りないみたい。`
        : 'Botの権限かDiscord側の都合で設定できなかったみたい。';
    await channel
      .send({
        content:
          `⚠️ VCのチャンネルステータスを表示できなかったよ。${detail}` +
          'タイマーとテキスト通知はそのまま動くよ。',
        allowedMentions: { parse: [] },
      })
      .catch((err) =>
        logger.warn?.('[pomodoro] ステータス警告の投稿に失敗:', err?.message ?? err),
      );
  }

  // 現在フェーズの文面をVCステータスへ反映する。失敗しても止めない。
  // warn=false のときは警告投稿をしない（開始応答でまとめて警告する用）。
  async function applyChannelStatus(session, { force = false, warn = true } = {}) {
    if (session.channelStatus === false) {
      return { ok: true, status: 'disabled' };
    }
    const text = statusTextForSession(session, guildSettings(session.guildId));
    if (!force && text === session.lastStatusText) {
      return { ok: true, status: 'unchanged' };
    }
    const result = await channelStatus.set(session.voiceChannelId, text);
    if (result.ok) {
      session.lastStatusText = text;
      save();
    } else if (warn) {
      await warnStatusFailureOnce(session);
    }
    return result;
  }

  // ステータスをクリアする。自分が設定した文面が残っている前提で
  // 原則クリアする（手動で書き換えられていた場合も消えてしまう。
  // Discord APIに現在値の取得口が無いため区別できない）。
  async function clearChannelStatus(session) {
    if (session.channelStatus === false && session.lastStatusText == null) {
      return { ok: true, status: 'disabled' };
    }
    const result = await channelStatus.set(session.voiceChannelId, null);
    if (result.ok) {
      session.lastStatusText = null;
      save();
    }
    return result;
  }

  // ---- タイマー ----

  function clearTimer(key) {
    const handle = timers.get(key);
    if (handle != null) {
      clearTimeoutFn(handle);
      timers.delete(key);
    }
  }

  function scheduleTimer(session) {
    const key = sessionKey(session.guildId, session.voiceChannelId);
    clearTimer(key);
    if (session.paused || session.endsAt == null) return;
    const delay = Math.max(0, session.endsAt - nowFn());
    const handle = setTimeoutFn(() => {
      timers.delete(key);
      onPhaseEnd(key).catch((err) =>
        logger.error('[pomodoro] フェーズ切替処理で予期しないエラー:', err),
      );
    }, delay);
    handle?.unref?.();
    timers.set(key, handle);
  }

  function removeSession(session) {
    const key = sessionKey(session.guildId, session.voiceChannelId);
    clearTimer(key);
    delete sessions()[key];
    save();
  }

  // 通知メッセージを1件削除する。既に消えている等で失敗しても握る。
  // 戻り値は削除できたか（失敗分は配列に残して終了時に再試行する）。
  async function deleteNotificationMessage(session, messageId) {
    if (!messageId) return true;
    const channel = await fetchTextChannel(session.textChannelId);
    if (!channel) return false;
    try {
      if (typeof channel.messages?.delete === 'function') {
        await channel.messages.delete(messageId);
      } else if (channel.messages?.fetch) {
        const message = await channel.messages.fetch(messageId);
        await message.delete();
      } else {
        return false;
      }
      return true;
    } catch (err) {
      logger.warn?.(
        '[pomodoro] 通知の削除に失敗（継続します）:',
        err?.message ?? err,
      );
      return false;
    }
  }

  // セッションの通知ID一覧を正規化する。旧形式
  // （lastNotificationMessageId 単体）からの移行もここで行う。
  function notificationIds(session) {
    if (!Array.isArray(session.notificationMessageIds)) {
      session.notificationMessageIds = [];
    }
    if (
      session.lastNotificationMessageId &&
      !session.notificationMessageIds.includes(session.lastNotificationMessageId)
    ) {
      session.notificationMessageIds.push(session.lastNotificationMessageId);
    }
    delete session.lastNotificationMessageId;
    return session.notificationMessageIds;
  }

  // メンション付き通知を全件削除する（完了・stop時）。失敗しても壊れない。
  async function deleteAllNotifications(session) {
    const ids = [...notificationIds(session)];
    session.notificationMessageIds = [];
    save();
    await Promise.all(
      ids.map((messageId) => deleteNotificationMessage(session, messageId)),
    );
  }

  // 通知時点でVCにいる人間メンバーID（Bot除外）。取得できなければ空。
  async function voiceMemberIds(session) {
    try {
      const cached = client.channels?.cache?.get?.(session.voiceChannelId);
      const channel =
        cached ??
        (await client.channels?.fetch?.(session.voiceChannelId).catch(() => null));
      return humanMemberIds(channel?.members);
    } catch {
      return [];
    }
  }

  // フェーズ切替・完了の通知（新規投稿1回 + Embed編集 + 鳩時計）。
  // transitions が複数でも通知は最後の遷移について1回だけ。
  // メンションは通知時点でVCにいる人間全員（上限20人、超過は「ほかN人」。
  // 誰もいなければ開始者のみ）。開始・一時停止・再開・停止などの操作系は
  // チャンネルへ新規投稿しない（ephemeral応答とEmbed編集のみ）ので、
  // 全員メンションはこのフェーズ切替通知だけ。
  // 相対タイムスタンプ入りのメンション通知が「○分前」のまま溜まらない
  // よう、新しい通知を投稿してから前回分を削除する（最新1件だけ残す）。
  // 終了時（完了・stop）はメンション付き通知を全件削除する。完了の
  // 知らせ自体はメンションなし・相対タイムスタンプなしの短文を残す。
  async function notifyTransition(session, transitions, { restored = false } = {}) {
    const last = transitions[transitions.length - 1];
    if (!last) return;
    const done = last.to == null;
    // 完了メッセージは残すためメンションなしにする（メンション付きは
    // 終了時に全部消す方針）。鳩時計3回とEmbed最終表示で知らせる。
    const mentions = done
      ? { text: '', userIds: [] }
      : buildMentions(await voiceMemberIds(session), session.startedBy);
    let text;
    if (done) {
      text = `🍅 ポモドーロ完了！全${session.cycles}サイクルおつかれさま。`;
    } else {
      const endsSec = Math.floor(session.endsAt / 1000);
      const label = PHASE_LABELS[last.to];
      const cycleNote =
        last.to === 'work' ? `（${session.cycle}/${session.cycles}サイクル目）` : '';
      text =
        `${mentions.text} 🍅 ${PHASE_LABELS[last.from]}おわり。` +
        `${label}${cycleNote}開始、残り <t:${endsSec}:R>。`;
    }
    if (restored && transitions.length > 1) {
      text += '（Bot停止中に時間が進んでいたので、今のフェーズに合わせたよ）';
    } else if (restored) {
      text += '（Bot再起動中に期限が来ていた分だよ）';
    }

    const post = (async () => {
      const channel = await fetchTextChannel(session.textChannelId);
      if (!channel?.send) return;
      let message;
      try {
        message = await channel.send({
          content: text,
          allowedMentions: { users: mentions.userIds },
        });
      } catch (err) {
        // 投稿できなかったら前回通知は残す（空白を作らない）
        logger.warn?.('[pomodoro] 切替通知の投稿に失敗:', err?.message ?? err);
        return;
      }
      if (done) {
        // 過去のメンション通知を全件削除。完了短文は残す。
        await deleteAllNotifications(session);
        return;
      }
      const previousIds = [...notificationIds(session)];
      if (message?.id) session.notificationMessageIds.push(message.id);
      save();
      // 前回分を削除。失敗した分は配列に残し、終了時に再試行する。
      const failed = [];
      for (const previousId of previousIds) {
        if (previousId === message?.id) continue;
        const deleted = await deleteNotificationMessage(session, previousId);
        if (!deleted) failed.push(previousId);
      }
      session.notificationMessageIds = [
        ...failed,
        ...(message?.id ? [message.id] : []),
      ];
      save();
    })();
    const sound = playSound(
      session,
      soundRepeatForTransition(last.from, last.to),
    );
    await Promise.all([
      post,
      sound,
      refreshEmbedMessage(session, {
        finished: last.to == null ? 'done' : null,
      }),
      last.to == null ? clearChannelStatus(session) : applyChannelStatus(session),
    ]);
  }

  async function onPhaseEnd(key) {
    const session = sessions()[key];
    if (!session || session.paused) return;
    if (session.endsAt > nowFn()) {
      // 時計のずれ等で早めに起きたら残り分だけ寝直す
      scheduleTimer(session);
      return;
    }
    const { done, transitions } = catchUpSession(session, nowFn());
    if (transitions.length === 0) {
      scheduleTimer(session);
      return;
    }
    if (done) {
      removeSession(session);
    } else {
      save();
      scheduleTimer(session);
    }
    await notifyTransition(session, transitions);
  }

  // ---- 操作（コマンド・ボタン共通） ----

  function actorOf(interaction) {
    let isAdmin = false;
    let canManageGuild = false;
    try {
      isAdmin = Boolean(
        interaction.member?.permissions?.has?.(PermissionFlagsBits.Administrator),
      );
      canManageGuild =
        isAdmin ||
        Boolean(
          interaction.member?.permissions?.has?.(PermissionFlagsBits.ManageGuild),
        );
    } catch {
      isAdmin = false;
      canManageGuild = false;
    }
    return {
      userId: interaction.user?.id,
      voiceChannelId: interaction.member?.voice?.channelId ?? null,
      isAdmin,
      canManageGuild,
      // オーナー（LABELING_OWNER_ID / TTS_OWNER_ID）本人か。
      // 短時間・多サイクル設定の免除判定に使う。
      isOwner: Boolean(
        config.ownerId &&
          interaction.user?.id != null &&
          String(interaction.user.id) === String(config.ownerId),
      ),
    };
  }

  // 操作対象セッションの特定。VCにいればそのVCのもの。
  // VC外からの stop は開始者本人のもの（管理者はギルド内で1つだけならそれ）。
  function findTargetSession(guildId, actor, action, voiceChannelIdHint = null) {
    const all = Object.values(sessions()).filter(
      (session) => String(session.guildId) === String(guildId),
    );
    if (voiceChannelIdHint) {
      return (
        all.find(
          (session) =>
            String(session.voiceChannelId) === String(voiceChannelIdHint),
        ) ?? null
      );
    }
    if (actor.voiceChannelId) {
      return (
        all.find(
          (session) =>
            String(session.voiceChannelId) === String(actor.voiceChannelId),
        ) ?? null
      );
    }
    if (action === 'stop') {
      const mine = all.filter(
        (session) => String(session.startedBy) === String(actor.userId),
      );
      if (mine.length === 1) return mine[0];
      if (actor.isAdmin && all.length === 1) return all[0];
    }
    return null;
  }

  async function replyEphemeral(interaction, content) {
    return interaction.reply({ content, flags: [MessageFlags.Ephemeral] });
  }

  // パネルからの開始（既定開始・カスタム開始共通）。
  // input は validateStartOptions へ渡す形。結果はパネル表示用の
  // { ok, session, warnings, message } で返し、応答組み立ては呼び出し側。
  async function startSession(actor, guildId, textChannelId, input) {
    if (!actor.voiceChannelId) {
      return {
        ok: false,
        message:
          'ポモドーロはVCに入ってから開始してね（VC単位の共有タイマーだよ）。',
      };
    }
    const key = sessionKey(guildId, actor.voiceChannelId);
    const existing = sessions()[key];
    if (existing) {
      return {
        ok: false,
        session: existing,
        message:
          `このVCではもうポモドーロが動いてるよ（${PHASE_LABELS[existing.phase]} ` +
          `${existing.cycle}/${existing.cycles}サイクル目${existing.paused ? '・一時停止中' : ''}）。` +
          '終わらせたいときはパネルの「終了」から。',
      };
    }

    const { ok, options, errors } = validateStartOptions(input, {
      // デバッグ用短時間と多サイクルは ManageGuild 保持者とオーナーのみ
      allowExtendedSettings: canUseExtendedSettings(actor),
    });
    if (!ok) return { ok: false, message: errors.join('\n') };

    // channelStatus 未指定（null）はギルド設定（既定ON）に従う
    const statusExplicit = options.channelStatus != null;
    const session = createSession({
      guildId,
      voiceChannelId: actor.voiceChannelId,
      textChannelId,
      startedBy: actor.userId,
      options: {
        ...options,
        channelStatus:
          options.channelStatus ?? guildSettings(guildId).channelStatus,
        channelStatusExplicit: statusExplicit,
      },
      now: nowFn(),
    });
    sessions()[key] = session;
    save();
    scheduleTimer(session);

    const warnings = [];
    // ステータス表示: 権限を事前判定し、不足なら開始時に警告する。
    // 実際に設定も試みる（判定不能・上書き差異はAPI結果が正）。
    if (session.channelStatus) {
      const missing = missingPermissionNames(
        session.guildId,
        session.voiceChannelId,
      );
      const statusResult = await applyChannelStatus(session, { warn: false });
      if (missing?.length > 0) {
        warnings.push(
          `⚠️ Botに「${missing.join('」「')}」権限が足りないので、` +
            'VCのチャンネルステータスは表示できないよ（タイマーは動く）。',
        );
        session.statusWarned = true;
        save();
      } else if (!statusResult.ok) {
        warnings.push(
          '⚠️ VCのチャンネルステータスを表示できなかったよ（タイマーは動く）。',
        );
        session.statusWarned = true;
        save();
      }
    }

    const [soundResult] = await Promise.all([
      playSound(session, START_SOUND_REPEAT),
      refreshEmbedMessage(session),
    ]);
    const warning = soundWarning(soundResult);
    if (warning) warnings.push(warning);
    return { ok: true, session, warnings };
  }

  // pause / resume / skip / stop / status の共通処理。
  // 戻り値は結果オブジェクト（ボタン側の応答組み立てにも使う）。
  async function performAction(action, guildId, actor, voiceChannelIdHint = null) {
    const session = findTargetSession(guildId, actor, action, voiceChannelIdHint);
    if (!session) {
      return {
        ok: false,
        message: actor.voiceChannelId
          ? 'このVCではポモドーロは動いてないよ。/pomodoro のパネルから開始できる。'
          : 'VCに入ってから操作してね（停止だけは開始者・管理者がVC外からでもできる）。',
      };
    }
    if (!canOperate(session, actor, action)) {
      return {
        ok: false,
        session,
        message:
          action === 'stop'
            ? '停止できるのは開始者・管理者・同じVCのメンバーだけだよ。'
            : '操作できるのは同じVCのメンバーだけだよ。',
      };
    }

    const now = nowFn();
    switch (action) {
      case 'status':
        return { ok: true, session, message: null };
      case 'pause': {
        if (!pauseSession(session, now)) {
          return { ok: false, session, message: 'もう一時停止中だよ。' };
        }
        clearTimer(sessionKey(session.guildId, session.voiceChannelId));
        save();
        await Promise.all([
          refreshEmbedMessage(session),
          applyChannelStatus(session),
        ]);
        return { ok: true, session, message: '一時停止したよ。' };
      }
      case 'resume': {
        if (!resumeSession(session, now)) {
          return { ok: false, session, message: '一時停止中じゃないよ。' };
        }
        save();
        scheduleTimer(session);
        await Promise.all([
          refreshEmbedMessage(session),
          applyChannelStatus(session),
        ]);
        return { ok: true, session, message: '再開したよ。' };
      }
      case 'skip': {
        const result = skipSession(session, now);
        const transitions = [
          { from: result.from, to: result.to, cycle: result.cycle },
        ];
        if (result.done) {
          removeSession(session);
        } else {
          save();
          scheduleTimer(session);
        }
        await notifyTransition(session, transitions);
        return {
          ok: true,
          session,
          finished: result.done ? 'done' : null,
          message: result.done
            ? 'スキップして全サイクル完了したよ。'
            : `${PHASE_LABELS[result.to]}へスキップしたよ。`,
        };
      }
      case 'stop': {
        removeSession(session);
        await Promise.all([
          refreshEmbedMessage(session, { finished: 'stopped' }),
          clearChannelStatus(session),
          deleteAllNotifications(session),
        ]);
        return {
          ok: true,
          session,
          finished: 'stopped',
          message: 'ポモドーロを終了したよ。',
        };
      }
      default:
        return { ok: false, session, message: '不明な操作だよ。' };
    }
  }

  async function handleButton(interaction, action, voiceChannelId) {
    const actor = actorOf(interaction);
    // 先に ack し、Embed の編集は performAction 側に任せる
    // （skip の音再生依頼待ちで interaction を失効させないため）。
    await interaction.deferUpdate();
    const result = await performAction(
      action,
      interaction.guildId,
      actor,
      voiceChannelId,
    );
    return interaction.followUp({
      content: result.message,
      flags: [MessageFlags.Ephemeral],
    });
  }

  // ---- パネル（/pomodoro 単一コマンド） ----

  // パネルが対象にするセッションは実行者のVCのもの。
  // VC外なら対象なし（開始系は無効、設定の閲覧だけできる）。
  function panelSession(guildId, actor) {
    if (!actor.voiceChannelId) return null;
    return sessions()[sessionKey(guildId, actor.voiceChannelId)] ?? null;
  }

  function panelButton(action, label, style, prefs, disabled) {
    return new ButtonBuilder()
      .setCustomId(encodePanelCustomId(action, prefs))
      .setLabel(label)
      .setStyle(style)
      .setDisabled(Boolean(disabled));
  }

  function buildMainPanelPayload({ guildId, actor, prefs, notice = null }) {
    const normalized = normalizePanelPrefs(prefs);
    const session = panelSession(guildId, actor);
    const state = panelStateOf(session, actor.voiceChannelId);
    const enabled = panelButtonStates(state);

    let description;
    if (state === 'no-voice') {
      description =
        'VCに入ってから開始してね（VC単位の共有タイマーだよ）。' +
        '設定の閲覧はこのままできるよ。';
    } else if (!session) {
      description =
        `<#${actor.voiceChannelId}> ではポモドーロは動いてないよ。` +
        '既定は集中25分 / 休憩5分 / 長休憩15分 × 4サイクル。';
    } else if (session.paused) {
      description =
        `<#${session.voiceChannelId}> で${PHASE_LABELS[session.phase]} ` +
        `${session.cycle}/${session.cycles}サイクル目、一時停止中` +
        `（残り ${formatRemainingMs(session.remainingMs ?? 0)}）。`;
    } else {
      const endsSec = Math.floor(session.endsAt / 1000);
      description =
        `<#${session.voiceChannelId}> で${PHASE_LABELS[session.phase]}中 ` +
        `${session.cycle}/${session.cycles}サイクル目、残り <t:${endsSec}:R>。`;
    }

    const guildStatus = guildSettings(guildId).channelStatus;
    const statusLine =
      normalized.statusMode === 'guild'
        ? `${STATUS_MODE_LABELS.guild}（今は${guildStatus ? '表示する' : '表示しない'}）`
        : STATUS_MODE_LABELS[normalized.statusMode];
    const embed = new EmbedBuilder()
      .setTitle('🍅 ポモドーロ')
      .setColor(session ? PHASE_COLORS[session.paused ? 'paused' : session.phase] : PHASE_COLORS.done)
      .setDescription(description)
      .addFields(
        {
          name: '開始時の音',
          value: normalized.sound === 'none' ? 'なし（テキスト通知だけ）' : '鳩時計',
          inline: true,
        },
        { name: '開始時のステータス表示', value: statusLine, inline: true },
      )
      .setFooter({
        text: '操作は同じVCのメンバーだけ（終了は開始者・管理者も可）',
      });

    const rows = [
      new ActionRowBuilder().addComponents(
        panelButton('start', '開始（既定）', ButtonStyle.Primary, normalized, !enabled.start),
        panelButton('custom', 'カスタム開始', ButtonStyle.Secondary, normalized, !enabled.custom),
        panelButton('refresh', '状態を更新', ButtonStyle.Secondary, normalized, !enabled.refresh),
      ),
      new ActionRowBuilder().addComponents(
        panelButton('pause', '一時停止', ButtonStyle.Secondary, normalized, !enabled.pause),
        panelButton('resume', '再開', ButtonStyle.Primary, normalized, !enabled.resume),
        panelButton('skip', 'スキップ', ButtonStyle.Secondary, normalized, !enabled.skip),
        panelButton('stop', '終了', ButtonStyle.Danger, normalized, !enabled.stop),
      ),
      new ActionRowBuilder().addComponents(
        panelButton(
          'toggle-sound',
          `音: ${normalized.sound === 'none' ? 'なし' : '鳩時計'}`,
          ButtonStyle.Secondary,
          normalized,
          !enabled['toggle-sound'],
        ),
        panelButton(
          'toggle-status',
          `表示: ${STATUS_MODE_LABELS[normalized.statusMode]}`,
          ButtonStyle.Secondary,
          normalized,
          !enabled['toggle-status'],
        ),
        panelButton('config', '設定', ButtonStyle.Secondary, normalized, !enabled.config),
      ),
    ];
    return {
      content: notice ?? '',
      embeds: [embed],
      components: rows,
      allowedMentions: { parse: [] },
    };
  }

  function buildConfigPanelPayload({ guildId, actor, prefs, notice = null }) {
    const normalized = normalizePanelPrefs(prefs);
    const settings = guildSettings(guildId);
    const missing = missingPermissionNames(guildId, actor.voiceChannelId);
    const permissionLine =
      missing == null
        ? '確認できなかった（VCの個別権限上書きで変わる場合もあるよ）'
        : missing.length === 0
          ? 'ステータス表示に必要な権限はそろってるよ'
          : `「${missing.join('」「')}」が不足してるよ（このままだと表示できない）`;
    const canEdit = actor.canManageGuild;
    const embed = new EmbedBuilder()
      .setTitle('🍅 ポモドーロ設定（ステータス表示）')
      .setColor(PHASE_COLORS.done)
      .setDescription(
        canEdit
          ? 'ギルド全体の設定だよ。変更は進行中のセッションにもすぐ反映されるよ。'
          : '閲覧のみだよ。変更できるのはサーバー管理権限（ManageGuild）を持つ人だけ。',
      )
      .addFields(
        { name: '表示', value: settings.channelStatus ? '有効' : '無効', inline: true },
        { name: 'Botの権限', value: permissionLine, inline: true },
        { name: '集中中', value: settings.texts.work },
        { name: '休憩中', value: settings.texts.break },
        { name: '長休憩中', value: settings.texts.long_break },
        { name: '一時停止中', value: settings.texts.paused },
      )
      .setFooter({
        text: '文面では {cycle} {cycles} {minutes} が使えるよ。空欄/defaultで既定に戻るよ',
      });
    const rows = [
      new ActionRowBuilder().addComponents(
        panelButton(
          'config-toggle',
          `表示: ${settings.channelStatus ? '有効' : '無効'}`,
          ButtonStyle.Secondary,
          normalized,
          !canEdit,
        ),
        panelButton('config-edit', '文面を編集', ButtonStyle.Primary, normalized, !canEdit),
        panelButton('config-reset', '既定に戻す', ButtonStyle.Danger, normalized, !canEdit),
        panelButton('back', '戻る', ButtonStyle.Secondary, normalized, false),
      ),
    ];
    return {
      content: notice ?? '',
      embeds: [embed],
      components: rows,
      allowedMentions: { parse: [] },
    };
  }

  function buildPanelPayload({ guildId, actor, prefs, view = 'main', notice = null }) {
    return view === 'config'
      ? buildConfigPanelPayload({ guildId, actor, prefs, notice })
      : buildMainPanelPayload({ guildId, actor, prefs, notice });
  }

  function buildCustomStartModal(prefs) {
    const modal = new ModalBuilder()
      .setCustomId(encodePanelModalCustomId('custom', prefs))
      .setTitle('ポモドーロをカスタム開始');
    for (const { id, key, label } of CUSTOM_START_FIELDS) {
      modal.addComponents(
        new ActionRowBuilder().addComponents(
          new TextInputBuilder()
            .setCustomId(id)
            .setLabel(label)
            .setStyle(TextInputStyle.Short)
            .setRequired(false)
            .setMaxLength(4)
            .setValue(String(DEFAULT_OPTIONS[key])),
        ),
      );
    }
    return modal;
  }

  function buildConfigModal(guildId, prefs) {
    const settings = guildSettings(guildId);
    const modal = new ModalBuilder()
      .setCustomId(encodePanelModalCustomId('config', prefs))
      .setTitle('ステータス表示の文面を編集');
    for (const { id, label, settingsKey } of CONFIG_TEXT_FIELDS) {
      modal.addComponents(
        new ActionRowBuilder().addComponents(
          new TextInputBuilder()
            .setCustomId(id)
            .setLabel(`${label}（空欄/defaultで既定）`)
            .setStyle(TextInputStyle.Short)
            .setRequired(false)
            .setMaxLength(STATUS_TEXT_MAX_LENGTH)
            .setValue(settings.texts[settingsKey]),
        ),
      );
    }
    return modal;
  }

  // 設定変更の保存と進行中セッションへの即時反映（パネル設定共通）。
  // start で明示指定したセッションの ON/OFF は変えず、文面だけ追随する。
  async function applyConfigChanges(guildId, changes) {
    if (!store.state.settings || typeof store.state.settings !== 'object') {
      store.state.settings = {};
    }
    const raw = store.state.settings[guildId] ?? {};
    if (changes.channelStatus !== undefined) {
      raw.channelStatus = changes.channelStatus;
    }
    raw.texts = { ...(raw.texts ?? {}) };
    for (const [key, value] of Object.entries(changes.texts ?? {})) {
      if (value == null) delete raw.texts[key]; // 既定に戻す
      else raw.texts[key] = value;
    }
    store.state.settings[guildId] = raw;
    save();

    const settings = guildSettings(guildId);
    const running = Object.values(sessions()).filter(
      (session) => String(session.guildId) === String(guildId),
    );
    for (const session of running) {
      if (!session.channelStatusExplicit) {
        session.channelStatus = settings.channelStatus;
      }
      if (session.channelStatus) {
        await applyChannelStatus(session, { force: true });
      } else {
        await clearChannelStatus(session);
      }
    }
    save();
    return { settings, runningCount: running.length };
  }

  const CONFIG_PERMISSION_MESSAGE =
    '設定を変更できるのはサーバー管理権限（ManageGuild）を持つ人だけだよ。';

  async function handlePanelCommand(interaction) {
    const actor = actorOf(interaction);
    return interaction.reply({
      ...buildPanelPayload({
        guildId: interaction.guildId,
        actor,
        prefs: DEFAULT_PANEL_PREFS,
      }),
      flags: [MessageFlags.Ephemeral],
    });
  }

  async function handlePanelButton(interaction, action, prefs) {
    const actor = actorOf(interaction);
    const guildId = interaction.guildId;
    const main = (notice = null, nextPrefs = prefs) =>
      buildPanelPayload({ guildId, actor, prefs: nextPrefs, notice });
    const config = (notice = null) =>
      buildPanelPayload({ guildId, actor, prefs, view: 'config', notice });

    switch (action) {
      case 'toggle-sound':
        return interaction.update(main(null, toggleSoundPref(prefs)));
      case 'toggle-status':
        return interaction.update(main(null, toggleStatusPref(prefs)));
      case 'refresh':
      case 'back':
        return interaction.update(main());
      case 'config':
        return interaction.update(config());
      case 'custom':
        // モーダル表示は defer 前でないとできない
        return interaction.showModal(buildCustomStartModal(prefs));
      case 'config-edit': {
        if (!actor.canManageGuild) {
          return replyEphemeral(interaction, CONFIG_PERMISSION_MESSAGE);
        }
        return interaction.showModal(buildConfigModal(guildId, prefs));
      }
      case 'config-toggle':
      case 'config-reset': {
        if (!actor.canManageGuild) {
          return replyEphemeral(interaction, CONFIG_PERMISSION_MESSAGE);
        }
        await interaction.deferUpdate();
        const changes =
          action === 'config-toggle'
            ? { channelStatus: !guildSettings(guildId).channelStatus, texts: {} }
            : {
                channelStatus: true,
                texts: { work: null, break: null, long_break: null, paused: null },
              };
        const { settings, runningCount } = await applyConfigChanges(
          guildId,
          changes,
        );
        const notice =
          action === 'config-toggle'
            ? `ステータス表示を${settings.channelStatus ? '有効' : '無効'}にしたよ。`
            : '設定を既定に戻したよ。';
        return interaction.editReply(
          config(
            runningCount > 0
              ? `${notice}進行中の${runningCount}件にも反映したよ。`
              : notice,
          ),
        );
      }
      case 'start': {
        // 鳩時計の応答待ちで初期応答期限（3秒）を超えないよう先に ack
        await interaction.deferUpdate();
        const result = await startSession(
          actor,
          guildId,
          interaction.channelId,
          prefsToStartInput(prefs),
        );
        const notice = result.ok
          ? ['開始したよ。', ...(result.warnings ?? [])].join('\n')
          : result.message;
        return interaction.editReply(main(notice));
      }
      case 'pause':
      case 'resume':
      case 'skip':
      case 'stop': {
        await interaction.deferUpdate();
        const result = await performAction(action, guildId, actor);
        return interaction.editReply(main(result.message));
      }
      default:
        return undefined;
    }
  }

  async function handlePanelModal(interaction, kind, prefs) {
    const actor = actorOf(interaction);
    const guildId = interaction.guildId;
    const fieldValue = (id) => {
      try {
        return interaction.fields?.getTextInputValue?.(id) ?? null;
      } catch {
        return null;
      }
    };
    // モーダルがパネル（コンポーネント）から開かれていればパネルを
    // その場で更新し、そうでなければ ephemeral 応答としてパネルを出す。
    const ackPanel = async () => {
      if (interaction.isFromMessage?.()) {
        await interaction.deferUpdate();
      } else {
        await interaction.deferReply({ flags: [MessageFlags.Ephemeral] });
      }
    };

    if (kind === 'custom') {
      const values = Object.fromEntries(
        CUSTOM_START_FIELDS.map(({ id }) => [id, fieldValue(id)]),
      );
      const parsed = parseCustomStartInput(values);
      if (!parsed.ok) {
        return replyEphemeral(interaction, parsed.errors.join('\n'));
      }
      await ackPanel();
      const result = await startSession(actor, guildId, interaction.channelId, {
        ...parsed.input,
        ...prefsToStartInput(prefs),
      });
      const notice = result.ok
        ? ['開始したよ。', ...(result.warnings ?? [])].join('\n')
        : result.message;
      return interaction.editReply(
        buildPanelPayload({ guildId, actor, prefs, notice }),
      );
    }

    if (kind === 'config') {
      if (!actor.canManageGuild) {
        return replyEphemeral(interaction, CONFIG_PERMISSION_MESSAGE);
      }
      const current = guildSettings(guildId);
      const input = {};
      for (const { id, key, settingsKey } of CONFIG_TEXT_FIELDS) {
        const value = fieldValue(id);
        // 現在値と同じ欄は変更なしとして扱う（既定文面を明示保存しない）
        if (value != null && value.trim() === current.texts[settingsKey]) {
          continue;
        }
        input[key] = value;
      }
      const { ok, errors, changes, hasChanges } = validateConfigInput(input);
      if (!ok) return replyEphemeral(interaction, errors.join('\n'));
      await ackPanel();
      let notice = '変更はなかったよ。';
      if (hasChanges) {
        const { runningCount } = await applyConfigChanges(guildId, changes);
        notice =
          runningCount > 0
            ? `設定を保存したよ。進行中の${runningCount}件にも反映したよ。`
            : '設定を保存したよ。';
      }
      return interaction.editReply(
        buildPanelPayload({ guildId, actor, prefs, view: 'config', notice }),
      );
    }
    return undefined;
  }

  async function handleInteraction(interaction) {
    if (!interaction.guildId || !allowedGuild(interaction.guildId)) {
      return undefined;
    }
    if (interaction.isButton?.()) {
      // パネル用ボタン（pomodoro-panel:...）とセッションEmbedの
      // ボタン（pomodoro:<action>:<vcId>）は名前空間で分ける。
      const panel = decodePanelCustomId(interaction.customId);
      if (panel) return handlePanelButton(interaction, panel.action, panel.prefs);
      const [kind, action, voiceChannelId] = String(interaction.customId).split(':');
      if (kind !== 'pomodoro' || !BUTTON_ACTIONS.includes(action)) {
        return undefined;
      }
      return handleButton(interaction, action, voiceChannelId);
    }
    if (interaction.isModalSubmit?.()) {
      const panel = decodePanelCustomId(interaction.customId);
      if (!panel) return undefined;
      return handlePanelModal(interaction, panel.action, panel.prefs);
    }
    if (!interaction.isChatInputCommand?.()) return undefined;
    if (interaction.commandName !== 'pomodoro') return undefined;
    return handlePanelCommand(interaction);
  }

  // ---- 起動・復元 ----

  async function restoreSessions() {
    const now = nowFn();
    for (const [key, session] of Object.entries(sessions())) {
      if (!isValidSession(session)) {
        logger.warn?.(`[pomodoro] 壊れたセッションを破棄します: ${key}`);
        delete sessions()[key];
        continue;
      }
      if (session.paused) {
        // 一時停止中はそのまま復元（タイマーは張らない）。
        // ステータス文面は再適用する（停止中に消されていた場合に備える）。
        await Promise.all([
          refreshEmbedMessage(session),
          applyChannelStatus(session, { force: true }),
        ]);
        continue;
      }
      const { done, transitions } = catchUpSession(session, now);
      if (done) {
        removeSession(session);
        await notifyTransition(session, transitions, { restored: true });
      } else if (transitions.length > 0) {
        save();
        scheduleTimer(session);
        await notifyTransition(session, transitions, { restored: true });
      } else {
        scheduleTimer(session);
        await Promise.all([
          refreshEmbedMessage(session),
          applyChannelStatus(session, { force: true }),
        ]);
      }
    }
    save();
  }

  async function registerForGuild(guildId) {
    if (!allowedGuild(guildId)) return;
    try {
      await registerCommands(guildId);
    } catch (err) {
      logger.error(
        `[pomodoro] ギルド ${guildId} へのコマンド登録に失敗:`,
        err?.message ?? err,
      );
    }
  }

  async function onReady() {
    for (const guild of collectionValues(client.guilds?.cache)) {
      await registerForGuild(guild.id);
    }
    await restoreSessions();
    logger.log('[pomodoro] ポモドーロ機能を有効化しました');
  }

  const onInteractionCreate = (interaction) => {
    handleInteraction(interaction).catch((err) =>
      logger.error('[pomodoro] interaction 処理で予期しないエラー:', err),
    );
  };
  const onGuildCreate = (guild) => {
    registerForGuild(guild.id).catch((err) =>
      logger.error('[pomodoro] guildCreate の処理に失敗:', err),
    );
  };

  function start() {
    if (started) return;
    started = true;
    store.load();
    client.on('interactionCreate', onInteractionCreate);
    client.on('guildCreate', onGuildCreate);
    if (typeof client.isReady === 'function' && client.isReady()) {
      onReady().catch((err) =>
        logger.error('[pomodoro] 起動処理で予期しないエラー:', err),
      );
    } else {
      client.once('clientReady', () => {
        onReady().catch((err) =>
          logger.error('[pomodoro] 起動処理で予期しないエラー:', err),
        );
      });
    }
  }

  function stop() {
    for (const handle of timers.values()) clearTimeoutFn(handle);
    timers.clear();
    client.off?.('interactionCreate', onInteractionCreate);
    client.off?.('guildCreate', onGuildCreate);
    started = false;
  }

  return {
    start,
    stop,
    // テスト・確認用
    handleInteraction,
    performAction,
    buildPanelPayload,
    restoreSessions,
    onPhaseEnd,
    get state() {
      return store.state;
    },
  };
}
