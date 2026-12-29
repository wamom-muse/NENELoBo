// ポモドーロ完遂EXPの資格判定まわり（滞在計測・チェックイン）。
//
// EXP量そのもの（レート）は level 側の logic.json が持ち、ここでは
// 「誰が資格を満たすか」だけを決める。レートは公開リポジトリに
// 入れない方針（level/logic.js の pomodoroXp 既定0）なので、
// このモジュールは係数を一切知らない。
//
// 資格条件（両方）:
//   1. 集中フェーズ中のVC滞在が全集中時間の50%以上
//   2. 休憩中のチェックイン回数が、提示された機会の半分以上（切り上げ）
// 放置したまま完遂してもEXPは入らないようにするための確認。

// 休憩終了後、チェックインを受け付ける猶予（次の集中フェーズ開始から）
export const CHECKIN_GRACE_MS = 5 * 60 * 1000;

function ensureParticipant(session, userId) {
  const id = String(userId);
  if (!session.participants[id]) {
    session.participants[id] = { focusSeconds: 0, checkins: [] };
  }
  return session.participants[id];
}

/**
 * EXP関連フィールドを正規化する。旧セッション（項目なし）や
 * 壊れた値が入っていても空から始められる形にする（後方互換）。
 */
export function ensureExpState(session) {
  if (
    !session.participants ||
    typeof session.participants !== 'object' ||
    Array.isArray(session.participants)
  ) {
    session.participants = {};
  }
  for (const [userId, participant] of Object.entries(session.participants)) {
    if (!participant || typeof participant !== 'object') {
      session.participants[userId] = { focusSeconds: 0, checkins: [] };
      continue;
    }
    participant.focusSeconds =
      Number.isFinite(participant.focusSeconds) && participant.focusSeconds > 0
        ? participant.focusSeconds
        : 0;
    participant.checkins = Array.isArray(participant.checkins)
      ? [...new Set(participant.checkins.filter((c) => Number.isInteger(c)))]
      : [];
  }
  session.presentMemberIds = Array.isArray(session.presentMemberIds)
    ? [...new Set(session.presentMemberIds.map(String))]
    : [];
  if (!Number.isFinite(session.attendanceSettledAt)) {
    session.attendanceSettledAt = null;
  }
  session.checkinOpportunities =
    Number.isInteger(session.checkinOpportunities) &&
    session.checkinOpportunities > 0
      ? session.checkinOpportunities
      : 0;
  const window = session.checkinWindow;
  if (
    !window ||
    typeof window !== 'object' ||
    !Number.isInteger(window.cycle) ||
    !Number.isFinite(window.endsAt)
  ) {
    session.checkinWindow = null;
  } else {
    window.counted = Boolean(window.counted);
    if (!Number.isFinite(window.pausedRemainingMs)) {
      delete window.pausedRemainingMs;
    }
  }
  session.expGranted = Boolean(session.expGranted);
  return session;
}

/**
 * 滞在計測の基準点を作る（開始・再起動復元時）。
 * 復元時はBot停止中の空白を滞在に数えないため、基準点は現在時刻にし、
 * 在室者は現在のVCメンバーで置き換える。
 */
export function resetAttendanceBaseline(session, presentMemberIds, now) {
  ensureExpState(session);
  session.presentMemberIds = [
    ...new Set((presentMemberIds ?? []).map(String)),
  ];
  for (const userId of session.presentMemberIds) {
    ensureParticipant(session, userId);
  }
  session.attendanceSettledAt = now;
}

/**
 * 基準点から now までの区間を精算する。集中フェーズ中（pause除く）の
 * 区間だけ、在室者全員へ滞在秒を積む。基準点は now へ進める。
 */
export function settleAttendance(session, now) {
  ensureExpState(session);
  if (session.attendanceSettledAt == null) {
    session.attendanceSettledAt = now;
    return 0;
  }
  const elapsedMs = now - session.attendanceSettledAt;
  if (elapsedMs <= 0) return 0;
  let addedSeconds = 0;
  if (session.phase === 'work' && !session.paused) {
    addedSeconds = elapsedMs / 1000;
    for (const userId of session.presentMemberIds) {
      ensureParticipant(session, userId).focusSeconds += addedSeconds;
    }
  }
  session.attendanceSettledAt = now;
  return addedSeconds;
}

/**
 * フェーズ遷移列に沿って滞在を精算する（タイマー発火・遅延catch-up用）。
 * transitions は catchUpSession の戻り値（at = 遷移境界時刻）。
 * 遷移前のフェーズが集中だった区間だけ積み、最後の遷移後は
 * 現在フェーズで now まで精算する。完了（to=null）では境界で止める。
 */
export function advanceAttendance(session, transitions, now) {
  ensureExpState(session);
  if (session.attendanceSettledAt == null) {
    session.attendanceSettledAt = now;
    return;
  }
  for (const transition of transitions ?? []) {
    const boundary = transition.at;
    if (!Number.isFinite(boundary)) continue;
    const elapsedMs = boundary - session.attendanceSettledAt;
    if (elapsedMs > 0 && transition.from === 'work' && !session.paused) {
      const addedSeconds = elapsedMs / 1000;
      for (const userId of session.presentMemberIds) {
        ensureParticipant(session, userId).focusSeconds += addedSeconds;
      }
    }
    if (boundary > session.attendanceSettledAt) {
      session.attendanceSettledAt = boundary;
    }
  }
  const done = transitions?.some((transition) => transition.to == null);
  if (!done) settleAttendance(session, now);
}

/** 入退室を在室者集合へ反映する（精算は呼び出し側で先に行う）。 */
export function updatePresence(session, userId, present) {
  ensureExpState(session);
  const id = String(userId);
  if (present) {
    if (!session.presentMemberIds.includes(id)) {
      session.presentMemberIds.push(id);
    }
    ensureParticipant(session, id);
  } else {
    session.presentMemberIds = session.presentMemberIds.filter(
      (memberId) => memberId !== id,
    );
  }
}

/**
 * チェックイン受付窓を開く。機会として数えるのは、ボタン付き通知の
 * 投稿に成功した時点（markCheckinOpportunityPresented）で、
 * 投稿失敗時に機会だけ増えて資格が厳しくならないようにする。
 */
export function openCheckinWindow(session, { cycle, phase, endsAt }) {
  ensureExpState(session);
  session.checkinWindow = { cycle, phase, endsAt, counted: false };
  return session.checkinWindow;
}

/** ボタン付き通知が実際に投稿されたら機会を1回数える。 */
export function markCheckinOpportunityPresented(session) {
  ensureExpState(session);
  const window = session.checkinWindow;
  if (!window || window.counted) return false;
  window.counted = true;
  session.checkinOpportunities += 1;
  return true;
}

/**
 * 休憩の受付窓を次の集中フェーズへ引き継ぐ（開始から猶予分まで、
 * ただし集中フェーズ終了を超えない）。窓が既に閉じていたら null。
 */
export function extendCheckinWindowIntoWork(session, workStartedAt, workEndsAt) {
  ensureExpState(session);
  const window = session.checkinWindow;
  if (!window) return null;
  window.phase = 'work';
  window.endsAt = Math.min(workEndsAt, workStartedAt + CHECKIN_GRACE_MS);
  delete window.pausedRemainingMs;
  return window;
}

export function closeCheckinWindow(session) {
  ensureExpState(session);
  session.checkinWindow = null;
}

/** 一時停止に合わせて受付窓も凍らせる（残り時間を保持）。 */
export function pauseCheckinWindow(session, now) {
  ensureExpState(session);
  const window = session.checkinWindow;
  if (!window || window.pausedRemainingMs != null) return;
  window.pausedRemainingMs = Math.max(0, window.endsAt - now);
}

/** 再開に合わせて受付窓の期限を張り直す（フェーズ終了を超えない）。 */
export function resumeCheckinWindow(session, now, capEndsAt = null) {
  ensureExpState(session);
  const window = session.checkinWindow;
  if (!window || window.pausedRemainingMs == null) return;
  window.endsAt = now + window.pausedRemainingMs;
  if (capEndsAt != null) window.endsAt = Math.min(window.endsAt, capEndsAt);
  delete window.pausedRemainingMs;
}

/** 受付窓が今開いているか（期限切れなら閉じて false）。 */
export function isCheckinWindowOpen(session, now) {
  ensureExpState(session);
  const window = session.checkinWindow;
  if (!window) return false;
  if (window.pausedRemainingMs != null) return true; // 一時停止中は凍結
  if (now > window.endsAt) {
    session.checkinWindow = null;
    return false;
  }
  return true;
}

/**
 * チェックインを記録する。
 * 戻り値 { ok, reason }。reason: 'no-window' | 'expired' |
 * 'wrong-cycle' | 'not-in-voice' | 'already' | 'recorded'
 */
export function recordCheckin(session, userId, now, { cycle, inVoiceChannel }) {
  ensureExpState(session);
  const window = session.checkinWindow;
  if (!window) return { ok: false, reason: 'no-window' };
  if (cycle != null && Number(cycle) !== window.cycle) {
    return { ok: false, reason: 'wrong-cycle' };
  }
  if (window.pausedRemainingMs == null && now > window.endsAt) {
    session.checkinWindow = null;
    return { ok: false, reason: 'expired' };
  }
  if (!inVoiceChannel) return { ok: false, reason: 'not-in-voice' };
  const participant = ensureParticipant(session, userId);
  if (participant.checkins.includes(window.cycle)) {
    return { ok: false, reason: 'already' };
  }
  participant.checkins.push(window.cycle);
  return { ok: true, reason: 'recorded' };
}

/** 全集中時間（秒）。資格条件1の分母。 */
export function totalFocusSeconds(session) {
  return session.workMinutes * 60 * session.cycles;
}

/** 必要なチェックイン回数（機会の半分、切り上げ。機会0なら0）。 */
export function requiredCheckins(session) {
  ensureExpState(session);
  return Math.ceil(session.checkinOpportunities / 2);
}

/**
 * EXP資格を満たす参加者一覧。
 * 戻り値 [{ userId, focusSeconds, checkinCount }]（滞在の長い順）。
 */
export function eligibleExpEntries(session) {
  ensureExpState(session);
  const total = totalFocusSeconds(session);
  if (!(total > 0)) return [];
  const required = requiredCheckins(session);
  return Object.entries(session.participants)
    .filter(
      ([, participant]) =>
        participant.focusSeconds >= total / 2 &&
        participant.checkins.length >= required,
    )
    .map(([userId, participant]) => ({
      userId,
      focusSeconds: participant.focusSeconds,
      checkinCount: participant.checkins.length,
    }))
    .sort(
      (a, b) =>
        b.focusSeconds - a.focusSeconds ||
        String(a.userId).localeCompare(String(b.userId)),
    );
}
