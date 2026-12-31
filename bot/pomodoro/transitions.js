// フェーズ遷移の通知・タイマー・完遂EXP・チェックイン窓。
// service.js から挙動不変で切り出したモジュール。共有依存と
// 他モジュールの関数は ctx 経由で受ける。
import {
  ActionRowBuilder,
  ButtonBuilder,
  ButtonStyle,
} from 'discord.js';
import {
  PHASE_LABELS,
  buildMentions,
  catchUpSession,
  humanMemberIds,
  phaseDurationMs,
  sessionKey,
  soundRepeatForTransition,
} from './logic.js';
import {
  CHECKIN_GRACE_MS,
  advanceAttendance,
  closeCheckinWindow,
  eligibleExpEntries,
  ensureExpState,
  extendCheckinWindowIntoWork,
  isCheckinWindowOpen,
  markCheckinOpportunityPresented,
  openCheckinWindow,
} from './exp.js';

export function createPomodoroTransitions(ctx) {
  const { fetchTextChannel, client, logger, nowFn, setTimeoutFn, clearTimeoutFn, levelService, timers, sessions, save, expEnabledFor } = ctx;
  const sanitizeDisplayName = (...args) => ctx.sanitizeDisplayName(...args);
  const refreshEmbedMessage = (...args) => ctx.refreshEmbedMessage(...args);
  const showDashboard = (...args) => ctx.showDashboard(...args);
  const playSound = (...args) => ctx.playSound(...args);
  const applyChannelStatus = (...args) => ctx.applyChannelStatus(...args);
  const clearChannelStatus = (...args) => ctx.clearChannelStatus(...args);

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

  // VC在室者のスナップショット。チャンネルが取れなければ null
  // （空配列＝誰もいない、と区別する）。
  async function voiceMemberSnapshot(session) {
    try {
      const cached = client.channels?.cache?.get?.(session.voiceChannelId);
      const channel =
        cached ??
        (await client.channels?.fetch?.(session.voiceChannelId).catch(() => null));
      if (!channel) return null;
      return humanMemberIds(channel.members);
    } catch {
      return null;
    }
  }

  // チェックイン受付窓の準備。休憩・長休憩開始で開き、次の集中開始で
  // 猶予分だけ引き継ぐ。Bot停止中に休憩が過ぎていた等で窓が無いまま
  // 集中に入り、まだ猶予内なら、その場で開いて提示する。
  function prepareCheckinWindow(session, last, now) {
    if (last.to == null || !expEnabledFor(session.guildId)) {
      if (last.to == null) closeCheckinWindow(session);
      return null;
    }
    if (last.to === 'break' || last.to === 'long_break') {
      return openCheckinWindow(session, {
        cycle: last.cycle,
        phase: last.to,
        endsAt: session.endsAt,
      });
    }
    // last.to === 'work'
    const workStartedAt =
      last.at ?? session.endsAt - phaseDurationMs(session, 'work');
    ensureExpState(session);
    if (session.checkinWindow) {
      const window = extendCheckinWindowIntoWork(
        session,
        workStartedAt,
        session.endsAt,
      );
      if (window && window.endsAt > now) return window;
      closeCheckinWindow(session);
      return null;
    }
    const endsAt = Math.min(session.endsAt, workStartedAt + CHECKIN_GRACE_MS);
    if (endsAt <= now || session.cycle < 2) return null;
    return openCheckinWindow(session, {
      cycle: session.cycle - 1,
      phase: 'work',
      endsAt,
    });
  }

  function checkinButtonRow(session) {
    const window = session.checkinWindow;
    return [
      new ActionRowBuilder().addComponents(
        new ButtonBuilder()
          .setCustomId(
            `pomodoro-checkin:${session.voiceChannelId}:${window.cycle}`,
          )
          .setLabel('🙋 いるよ')
          .setStyle(ButtonStyle.Success),
      ),
    ];
  }

  // 完遂EXPの付与。資格判定は exp.js、量と付与経路は level 側。
  // 二重付与防止に expGranted を先に立てる（失敗しても再試行しない）。
  async function grantCompletionExp(session) {
    ensureExpState(session);
    if (session.expGranted || !expEnabledFor(session.guildId)) return [];
    session.expGranted = true;
    const entries = eligibleExpEntries(session);
    if (entries.length === 0) return [];
    try {
      const result = await levelService.grantPomodoroXp({
        guildId: session.guildId,
        entries,
        originChannel: await fetchTextChannel(session.textChannelId),
      });
      return result?.grants ?? [];
    } catch (err) {
      logger.error('[pomodoro] 完遂EXPの付与に失敗:', err?.message ?? err);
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
    const now = nowFn();
    const checkinWindow = prepareCheckinWindow(session, last, now);
    const showCheckinButton = Boolean(
      checkinWindow && isCheckinWindowOpen(session, now),
    );
    let text;
    if (done) {
      text = `🍅 ポモドーロ完了！全${session.cycles}サイクルおつかれさま。`;
      const grants = await grantCompletionExp(session);
      if (grants.length > 0) {
        text +=
          '\n🎁 完遂EXP: ' +
          grants
            .map(
              (grant) =>
                `${sanitizeDisplayName(grant.displayName)} +${grant.xp} XP`,
            )
            .join('、');
      }
    } else {
      const endsSec = Math.floor(session.endsAt / 1000);
      const label = PHASE_LABELS[last.to];
      const cycleNote =
        last.to === 'work' ? `（${session.cycle}/${session.cycles}サイクル目）` : '';
      text =
        `${mentions.text} 🍅 ${PHASE_LABELS[last.from]}おわり。` +
        `${label}${cycleNote}開始、残り <t:${endsSec}:R>。`;
    }
    if (showCheckinButton) {
      text += ' 🙋ボタンで「いるよ」確認してね（完遂EXPの判定用）。';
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
          ...(showCheckinButton
            ? { components: checkinButtonRow(session) }
            : {}),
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
      // ボタン付き通知が実際に届いた時点でチェックイン機会を数える
      if (showCheckinButton) markCheckinOpportunityPresented(session);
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
    if (done) {
      // 全サイクル完了（スキップ完了・再起動中の完了含む）: まだ人が
      // 居る生成部屋なら次のセット用にダッシュボードを再表示する。
      // 空室・通常VC・設定OFFでは showDashboard 側で止まる。
      await showDashboard(session.guildId, session.voiceChannelId, {
        force: true,
      }).catch((err) =>
        logger.error('[pomodoro] 完了後のダッシュボード再表示に失敗:', err),
      );
    }
  }

  async function onPhaseEnd(key) {
    const session = sessions()[key];
    if (!session || session.paused) return;
    if (session.endsAt > nowFn()) {
      // 時計のずれ等で早めに起きたら残り分だけ寝直す
      scheduleTimer(session);
      return;
    }
    const now = nowFn();
    const { done, transitions } = catchUpSession(session, now);
    if (transitions.length === 0) {
      scheduleTimer(session);
      return;
    }
    // 遷移境界ごとに集中滞在を精算し、在室者は現在値で取り直す
    // （voiceStateUpdate の取りこぼし対策）。
    advanceAttendance(session, transitions, now);
    if (!done) {
      const snapshot = await voiceMemberSnapshot(session);
      if (snapshot) {
        ensureExpState(session);
        session.presentMemberIds = snapshot;
        for (const userId of snapshot) {
          if (!session.participants[userId]) {
            session.participants[userId] = { focusSeconds: 0, checkins: [] };
          }
        }
      }
    }
    if (done) {
      removeSession(session);
    } else {
      save();
      scheduleTimer(session);
    }
    await notifyTransition(session, transitions);
  }

  return { checkinButtonRow, clearTimer, deleteAllNotifications, deleteNotificationMessage, grantCompletionExp, notificationIds, notifyTransition, onPhaseEnd, prepareCheckinWindow, removeSession, scheduleTimer, voiceMemberIds, voiceMemberSnapshot };
}
