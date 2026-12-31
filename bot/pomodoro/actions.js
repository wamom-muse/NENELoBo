// セッションの開始と一時停止・再開・スキップ・終了の操作。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  MessageFlags,
  PermissionFlagsBits,
} from 'discord.js';
import {
  PHASE_LABELS,
  START_SOUND_REPEAT,
  canOperate,
  canUseExtendedSettings,
  createSession,
  pauseSession,
  resumeSession,
  sessionKey,
  skipSession,
  validateStartOptions,
} from './logic.js';
import {
  closeCheckinWindow,
  pauseCheckinWindow,
  resetAttendanceBaseline,
  resumeCheckinWindow,
  settleAttendance,
} from './exp.js';

export function createPomodoroActions(ctx) {
  const { config, logger, nowFn, channelStatus, sessions, save } = ctx;
  const refreshEmbedMessage = (...args) => ctx.refreshEmbedMessage(...args);
  const suppressDashboard = (...args) => ctx.suppressDashboard(...args);
  const clearDashboardForStart = (...args) => ctx.clearDashboardForStart(...args);
  const playSound = (...args) => ctx.playSound(...args);
  const soundWarning = (...args) => ctx.soundWarning(...args);
  const guildSettings = (...args) => ctx.guildSettings(...args);
  const missingPermissionNames = (...args) => ctx.missingPermissionNames(...args);
  const applyChannelStatus = (...args) => ctx.applyChannelStatus(...args);
  const clearChannelStatus = (...args) => ctx.clearChannelStatus(...args);
  const clearTimer = (...args) => ctx.clearTimer(...args);
  const scheduleTimer = (...args) => ctx.scheduleTimer(...args);
  const removeSession = (...args) => ctx.removeSession(...args);
  const deleteAllNotifications = (...args) => ctx.deleteAllNotifications(...args);
  const voiceMemberSnapshot = (...args) => ctx.voiceMemberSnapshot(...args);
  const notifyTransition = (...args) => ctx.notifyTransition(...args);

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
    // 滞在計測の開始点。在室者は現在のVCメンバー（開始者を含むはず）。
    const snapshot = await voiceMemberSnapshot(session);
    resetAttendanceBaseline(
      session,
      snapshot ?? [actor.userId],
      nowFn(),
    );
    sessions()[key] = session;
    save();
    scheduleTimer(session);
    // どの経路（ダッシュボード/パネル/カスタム）で開始しても
    // ダッシュボードは消す。表示処理と競合しても直列化で消し残さない。
    await clearDashboardForStart(guildId, actor.voiceChannelId, {
      sound: options.sound,
      statusMode:
        options.channelStatus == null
          ? 'guild'
          : options.channelStatus
            ? 'on'
            : 'off',
    }).catch((err) =>
      logger.error('[pomodoro] 開始時のダッシュボード削除に失敗:', err),
    );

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
        if (session.paused) {
          return { ok: false, session, message: 'もう一時停止中だよ。' };
        }
        settleAttendance(session, now);
        pauseCheckinWindow(session, now);
        pauseSession(session, now);
        clearTimer(sessionKey(session.guildId, session.voiceChannelId));
        save();
        await Promise.all([
          refreshEmbedMessage(session),
          applyChannelStatus(session),
        ]);
        return { ok: true, session, message: '一時停止したよ。' };
      }
      case 'resume': {
        if (!session.paused) {
          return { ok: false, session, message: '一時停止中じゃないよ。' };
        }
        // 一時停止中の空白は滞在に数えず、在室者は現在値で取り直す
        const snapshot = await voiceMemberSnapshot(session);
        resetAttendanceBaseline(
          session,
          snapshot ?? session.presentMemberIds,
          now,
        );
        resumeSession(session, now);
        resumeCheckinWindow(session, now, session.endsAt);
        save();
        scheduleTimer(session);
        await Promise.all([
          refreshEmbedMessage(session),
          applyChannelStatus(session),
        ]);
        return { ok: true, session, message: '再開したよ。' };
      }
      case 'skip': {
        settleAttendance(session, now);
        const result = skipSession(session, now);
        const transitions = [
          { from: result.from, to: result.to, cycle: result.cycle, at: now },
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
        // 途中終了ではEXPは付与しない（滞在記録もここで捨てる）
        settleAttendance(session, now);
        closeCheckinWindow(session);
        removeSession(session);
        await Promise.all([
          refreshEmbedMessage(session, { finished: 'stopped' }),
          clearChannelStatus(session),
          deleteAllNotifications(session),
          // 手動stopでは再表示しない。部屋が空になるまで抑制する
          // （再起動後の復元でも出し直さないため）。
          suppressDashboard(session.guildId, session.voiceChannelId).catch(
            (err) =>
              logger.error('[pomodoro] 停止時のダッシュボード抑制に失敗:', err),
          ),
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

  return { actorOf, findTargetSession, handleButton, performAction, replyEphemeral, startSession };
}
